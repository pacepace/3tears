package numbers

import (
	"bytes"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	clientv3 "go.etcd.io/etcd/client/v3"
)

// startTogether starts the given copies (all when none are given) at once,
// as after a whole-cluster power loss, and returns each Start's error.
func (c *testCluster) startTogether(which ...int) []error {
	errs := make([]error, len(c.copies))
	if len(which) == 0 {
		for i := range c.copies {
			which = append(which, i)
		}
	}
	var wg sync.WaitGroup
	for _, i := range which {
		cp := c.copies[i]
		wg.Add(1)
		go func() {
			defer wg.Done()
			cp.fatal = make(chan string, 1)
			cfg := cp.cfg
			cfg.OnFatal = func(r string) { cp.fatal <- r }
			svc, err := Start(cfg)
			if err != nil {
				errs[i] = err
				return
			}
			cp.svc, cp.http = svc, httptest.NewServer(svc.Handler())
		}()
	}
	wg.Wait()
	return errs
}

func (c *testCluster) leaderIndex() int {
	for i, cp := range c.copies {
		if cp.svc != nil && cp.svc.etcd.Server.Leader() == cp.svc.etcd.Server.MemberID() {
			return i
		}
	}
	c.t.Fatal("no leader")
	return -1
}

func get(t *testing.T, url string) (int, string) {
	t.Helper()
	resp, err := http.Get(url)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, strings.TrimSpace(string(b))
}

// script runs scripts/numbers/<name> with the operator token by reference
// and logs what it printed.
func (c *testCluster) script(name string, args ...string) (string, error) {
	c.t.Helper()
	for _, tool := range []string{"bash", "curl", "jq"} {
		if _, err := exec.LookPath(tool); err != nil {
			c.t.Fatalf("the operator scripts need %s: %v", tool, err)
		}
	}
	cmd := exec.Command("bash", append([]string{filepath.Join("..", "..", "scripts", "numbers", name)}, args...)...)
	cmd.Env = append(os.Environ(), "NUMBERS_OPERATOR_TOKEN_REF="+c.copies[0].cfg.OperatorTokenRef)
	out, err := cmd.CombinedOutput()
	c.t.Logf("$ scripts/numbers/%s %s\n%s", name, strings.Join(args, " "), out)
	if strings.Contains(string(out), operatorToken) {
		c.t.Fatalf("%s printed the operator token", name)
	}
	return string(out), err
}

// flipBit flips the lowest bit of the first byte of every copy of marker in
// a data file, writing in place so a running copy's open file is changed
// under it rather than replaced. bbolt checksums only its meta pages, so the
// file still opens; only a hash comparison with the peers can see it.
func flipBit(t *testing.T, path, marker string) int {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	f, err := os.OpenFile(path, os.O_RDWR, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	hits := 0
	for off := 0; ; {
		k := bytes.Index(data[off:], []byte(marker))
		if k < 0 {
			break
		}
		off += k
		if _, err := f.WriteAt([]byte{data[off] ^ 1}, int64(off)); err != nil {
			t.Fatal(err)
		}
		hits++
		off++
	}
	if hits == 0 {
		t.Fatal("marker not found in the data file")
	}
	return hits
}

func TestTokensGuardEveryDoor(t *testing.T) {
	c := newCluster(t, 1, nil)
	wrong := callerToken[:len(callerToken)-1] + "x"
	for _, p := range []string{"/v1/append", "/v1/read", "/v1/claim", "/v1/renew", "/v1/release"} {
		for _, tok := range []string{"", operatorToken, wrong} {
			if code, out := c.callAs(0, tok, p, map[string]any{"log": "a"}); code != 401 {
				t.Fatalf("%s with token %.3q...: %d %v; want 401", p, tok, code, out)
			}
		}
	}
	for _, p := range []string{"/admin/prune", "/admin/set_floor", "/admin/floor_done", "/admin/clear_alarms", "/admin/replace_member", "/admin/status", "/admin/snapshot"} {
		var body any = map[string]any{}
		if p == "/admin/status" || p == "/admin/snapshot" {
			body = nil
		}
		for _, tok := range []string{"", callerToken} {
			if code, out := c.callAs(0, tok, p, body); code != 401 {
				t.Fatalf("%s with token %.3q...: %d %v; want 401", p, tok, code, out)
			}
		}
	}
	if code, out := c.call(0, "/v1/read", map[string]any{"log": "a"}); code != 200 {
		t.Fatalf("read with the caller token: %d %v", code, out)
	}
	if code, out := c.operator(0, "/admin/status", nil); code != 200 || out["serving"] != true {
		t.Fatalf("status with the operator token: %d %v", code, out)
	}
	for _, p := range []string{"/healthz", "/readyz", "/metrics"} {
		if code, _ := get(t, c.copies[0].http.URL+p); code != 200 {
			t.Fatalf("%s without a token: %d", p, code)
		}
	}
}

func TestPruneAndFloorAndReadsStepOverGaps(t *testing.T) {
	c := newCluster(t, 1, nil)
	tok := c.claim(0, "p", "w", 30)
	for n := range uint64(10) {
		if code, out := c.append(0, "p", n, tok, fmt.Sprintf("p%d", n+1)); code != 200 {
			t.Fatalf("append: %d %v", code, out)
		}
	}
	if code, out := c.operator(0, "/admin/prune", map[string]any{"log": "p", "through": 4}); code != 200 || out["pruned_through"] != 4.0 {
		t.Fatalf("prune: %d %v", code, out)
	}
	r := c.read(0, "p", 0, 0)
	if len(r.Entries) != 6 || r.Entries[0].Number != 5 || r.Head != 10 {
		t.Fatalf("read after prune: %+v", r)
	}
	if code, out := c.call(0, "/v1/read", map[string]any{"log": "p"}); code != 200 || out["pruned_through"] != 4.0 {
		t.Fatalf("read does not say what was pruned: %v", out)
	}
	if code, _ := c.operator(0, "/admin/prune", map[string]any{"log": "p", "through": 11}); code != 409 {
		t.Fatalf("prune past the head: %d; want 409", code)
	}
	if code, out := c.operator(0, "/admin/prune", map[string]any{"log": "p", "through": 2}); code != 200 || out["pruned_through"] != 4.0 {
		t.Fatalf("prune below the mark changed it: %v", out)
	}
	if code, out := c.operator(0, "/admin/set_floor", map[string]any{"log": "p", "at_least": 100}); code != 200 || out["head"] != 100.0 || out["head_before"] != 10.0 {
		t.Fatalf("set_floor: %d %v", code, out)
	}
	if code, out := c.operator(0, "/admin/set_floor", map[string]any{"log": "p", "at_least": 50}); code != 200 || out["head"] != 100.0 {
		t.Fatalf("a lower floor moved the head: %v", out)
	}
	if code, out := c.append(0, "p", 10, tok, "late"); code != 409 || out["result"] != HeadMoved || out["head"] != 100.0 {
		t.Fatalf("append at the old head: %d %v", code, out)
	}
	if code, out := c.append(0, "p", 100, tok, "p101"); code != 200 || out["number"] != 101.0 {
		t.Fatalf("append above the floor: %d %v", code, out)
	}
	r = c.read(0, "p", 10, 0)
	if len(r.Entries) != 1 || r.Entries[0].Number != 101 || r.Head != 101 {
		t.Fatalf("read across the floor's gap: %+v", r)
	}
	// The pruned entries are gone from the store, not just hidden.
	got, err := c.copies[0].svc.cli.Get(t.Context(), entryKey("p", 1), clientv3.WithRange(entryKey("p", 5)))
	if err != nil || len(got.Kvs) != 0 {
		t.Fatalf("pruned entries still stored: %v %v", err, got)
	}
}

func TestRestoreRefusesAppendsUntilFloorsAreSet(t *testing.T) {
	c := newCluster(t, 3, nil)
	work := t.TempDir()
	bin := filepath.Join(work, "numbers")
	if out, err := exec.Command("go", "build", "-o", bin, "./cmd/numbers").CombinedOutput(); err != nil {
		t.Fatalf("go build: %v\n%s", err, out)
	}
	tok := c.claim(0, "r", "w", 30)
	for n := range uint64(5) {
		c.append(int(n%3), "r", n, tok, fmt.Sprintf("r%d", n+1))
	}
	c.call(0, "/v1/release", map[string]any{"log": "r", "token": tok})
	snap := filepath.Join(work, "snap.db")
	if out, err := c.script("snapshot.sh", "--url", c.copies[0].http.URL, "--out", snap, "--numbers-bin", bin); err != nil || !strings.Contains(out, "Dry run") {
		t.Fatal("snapshot dry run")
	}
	if _, err := os.Stat(snap); err == nil {
		t.Fatal("the dry run wrote the snapshot")
	}
	if out, err := c.script("snapshot.sh", "--url", c.copies[0].http.URL, "--out", snap, "--numbers-bin", bin, "--apply"); err != nil || !strings.Contains(out, "Done") {
		t.Fatal("snapshot")
	}
	// Three more numbers are handed out after the snapshot and lost with it:
	// the highest number seen elsewhere is 8.
	tok = c.claim(1, "r", "w2", 30)
	for n := uint64(5); n < 8; n++ {
		c.append(1, "r", n, tok, fmt.Sprintf("r%d", n+1))
	}
	for i := range c.copies {
		c.stop(i)
	}
	members := c.copies[0].cfg.InitialCluster
	for i, cp := range c.copies {
		dir := filepath.Join(work, fmt.Sprintf("c%d-restored", i))
		if out, err := c.script("restore.sh", "--snapshot", snap, "--data-dir", dir, "--name", cp.cfg.Name,
			"--peer-advertise", cp.cfg.PeerAdvertise, "--initial-cluster", members, "--numbers-bin", bin, "--apply"); err != nil || !strings.Contains(out, "Done") {
			t.Fatal("restore")
		}
		cp.cfg.DataDir = dir
	}
	for i, err := range c.startTogether() {
		if err != nil {
			t.Fatalf("c%d: %v", i, err)
		}
	}
	c.waitReady()
	for i := range c.copies {
		if code, body := get(t, c.copies[i].http.URL+"/readyz"); code != 503 || !strings.Contains(body, "restore-floor.sh") {
			t.Fatalf("readyz on c%d after a restore: %d %q", i, code, body)
		}
	}
	tok2 := c.claim(0, "r", "w3", 30)
	if tok2 < minRevisionBump {
		t.Fatalf("token %d after a restore is not past the revision bump", tok2)
	}
	if code, out := c.append(2, "r", 5, tok2, "too-soon"); code != 409 || out["result"] != FloorNotSet {
		t.Fatalf("append before the floor: %d %v", code, out)
	}
	if out, err := c.script("restore-floor.sh", "--url", c.copies[1].http.URL, "--floor", "r=8", "--margin", "1000"); err != nil || !strings.Contains(out, "at least 1008") {
		t.Fatal("restore-floor dry run")
	}
	if code, _ := c.append(2, "r", 5, tok2, "too-soon"); code != 409 {
		t.Fatal("the dry run opened appends")
	}
	if out, err := c.script("restore-floor.sh", "--url", c.copies[1].http.URL, "--floor", "r=8", "--margin", "1000", "--apply"); err != nil || !strings.Contains(out, "Done") {
		t.Fatal("restore-floor")
	}
	for i := range c.copies {
		if code, body := get(t, c.copies[i].http.URL+"/readyz"); code != 200 {
			t.Fatalf("readyz on c%d after the floor: %d %q", i, code, body)
		}
	}
	if code, out := c.append(2, "r", 5, tok2, "stale-head"); code != 409 || out["result"] != HeadMoved || out["head"] != 1008.0 {
		t.Fatalf("append at the restored head: %d %v", code, out)
	}
	if code, out := c.append(2, "r", 1008, tok2, "r1009"); code != 200 || out["number"] != 1009.0 {
		t.Fatalf("append above the floor: %d %v", code, out)
	}
	r := c.read(1, "r", 0, 0)
	if len(r.Entries) != 6 || r.Entries[4].RequestID != "r5" || r.Entries[5].Number != 1009 {
		t.Fatalf("log after the restore: %+v", r)
	}
	if _, err := Restore(snap, filepath.Join(work, "x"), "c0", c.copies[0].cfg.PeerAdvertise, members, 1000); err == nil {
		t.Fatal("a small revision bump was accepted")
	}
}

// The damaged-disk test. One bit of one entry is flipped in a running
// copy's data file. The periodic comparison raises CORRUPT; every copy then
// refuses reads and appends (late, not wrong); the damaged copy is refused
// at its next start; replace-member.sh replaces it; alarms.sh clears the
// alarm once the copies compare equal; and every acknowledged number is
// still there, on every copy.
func TestDamagedDiskAlarmRefusalAndReplacementByScript(t *testing.T) {
	c := newCluster(t, 3, nil, func(cfg *Config) { cfg.CorruptCheckEvery = time.Second })
	tok := c.claim(0, "d", "w", 60)
	var want []string
	add := func(i int) {
		id := fmt.Sprintf("disk-marker-%02d", len(want)+1)
		if code, out := c.append(i, "d", uint64(len(want)), tok, id); code != 200 {
			t.Fatalf("append %s on c%d: %d %v", id, i, code, out)
		}
		want = append(want, id)
	}
	for range 10 {
		add(len(want) % 3)
	}
	c.checkLogOnEveryCopy("d", want)
	lead := c.leaderIndex()
	f := (lead + 1) % 3
	victim := c.copies[f]
	db := filepath.Join(victim.cfg.DataDir, "member", "snap", "db")
	// etcd commits its store file in batches. Wait until the last entry is in
	// it and nothing more is written, so the page holding entry 5 is the live
	// one and stays put; then flip, and see with etcd's own hash that this
	// copy's data now differs.
	for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(100 * time.Millisecond) {
		if b, _ := os.ReadFile(db); bytes.Contains(b, []byte("disk-marker-10")) {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the last entry never reached the store file")
		}
	}
	time.Sleep(time.Second)
	hits := flipBit(t, db, "disk-marker-05")
	hv, _, _ := victim.svc.etcd.Server.KV().HashStorage().HashByRev(0)
	hl, _, _ := c.copies[lead].svc.etcd.Server.KV().HashStorage().HashByRev(0)
	if hv.Hash == hl.Hash {
		t.Fatal("the flip did not change the copy's store hash")
	}
	t.Logf("flipped one bit of entry 5 in %s's data file while it runs (%d places on disk); its store hash is now %d, the leader c%d's %d", victim.cfg.Name, hits, hv.Hash, lead, hl.Hash)

	start := time.Now()
	var status map[string]any
	for {
		_, status = c.operator(lead, "/admin/status", nil)
		if a, _ := status["alarms"].([]any); len(a) > 0 {
			break
		}
		if time.Since(start) > 30*time.Second {
			t.Fatalf("no alarm 30 s after the damage: %v", status)
		}
		time.Sleep(100 * time.Millisecond)
	}
	t.Logf("alarm after %.1fs: %v", time.Since(start).Seconds(), status["alarms"])

	for i := range c.copies {
		code, out := c.append(i, "d", uint64(len(want)), tok, "during-alarm")
		rc, rout := c.call(i, "/v1/read", map[string]any{"log": "d"})
		yc, ybody := get(t, c.copies[i].http.URL+"/readyz")
		if code != 503 || out["result"] != "not_ready" || rc != 503 || yc != 503 || !strings.Contains(ybody, "CORRUPT") {
			t.Fatalf("c%d during the alarm: append %d %v, read %d %v, readyz %d %q", i, code, out, rc, rout, yc, ybody)
		}
		t.Logf("c%d refuses during the alarm: append %d %v; read %d; readyz %d", i, code, out["result"], rc, yc)
	}

	c.stop(f)
	if svc, err := Start(victim.cfg); err == nil {
		svc.Close()
		t.Fatal("the damaged copy started again")
	} else if !strings.Contains(err.Error(), "scripts/numbers/replace-member.sh") {
		t.Fatalf("refusal does not name the script: %v", err)
	} else {
		t.Logf("restart of the damaged copy refused: %v", err)
	}

	url := c.copies[lead].http.URL
	if out, err := c.script("replace-member.sh", "--url", url, "--copy", victim.cfg.Name, "--data-dir", victim.cfg.DataDir); err != nil || !strings.Contains(out, "Dry run") {
		t.Fatal("replace dry run")
	}
	if _, err := os.Stat(db); err != nil {
		t.Fatal("the dry run moved the data directory")
	}
	if out, err := c.script("replace-member.sh", "--url", url, "--copy", victim.cfg.Name, "--data-dir", victim.cfg.DataDir, "--apply"); err != nil || !strings.Contains(out, "Done") {
		t.Fatal("replace")
	}
	victim.cfg.ClusterState = "existing"
	c.start(f)
	if _, err := c.script("alarms.sh", "--url", url); err != nil {
		t.Fatal("alarms list")
	}
	if out, err := c.script("alarms.sh", "--url", url, "--clear", "--wait", "60", "--apply"); err != nil || !strings.Contains(out, "Done") {
		t.Fatal("clear alarms")
	}
	c.waitReady()
	for range 5 {
		add(len(want) % 3)
	}
	c.checkLogOnEveryCopy("d", want)
	aside, _ := filepath.Glob(victim.cfg.DataDir + ".damaged-*")
	t.Logf("after the replacement: all %d acknowledged numbers on every copy, appends answered on all three; the damaged data is kept at %v", len(want), aside)
}

// etcd's own initial check passes without comparing anything when no peer
// can answer it: the peers are down, or the copy is too far behind for them
// to compare at their revision. Here a damaged copy that is also behind
// starts first, alone, and then its two peers start together; etcd lets all
// three in. The service's own comparison catches it once the copy has caught
// up: the damaged copy never serves, the CORRUPT alarm goes up, and then no
// copy serves a read or an append, and /readyz says why.
func TestDamagedCopyThatEtcdLetsInIsCaughtByThePeerComparison(t *testing.T) {
	c := newCluster(t, 3, nil)
	tok := c.claim(0, "fr", "w", 60)
	for n := range uint64(3) {
		c.append(0, "fr", n, tok, fmt.Sprintf("restart-marker-%d", n+1))
	}
	c.checkLogOnEveryCopy("fr", []string{"restart-marker-1", "restart-marker-2", "restart-marker-3"})
	c.stop(2)
	for n := uint64(3); n < 5; n++ {
		c.append(0, "fr", n, tok, fmt.Sprintf("restart-marker-%d", n+1))
	}
	c.stop(0)
	c.stop(1)
	flipBit(t, filepath.Join(c.copies[2].cfg.DataDir, "member", "snap", "db"), "restart-marker-2")
	c.start(2)
	for i, err := range c.startTogether(0, 1) {
		if err != nil {
			t.Fatalf("c%d did not start: %v", i, err)
		}
	}
	t.Log("all three started: etcd's initial check let the damaged copy c2 in without comparing it")
	for i, cp := range c.copies {
		if err := cp.svc.Ready(t.Context()); err != nil {
			t.Fatal(err)
		}
		deadline := time.Now().Add(15 * time.Second)
		for !strings.Contains(cp.svc.blocked(), "CORRUPT") {
			if c.copies[2].svc.open.Load() {
				t.Fatal("the damaged copy c2 opened")
			}
			if time.Now().After(deadline) {
				t.Fatalf("c%d: %q", i, cp.svc.blocked())
			}
			time.Sleep(20 * time.Millisecond)
		}
	}
	_, status := c.operator(0, "/admin/status", nil)
	t.Logf("alarms: %v", status["alarms"])
	if c.copies[2].svc.open.Load() || !strings.Contains(*c.copies[2].svc.why.Load(), "differs") {
		t.Fatalf("c2: open %v, %q", c.copies[2].svc.open.Load(), *c.copies[2].svc.why.Load())
	}
	for i := range c.copies {
		code, out := c.append(i, "fr", 5, tok, "after-restart")
		rc, _ := c.call(i, "/v1/read", map[string]any{"log": "fr"})
		yc, ybody := get(t, c.copies[i].http.URL+"/readyz")
		if code != 503 || out["result"] != "not_ready" || rc != 503 || yc != 503 || !strings.Contains(ybody, "CORRUPT") {
			t.Fatalf("c%d serves with a damaged copy in the cluster: append %d %v, read %d, readyz %d %q", i, code, out, rc, yc, ybody)
		}
		t.Logf("c%d: append %d, read %d, readyz %d %q", i, code, rc, yc, ybody)
	}
}
