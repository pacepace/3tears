package numbers

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// copyUnderTest is one copy of the service started inside the test process.
type copyUnderTest struct {
	cfg   Config
	svc   *Service
	http  *httptest.Server
	fatal chan string
}

type testCluster struct {
	t      *testing.T
	copies []*copyUnderTest
}

// The tests' tokens. Copies read them by reference from files.
var (
	callerToken   = strings.Repeat("c", 40)
	operatorToken = strings.Repeat("o", 40)
)

// tokenRefs writes both tokens to files and returns their references.
func tokenRefs(t *testing.T) (caller, operator string) {
	t.Helper()
	dir := t.TempDir()
	for name, v := range map[string]string{"caller": callerToken, "operator": operatorToken} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(v+"\n"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	return "file://" + filepath.Join(dir, "caller"), "file://" + filepath.Join(dir, "operator")
}

// freePorts picks n distinct loopback ports. Every listener is held until
// all n are picked: a port closed at once can be handed out again by the next
// pick, and two copies then share a peer URL (CI 2026-12-14: "initial cluster
// c0=https://127.0.0.1:44417,...,c2=https://127.0.0.1:44417 has duplicate url").
func freePorts(t *testing.T, n int) []int {
	t.Helper()
	ports := make([]int, n)
	for i := range n {
		l, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		defer l.Close()
		ports[i] = l.Addr().(*net.TCPAddr).Port
	}
	return ports
}

// newCluster starts n copies on loopback with temporary data directories.
// tls == nil uses the test-only plain loopback peers. edit, if given, changes
// each copy's config before it starts.
func newCluster(t *testing.T, n int, tls *testPKI, edit ...func(*Config)) *testCluster {
	t.Helper()
	scheme := "http"
	if tls != nil {
		scheme = "https"
	}
	c := &testCluster{t: t}
	urls := make([]string, n)
	members := make([]string, n)
	ports := freePorts(t, n)
	for i := range n {
		urls[i] = fmt.Sprintf("%s://127.0.0.1:%d", scheme, ports[i])
		members[i] = fmt.Sprintf("c%d=%s", i, urls[i])
	}
	callerRef, operatorRef := tokenRefs(t)
	for i := range n {
		cfg := Config{
			Name: fmt.Sprintf("c%d", i), DataDir: t.TempDir(),
			PeerListenURL: urls[i], PeerAdvertise: urls[i],
			InitialCluster: strings.Join(members, ","),
			LogOutput:      io.Discard,
			CallerTokenRef: callerRef, OperatorTokenRef: operatorRef,
		}
		if tls == nil {
			cfg.TestOnlyPlainLoopbackPeers = true
		} else {
			cfg.PeerCertFile, cfg.PeerKeyFile, cfg.PeerCAFile = tls.leaf(t, i)
		}
		for _, e := range edit {
			e(&cfg)
		}
		c.copies = append(c.copies, &copyUnderTest{cfg: cfg})
	}
	for i := range n {
		c.start(i)
	}
	c.waitReady()
	t.Cleanup(func() {
		for i := range c.copies {
			c.stop(i)
		}
	})
	return c
}

func (c *testCluster) start(i int) {
	c.t.Helper()
	cp := c.copies[i]
	cp.fatal = make(chan string, 1)
	cfg := cp.cfg
	cfg.OnFatal = func(reason string) { cp.fatal <- reason }
	svc, err := Start(cfg)
	if err != nil {
		c.t.Fatalf("start c%d: %v", i, err)
	}
	cp.svc = svc
	cp.http = httptest.NewServer(svc.Handler())
}

func (c *testCluster) stop(i int) {
	cp := c.copies[i]
	if cp.svc == nil {
		return
	}
	cp.http.Close()
	cp.svc.Close()
	cp.svc = nil
}

func (c *testCluster) waitReady() {
	c.t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	for i, cp := range c.copies {
		if cp.svc == nil {
			continue
		}
		if err := cp.svc.Ready(ctx); err != nil {
			c.t.Fatalf("c%d not ready: %v", i, err)
		}
	}
	c.waitOpen()
}

// waitOpen waits until every running copy has compared its data with a
// peer and serves the log's calls.
func (c *testCluster) waitOpen() {
	c.t.Helper()
	deadline := time.Now().Add(30 * time.Second)
	for i, cp := range c.copies {
		for cp.svc != nil && cp.svc.blocked() != "" {
			if time.Now().After(deadline) {
				c.t.Fatalf("c%d still closed: %s", i, cp.svc.blocked())
			}
			time.Sleep(20 * time.Millisecond)
		}
	}
}

// call posts body to path on copy i with the caller token and decodes the
// JSON answer.
func (c *testCluster) call(i int, path string, body any) (int, map[string]any) {
	c.t.Helper()
	return c.callAs(i, callerToken, path, body)
}

// operator posts to an operator door (GET when body is nil).
func (c *testCluster) operator(i int, path string, body any) (int, map[string]any) {
	c.t.Helper()
	return c.callAs(i, operatorToken, path, body)
}

func (c *testCluster) callAs(i int, token, path string, body any) (int, map[string]any) {
	c.t.Helper()
	method, rd := http.MethodGet, io.Reader(nil)
	if body != nil {
		b, _ := json.Marshal(body)
		method, rd = http.MethodPost, bytes.NewReader(b)
	}
	req, _ := http.NewRequest(method, c.copies[i].http.URL+path, rd)
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		c.t.Fatal(err)
	}
	defer resp.Body.Close()
	var out map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&out)
	return resp.StatusCode, out
}

func (c *testCluster) claim(i int, log, writer string, ttl int) int64 {
	c.t.Helper()
	code, out := c.call(i, "/v1/claim", map[string]any{"log": log, "writer_id": writer, "ttl_seconds": ttl})
	if code != 200 {
		c.t.Fatalf("claim %s by %s: %d %v", log, writer, code, out)
	}
	return int64(out["token"].(float64))
}

func appendBody(log string, head uint64, token int64, reqID string) map[string]any {
	return map[string]any{
		"log": log, "expect_head": head, "token": token, "request_id": reqID,
		"tables": []string{"votes"}, "file": fmt.Sprintf("%s/votes/n%d-w%d", log, head+1, token),
		"sha256": strings.Repeat("ab", 32),
		"ranges": []map[string]string{{"table": "votes", "first": "a", "last": "z"}},
	}
}

func (c *testCluster) append(i int, log string, head uint64, token int64, reqID string) (int, map[string]any) {
	c.t.Helper()
	return c.call(i, "/v1/append", appendBody(log, head, token, reqID))
}

type readResult struct {
	Entries []Entry `json:"entries"`
	Head    uint64  `json:"head"`
}

func (c *testCluster) read(i int, log string, after uint64, wait float64) readResult {
	c.t.Helper()
	b, _ := json.Marshal(map[string]any{"log": log, "after": after, "wait_seconds": wait})
	req, _ := http.NewRequest(http.MethodPost, c.copies[i].http.URL+"/v1/read", bytes.NewReader(b))
	req.Header.Set("Authorization", "Bearer "+callerToken)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		c.t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		body, _ := io.ReadAll(resp.Body)
		c.t.Fatalf("read c%d: %d %s", i, resp.StatusCode, body)
	}
	var r readResult
	if err := json.NewDecoder(resp.Body).Decode(&r); err != nil {
		c.t.Fatal(err)
	}
	return r
}

// checkLogOnEveryCopy reads the whole log from every running copy and checks
// it is exactly want (request ids, in order, numbered 1..n).
func (c *testCluster) checkLogOnEveryCopy(log string, want []string) {
	c.t.Helper()
	for i, cp := range c.copies {
		if cp.svc == nil {
			continue
		}
		r := c.read(i, log, 0, 0)
		if r.Head != uint64(len(want)) || len(r.Entries) != len(want) {
			c.t.Fatalf("c%d: head %d, %d entries; want %d", i, r.Head, len(r.Entries), len(want))
		}
		for n, e := range r.Entries {
			if e.Number != uint64(n+1) || e.RequestID != want[n] || e.Log != log {
				c.t.Fatalf("c%d entry %d: %+v; want number %d request %s", i, n, e, n+1, want[n])
			}
		}
	}
}

func TestAppendsInOrderAndReadsMatchOnEveryCopy(t *testing.T) {
	c := newCluster(t, 3, nil)
	tok := c.claim(0, "set_a", "loader1", 10)
	var want []string
	for n := range uint64(20) {
		id := fmt.Sprintf("r%d", n+1)
		// Spread appends over the copies: any copy commits.
		code, out := c.append(int(n%3), "set_a", n, tok, id)
		if code != 200 || out["result"] != Committed || uint64(out["number"].(float64)) != n+1 {
			t.Fatalf("append %d: %d %v", n+1, code, out)
		}
		want = append(want, id)
	}
	c.checkLogOnEveryCopy("set_a", want)

	// Logs are independent: another log starts at 1 with its own writer.
	tok2 := c.claim(1, "set_b", "loader2", 10)
	if code, out := c.append(2, "set_b", 0, tok2, "b1"); code != 200 || out["number"].(float64) != 1 {
		t.Fatalf("set_b: %d %v", code, out)
	}
	// Reading with a limit and an offset returns the right slice.
	_, out := c.call(1, "/v1/read", map[string]any{"log": "set_a", "after": 5, "limit": 3})
	var r readResult
	b, _ := json.Marshal(out)
	_ = json.Unmarshal(b, &r)
	if len(r.Entries) != 3 || r.Entries[0].Number != 6 || r.Entries[2].Number != 8 || r.Head != 20 {
		t.Fatalf("slice: %+v", r)
	}
}

func TestRacingAppendsExactlyOneCommits(t *testing.T) {
	c := newCluster(t, 3, nil)
	tok := c.claim(0, "race", "loader1", 10)
	for round := range uint64(5) {
		const racers = 12
		results := make([]string, racers)
		var wg sync.WaitGroup
		for k := range racers {
			wg.Add(1)
			go func() {
				defer wg.Done()
				_, out := c.append(k%3, "race", round, tok, fmt.Sprintf("round%d-racer%d", round, k))
				results[k], _ = out["result"].(string)
			}()
		}
		wg.Wait()
		committed := 0
		for _, r := range results {
			switch r {
			case Committed:
				committed++
			case HeadMoved:
			default:
				t.Fatalf("round %d: unexpected result %q", round, r)
			}
		}
		if committed != 1 {
			t.Fatalf("round %d: %d commits for one number: %v", round, committed, results)
		}
	}
	if r := c.read(2, "race", 0, 0); r.Head != 5 || len(r.Entries) != 5 {
		t.Fatalf("after races: %+v", r)
	}
}

func TestStaleTokenRefusedAfterTakeover(t *testing.T) {
	c := newCluster(t, 3, nil)

	// The old writer's lease expires on the service while the writer is not
	// renewing; a new writer takes over.
	old := c.claim(0, "fence", "old", 2)
	if code, _ := c.append(0, "fence", 0, old, "old-1"); code != 200 {
		t.Fatal("first append")
	}
	deadline := time.Now().Add(15 * time.Second)
	var cur int64
	for {
		code, out := c.call(1, "/v1/claim", map[string]any{"log": "fence", "writer_id": "new", "ttl_seconds": 30})
		if code == 200 {
			cur = int64(out["token"].(float64))
			break
		}
		if out["result"] != Held || time.Now().After(deadline) {
			t.Fatalf("takeover: %d %v", code, out)
		}
		time.Sleep(200 * time.Millisecond)
	}
	if cur <= old {
		t.Fatalf("new token %d not above old %d", cur, old)
	}
	if code, out := c.append(2, "fence", 1, old, "old-2"); code != 409 || out["result"] != NotWriter {
		t.Fatalf("stale append after expiry: %d %v", code, out)
	}

	// The old writer believes its 60 s pass is good, but the service has
	// already ended it (here the lease is revoked directly, standing in for an
	// expiry the writer did not see). Fencing is by token, not by the writer's
	// view of time.
	if code, out := c.call(1, "/v1/release", map[string]any{"log": "fence", "token": cur}); code != 200 {
		t.Fatalf("release: %d %v", code, out)
	}
	believer := c.claim(0, "fence", "believer", 60)
	id, ok, err := c.copies[0].svc.writerLease(context.Background(), "fence", believer)
	if err != nil || !ok {
		t.Fatal("writer lease lookup", err)
	}
	if _, err := c.copies[0].svc.cli.Revoke(context.Background(), id); err != nil {
		t.Fatal(err)
	}
	taker := c.claim(2, "fence", "taker", 30)
	for _, op := range []struct{ path, want string }{{"/v1/renew", NotWriter}, {"/v1/release", NotWriter}} {
		if code, out := c.call(1, op.path, map[string]any{"log": "fence", "token": believer}); code != 409 || out["result"] != op.want {
			t.Fatalf("stale %s: %d %v", op.path, code, out)
		}
	}
	if code, out := c.append(1, "fence", 1, believer, "believer-1"); code != 409 || out["result"] != NotWriter {
		t.Fatalf("stale append within its own TTL: %d %v", code, out)
	}
	// The stale release did not take the pass from the current writer.
	if code, out := c.append(0, "fence", 1, taker, "taker-1"); code != 200 {
		t.Fatalf("current writer: %d %v", code, out)
	}
	if code, out := c.call(2, "/v1/renew", map[string]any{"log": "fence", "token": taker}); code != 200 || out["result"] != Renewed {
		t.Fatalf("renew: %d %v", code, out)
	}
	c.checkLogOnEveryCopy("fence", []string{"old-1", "taker-1"})
}

func TestRepeatOfSameRequestAnswersCommitted(t *testing.T) {
	c := newCluster(t, 3, nil)
	tok := c.claim(0, "rep", "w", 10)
	_, first := c.append(0, "rep", 0, tok, "req-1")
	// The caller timed out and sends the same request again, to another copy.
	code, again := c.append(1, "rep", 0, tok, "req-1")
	if code != 200 || again["result"] != Committed || again["number"] != first["number"] || again["revision"] != first["revision"] {
		t.Fatalf("repeat: %d %v (first %v)", code, again, first)
	}
	// Still answered after later entries land.
	c.append(2, "rep", 1, tok, "req-2")
	if code, out := c.append(0, "rep", 0, tok, "req-1"); code != 200 || out["number"].(float64) != 1 {
		t.Fatalf("late repeat: %d %v", code, out)
	}
	// A different request at a taken number is head_moved, not committed.
	if code, out := c.append(0, "rep", 0, tok, "req-other"); code != 409 || out["result"] != HeadMoved || out["head"].(float64) != 2 {
		t.Fatalf("other request at taken number: %d %v", code, out)
	}
	c.checkLogOnEveryCopy("rep", []string{"req-1", "req-2"})
}

func TestReadWithWaitWakesOnNewEntry(t *testing.T) {
	c := newCluster(t, 3, nil)
	tok := c.claim(0, "follow", "w", 10)

	// Nothing arrives: the read holds for the wait and returns empty.
	start := time.Now()
	if r := c.read(1, "follow", 0, 0.5); len(r.Entries) != 0 || time.Since(start) < 450*time.Millisecond {
		t.Fatalf("empty wait: %+v after %v", r, time.Since(start))
	}

	got := make(chan readResult, 1)
	start = time.Now()
	go func() { got <- c.read(2, "follow", 0, 20) }()
	time.Sleep(300 * time.Millisecond)
	if code, _ := c.append(0, "follow", 0, tok, "wake"); code != 200 {
		t.Fatal("append")
	}
	select {
	case r := <-got:
		if len(r.Entries) != 1 || r.Entries[0].RequestID != "wake" {
			t.Fatalf("woke with %+v", r)
		}
		if el := time.Since(start); el > 5*time.Second {
			t.Fatalf("woke after %v; should be soon after the append", el)
		}
	case <-time.After(20 * time.Second):
		t.Fatal("read with wait did not wake")
	}
}

func TestStoppedCopyCatchesUpAndNothingIsLost(t *testing.T) {
	c := newCluster(t, 3, nil)
	tok := c.claim(0, "cu", "w", 30)
	var want []string
	add := func(i int) {
		id := fmt.Sprintf("e%d", len(want)+1)
		if code, out := c.append(i, "cu", uint64(len(want)), tok, id); code != 200 {
			t.Fatalf("append %s on c%d: %d %v", id, i, code, out)
		}
		want = append(want, id)
	}
	for range 5 {
		add(0)
	}
	c.stop(2)
	for range 10 {
		add(1)
	}
	c.start(2)
	c.waitReady()
	c.checkLogOnEveryCopy("cu", want)
	add(2)
	c.checkLogOnEveryCopy("cu", want)

	// With two copies down there is no quorum: the last one is not ready and
	// an append answers unknown rather than committing.
	c.stop(0)
	c.stop(1)
	resp, err := http.Get(c.copies[2].http.URL + "/readyz")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != 503 {
		t.Fatalf("readyz without quorum: %d", resp.StatusCode)
	}
	if code, out := c.append(2, "cu", uint64(len(want)), tok, "no-quorum"); code != 503 || out["result"] != "unknown" {
		t.Fatalf("append without quorum: %d %v", code, out)
	}
	c.start(0)
	c.start(1)
	c.waitReady()
	// The unknown append may or may not have committed; the repeat resolves it.
	if code, out := c.append(0, "cu", uint64(len(want)), tok, "no-quorum"); code != 200 {
		t.Fatalf("repeat of unknown append: %d %v", code, out)
	}
	want = append(want, "no-quorum")
	c.checkLogOnEveryCopy("cu", want)
}

func TestFullRestartKeepsEveryAcknowledgedEntry(t *testing.T) {
	c := newCluster(t, 3, nil)
	logs := []string{"x", "y"}
	want := map[string][]string{}
	for _, l := range logs {
		tok := c.claim(0, l, "w", 30)
		for n := range 15 {
			id := fmt.Sprintf("%s-%d", l, n+1)
			if code, _ := c.append(n%3, l, uint64(n), tok, id); code != 200 {
				t.Fatal("append", id)
			}
			want[l] = append(want[l], id)
		}
	}
	for i := range c.copies {
		c.stop(i)
	}
	// Start all three together, as after a whole-cluster power loss.
	for i := range c.copies {
		c.start(i)
	}
	c.waitReady()
	for _, l := range logs {
		c.checkLogOnEveryCopy(l, want[l])
	}
}

func TestEntryLargerThan4KiBRefused(t *testing.T) {
	c := newCluster(t, 1, nil)
	tok := c.claim(0, "big", "w", 10)
	body := appendBody("big", 0, tok, "r1")
	var ranges []map[string]string
	for range 40 {
		ranges = append(ranges, map[string]string{"table": "votes", "first": strings.Repeat("k", 50), "last": strings.Repeat("z", 50)})
	}
	body["ranges"] = ranges // ~4.5 KiB stored, under the 8 KiB body limit
	if code, out := c.call(0, "/v1/append", body); code != 413 || out["result"] != "too_large" {
		t.Fatalf("over 4 KiB entry: %d %v", code, out)
	}
	body["ranges"] = ranges[:20] // ~2.3 KiB
	if code, out := c.call(0, "/v1/append", body); code != 200 {
		t.Fatalf("under 4 KiB entry: %d %v", code, out)
	}
	body["file"] = strings.Repeat("f", 9000) // body itself over the limit
	if code, _ := c.call(0, "/v1/append", body); code != 413 {
		t.Fatalf("oversized body: %d", code)
	}
}
