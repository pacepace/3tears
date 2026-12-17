package numbers

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"fmt"
	"io"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"

	clientv3 "go.etcd.io/etcd/client/v3"
)

// testPKI is a CA plus one peer certificate per copy, for 127.0.0.1.
type testPKI struct {
	dir    string
	caCert *x509.Certificate
	caKey  *ecdsa.PrivateKey
}

func writePEM(t *testing.T, path, typ string, der []byte) {
	t.Helper()
	if err := os.WriteFile(path, pem.EncodeToMemory(&pem.Block{Type: typ, Bytes: der}), 0o600); err != nil {
		t.Fatal(err)
	}
}

func newPKI(t *testing.T) *testPKI {
	t.Helper()
	key, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "numbers test CA"},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(24 * time.Hour),
		IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign,
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	cert, _ := x509.ParseCertificate(der)
	p := &testPKI{dir: t.TempDir(), caCert: cert, caKey: key}
	writePEM(t, filepath.Join(p.dir, "ca.pem"), "CERTIFICATE", der)
	return p
}

// leaf issues copy i's certificate, usable as both server and client.
func (p *testPKI) leaf(t *testing.T, i int) (certFile, keyFile, caFile string) {
	t.Helper()
	key, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(int64(i + 2)), Subject: pkix.Name{CommonName: fmt.Sprintf("c%d", i)},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(24 * time.Hour),
		IPAddresses: []net.IP{net.ParseIP("127.0.0.1")},
		KeyUsage:    x509.KeyUsageDigitalSignature,
		ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth, x509.ExtKeyUsageClientAuth},
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, p.caCert, &key.PublicKey, p.caKey)
	if err != nil {
		t.Fatal(err)
	}
	kder, _ := x509.MarshalECPrivateKey(key)
	certFile = filepath.Join(p.dir, fmt.Sprintf("c%d.pem", i))
	keyFile = filepath.Join(p.dir, fmt.Sprintf("c%d-key.pem", i))
	writePEM(t, certFile, "CERTIFICATE", der)
	writePEM(t, keyFile, "EC PRIVATE KEY", kder)
	return certFile, keyFile, filepath.Join(p.dir, "ca.pem")
}

func TestStartupRefusals(t *testing.T) {
	pki := newPKI(t)
	cert, key, ca := pki.leaf(t, 0)
	callerRef, operatorRef := tokenRefs(t)
	good := func() Config {
		return Config{
			Name: "c0", DataDir: t.TempDir(),
			PeerListenURL: "https://127.0.0.1:1", PeerAdvertise: "https://127.0.0.1:1",
			InitialCluster: "c0=https://127.0.0.1:1",
			PeerCertFile:   cert, PeerKeyFile: key, PeerCAFile: ca, LogOutput: io.Discard,
			CallerTokenRef: callerRef, OperatorTokenRef: operatorRef,
		}
	}
	t.Setenv("NUMBERS_TEST_SHORT_TOKEN", "short")
	cases := []struct {
		name  string
		edit  func(*Config)
		fixIs string // part of the message that names the fix
	}{
		{"unsafe no-fsync", func(c *Config) { c.UnsafeNoFsync = true }, "remove the unsafe no-fsync setting"},
		{"plain peer listen", func(c *Config) { c.PeerListenURL = "http://127.0.0.1:1" }, "use https:// peer addresses"},
		{"plain peer in cluster", func(c *Config) { c.InitialCluster = "c0=https://127.0.0.1:1,c1=http://10.0.0.2:2380" }, "use https:// peer addresses"},
		{"test-only plain peers off loopback", func(c *Config) {
			c.TestOnlyPlainLoopbackPeers = true
			c.PeerListenURL, c.PeerAdvertise = "http://10.0.0.1:2380", "http://10.0.0.1:2380"
			c.InitialCluster = "c0=http://10.0.0.1:2380"
		}, "turn the test-only setting off"},
		{"test-only plain peers with https", func(c *Config) { c.TestOnlyPlainLoopbackPeers = true }, "turn the test-only setting off"},
		{"missing peer certificate", func(c *Config) { c.PeerCertFile = "" }, "mount the peer certificate"},
		{"unreadable peer key", func(c *Config) { c.PeerKeyFile = filepath.Join(t.TempDir(), "absent.pem") }, "mount the peer certificate"},
		{"missing peer CA", func(c *Config) { c.PeerCAFile = "" }, "mount the peer certificate"},
		{"quota over 8 GiB", func(c *Config) { c.QuotaBytes = 8<<30 + 1 }, "set the quota to 8 GiB or less"},
		{"corruption check off", func(c *Config) { c.CorruptCheckEvery = -1 }, "cannot be turned off"},
		{"bad cluster state", func(c *Config) { c.ClusterState = "maybe" }, "set one of them"},
		{"existing cluster, empty data dir", func(c *Config) { c.ClusterState = "existing" }, "scripts/numbers/replace-member.sh"},
		{"no caller token", func(c *Config) { c.CallerTokenRef = "" }, "never put the token itself on the command line"},
		{"token value instead of a reference", func(c *Config) { c.OperatorTokenRef = operatorToken }, "never put the token itself on the command line"},
		{"unreadable token file", func(c *Config) { c.CallerTokenRef = "file:///nonexistent/caller" }, "mount the token file"},
		{"short token", func(c *Config) { c.CallerTokenRef = "env://NUMBERS_TEST_SHORT_TOKEN" }, "openssl rand -hex 32"},
		{"unset env token", func(c *Config) { c.CallerTokenRef = "env://NUMBERS_TEST_UNSET_TOKEN" }, "openssl rand -hex 32"},
		{"same token twice", func(c *Config) { c.OperatorTokenRef = callerRef }, "give each its own token"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cfg := good()
			tc.edit(&cfg)
			svc, err := Start(cfg)
			if err == nil {
				svc.Close()
				t.Fatal("started; want a refusal")
			}
			if !IsRefusal(err) || !strings.Contains(err.Error(), "Fix: ") || !strings.Contains(err.Error(), tc.fixIs) {
				t.Fatalf("refusal %q does not name the fix %q", err, tc.fixIs)
			}
			if strings.Contains(err.Error(), callerToken) || strings.Contains(err.Error(), operatorToken) {
				t.Fatalf("refusal shows a token: %q", err)
			}
		})
	}
	// The good config passes validation (it is not started: port 1 is unusable).
	cfg := good()
	if err := cfg.validate(); err != nil || cfg.QuotaBytes != defaultQuotaBytes || cfg.CorruptCheckEvery != defaultCorruptCheckEvery {
		t.Fatalf("good config: %v %+v", err, cfg)
	}
}

// A copy whose data differs from its peers is refused at start by etcd's
// initial corruption check, and the refusal names the replacement script.
func TestInitialCorruptionCheckRefusesDamagedCopy(t *testing.T) {
	c := newCluster(t, 3, nil)
	tok := c.claim(0, "dmg", "w", 30)
	marker := "corruption-marker-0123456789"
	if code, _ := c.append(0, "dmg", 0, tok, marker); code != 200 {
		t.Fatal("append")
	}
	c.checkLogOnEveryCopy("dmg", []string{marker})
	c.stop(2)

	// Flip one byte inside the stored value wherever it appears in the
	// copy's bbolt file. bbolt checksums only its meta pages, so the file
	// still opens; only the hash comparison with the peers can see it.
	db := filepath.Join(c.copies[2].cfg.DataDir, "member", "snap", "db")
	data, err := os.ReadFile(db)
	if err != nil {
		t.Fatal(err)
	}
	hits := 0
	for off := bytes.Index(data, []byte(marker)); off >= 0; {
		data[off] = 'C'
		hits++
		next := bytes.Index(data[off+1:], []byte(marker))
		if next < 0 {
			break
		}
		off += 1 + next
	}
	if hits == 0 {
		t.Fatal("marker not found in the bbolt file")
	}
	if err := os.WriteFile(db, data, 0o600); err != nil {
		t.Fatal(err)
	}

	cfg := c.copies[2].cfg
	svc, err := Start(cfg)
	if err == nil {
		svc.Close()
		t.Fatal("damaged copy started")
	}
	if !IsRefusal(err) || !strings.Contains(err.Error(), "scripts/numbers/replace-member.sh") {
		t.Fatalf("refusal does not name the fix: %v", err)
	}
	// The healthy two keep serving every acknowledged entry.
	c.checkLogOnEveryCopy("dmg", []string{marker})
}

// No request can make the service touch a key outside /n/<log>/ for a valid
// log name, and nothing but the three key shapes ever exists.
func TestNoHandlerReachesAKeyOutsideItsLogPrefix(t *testing.T) {
	c := newCluster(t, 1, nil)
	tok := c.claim(0, "ok", "w", 10)
	c.append(0, "ok", 0, tok, "r1")

	hostile := []string{"", "../x", "a/b", "/n/ok", "ok/head", "a b", "ok\x00", "x/../../etc", "é", strings.Repeat("a", 65), "1abc", "a-b", "a.b", "*"}
	for _, log := range hostile {
		for _, req := range []struct {
			path string
			body map[string]any
		}{
			{"/v1/append", appendBody(log, 0, tok, "h1")},
			{"/v1/read", map[string]any{"log": log}},
			{"/v1/claim", map[string]any{"log": log, "writer_id": "w", "ttl_seconds": 10}},
			{"/v1/renew", map[string]any{"log": log, "token": tok}},
			{"/v1/release", map[string]any{"log": log, "token": tok}},
		} {
			if code, out := c.call(0, req.path, req.body); code != 400 {
				t.Fatalf("%s with log %q: %d %v; want 400", req.path, log, code, out)
			}
		}
	}
	// Fields that could carry a key elsewhere are refused too.
	bad := appendBody("ok", 1, tok, "r2")
	bad["key"] = "/other"
	if code, _ := c.call(0, "/v1/append", bad); code != 400 {
		t.Fatalf("unknown field accepted: %d", code)
	}
	for _, path := range []string{"/v1/get", "/v1/put", "/v1/delete", "/v1/txn", "/v3/kv/range", "/v1/append/../put"} {
		if code, _ := c.call(0, path, map[string]any{"key": "/x"}); code != 404 {
			t.Fatalf("%s: %d; want 404", path, code)
		}
	}
	if resp, err := http.Get(c.copies[0].http.URL + "/v1/append"); err != nil || resp.StatusCode != 405 {
		t.Fatalf("GET append: %v %v", err, resp)
	}

	all, err := c.copies[0].svc.cli.Get(context.Background(), "\x00", clientv3.WithFromKey())
	if err != nil {
		t.Fatal(err)
	}
	shape := regexp.MustCompile(`^/n/[A-Za-z_][A-Za-z0-9_]{0,63}/(head|writer|log/[0-9]{20})$`)
	for _, kv := range all.Kvs {
		if !shape.Match(kv.Key) || !strings.HasPrefix(string(kv.Key), "/n/ok/") {
			t.Fatalf("key outside the log prefix: %q", kv.Key)
		}
	}
	if len(all.Kvs) != 3 {
		t.Fatalf("want head, writer and one entry; got %d keys", len(all.Kvs))
	}
}

func TestRemovedMemberStopsItsProcess(t *testing.T) {
	c := newCluster(t, 3, nil)
	victim := c.copies[2].svc.etcd.Server.MemberID()
	// etcd refuses membership changes until every peer has been connected for
	// its health interval (5 s), so retry until it accepts.
	for deadline := time.Now().Add(20 * time.Second); ; {
		_, err := c.copies[0].svc.cli.MemberRemove(context.Background(), uint64(victim))
		if err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal(err)
		}
		time.Sleep(250 * time.Millisecond)
	}
	select {
	case reason := <-c.copies[2].fatal:
		if !strings.Contains(reason, "removed") {
			t.Fatalf("reason %q", reason)
		}
	case <-time.After(20 * time.Second):
		t.Fatal("removed member kept running")
	}
	// The other two still form a cluster. Right after the removal a call may
	// answer 503 unknown while they settle a leader (the caller repeats), so
	// each try uses a log of its own until one claim and append commit.
	for try, deadline := 0, time.Now().Add(30*time.Second); ; try++ {
		log := fmt.Sprintf("after%d", try)
		code, out := c.call(0, "/v1/claim", map[string]any{"log": log, "writer_id": "w", "ttl_seconds": 10})
		if code == 200 {
			if code, _ = c.append(1, log, 0, int64(out["token"].(float64)), "r1"); code == 200 {
				break
			}
		}
		if code != 503 || time.Now().After(deadline) {
			t.Fatalf("the two remaining copies do not serve: %d %v", code, out)
		}
		time.Sleep(250 * time.Millisecond)
	}
}

func TestHandlerPanicStopsTheProcess(t *testing.T) {
	fatal := make(chan string, 1)
	s := &Service{cfg: Config{OnFatal: func(r string) { fatal <- r }}, logw: newNonBlockingWriter(io.Discard)}
	s.log = newLogger(s.logw)
	h := s.recoverFatal(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { panic("member missing") }))
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest("POST", "/v1/read", nil))
	if rec.Code != 500 || !strings.Contains(<-fatal, "member missing") {
		t.Fatalf("panic not treated as fatal: %d", rec.Code)
	}
}

func TestPeersRequireTLSClientCertificates(t *testing.T) {
	pki := newPKI(t)
	c := newCluster(t, 3, pki)
	tok := c.claim(0, "tls", "w", 10)
	for n := range uint64(5) {
		if code, out := c.append(int(n%3), "tls", n, tok, fmt.Sprintf("t%d", n+1)); code != 200 {
			t.Fatalf("append over TLS peers: %d %v", code, out)
		}
	}
	c.checkLogOnEveryCopy("tls", []string{"t1", "t2", "t3", "t4", "t5"})

	pool := x509.NewCertPool()
	pool.AddCert(pki.caCert)
	peer := strings.Replace(c.copies[0].cfg.PeerAdvertise, "https://", "", 1)
	// Without a client certificate, and with one from another CA, the peer
	// port refuses the connection.
	other := newPKI(t)
	oc, ok, _ := other.leaf(t, 0)
	otherCert, err := tls.LoadX509KeyPair(oc, ok)
	if err != nil {
		t.Fatal(err)
	}
	for name, certs := range map[string][]tls.Certificate{"no client cert": nil, "foreign CA": {otherCert}} {
		client := &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{TLSClientConfig: &tls.Config{RootCAs: pool, Certificates: certs}}}
		resp, err := client.Get("https://" + peer + "/members")
		if err == nil {
			resp.Body.Close()
			t.Fatalf("%s: peer port answered %d", name, resp.StatusCode)
		}
	}
}

func TestLogWriterNeverBlocks(t *testing.T) {
	stall := make(chan struct{})
	defer close(stall)
	w := newNonBlockingWriter(writerFunc(func(p []byte) (int, error) { <-stall; return len(p), nil }))
	start := time.Now()
	for range logQueueLines * 3 {
		_, _ = w.Write([]byte("line\n"))
	}
	if el := time.Since(start); el > 2*time.Second {
		t.Fatalf("writes blocked for %v on a stalled output", el)
	}
	if w.dropped.Load() < logQueueLines {
		t.Fatalf("dropped %d; want at least %d", w.dropped.Load(), logQueueLines)
	}
}

type writerFunc func([]byte) (int, error)

func (f writerFunc) Write(p []byte) (int, error) { return f(p) }

func TestHealthReadyAndMetrics(t *testing.T) {
	c := newCluster(t, 3, nil)
	tok := c.claim(0, "m", "w", 10)
	c.append(0, "m", 0, tok, "r1")
	c.append(0, "m", 0, tok, "r-other") // head_moved
	for _, path := range []string{"/healthz", "/readyz"} {
		resp, err := http.Get(c.copies[1].http.URL + path)
		if err != nil || resp.StatusCode != 200 {
			t.Fatalf("%s: %v %v", path, err, resp)
		}
		resp.Body.Close()
	}
	resp, err := http.Get(c.copies[0].http.URL + "/metrics")
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	for _, want := range []string{
		`numbers_append_total{result="committed"} 1`,
		`numbers_append_total{result="head_moved"} 1`,
		"numbers_append_seconds_bucket",
		`numbers_head{log="m"} 1`,
		`numbers_writer_changes_total{log="m"} 1`,
		"numbers_followers 0",
		`numbers_alarm{type="CORRUPT"} 0`,
		`numbers_alarm{type="NOSPACE"} 0`,
		"numbers_log_lines_dropped_total",
		"numbers_serving 1",
		// etcd's own metrics come out on the same port.
		"etcd_disk_wal_fsync_duration_seconds",
		"etcd_server_has_leader",
	} {
		if !strings.Contains(string(body), want) {
			t.Errorf("metrics missing %q", want)
		}
	}
}
