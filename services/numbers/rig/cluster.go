package main

import (
	"bufio"
	"cmp"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/hex"
	"encoding/pem"
	"fmt"
	"math/big"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"
)

// copyProc is one copy of the service, run as its own process with its own
// data directory, peer certificate and log file.
type copyProc struct {
	i                               int
	name, peerURL, httpURL, listen  string
	dataDir, logPath                string
	certFile, keyFile, caFile       string
	initialCluster, corruptInterval string
	callerRef, operatorRef          string
	clusterState                    string // "new" unless a replacement starts with "existing"

	mu         sync.Mutex
	cmd        *exec.Cmd
	expectExit bool
	exited     chan struct{}
}

// freePorts picks n distinct loopback ports. Every listener is held until
// all n are picked: a port closed at once can be handed out again by the next
// pick, and two copies then share a URL ("initial cluster ... has duplicate
// url", CI 2026-12-14).
func freePorts(n int) ([]int, error) {
	ports := make([]int, n)
	for i := range n {
		l, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			return nil, err
		}
		defer l.Close()
		ports[i] = l.Addr().(*net.TCPAddr).Port
	}
	return ports, nil
}

// buildBinary builds the real service binary from src into dir.
func buildBinary(src, dir string) (string, error) {
	bin := filepath.Join(dir, "numbers")
	cmd := exec.Command("go", "build", "-o", bin, "./cmd/numbers")
	cmd.Dir = src
	out, err := cmd.CombinedOutput()
	if err != nil {
		return "", fmt.Errorf("go build ./cmd/numbers in %s: %v\n%s", src, err, out)
	}
	return bin, nil
}

// newCopies lays out three copies on loopback: fixed ports for their whole
// life, so a restarted copy comes back at the same peer address. It returns
// the caller token the rig's client sends; both tokens are written to files
// that the copies read by reference.
func newCopies(dir string, n int) ([]*copyProc, string, error) {
	certs, err := makePKI(filepath.Join(dir, "pki"), n)
	if err != nil {
		return nil, "", err
	}
	var refs [2]string
	var caller string
	for k, name := range []string{"caller-token", "operator-token"} {
		b := make([]byte, 32)
		if _, err := rand.Read(b); err != nil {
			return nil, "", err
		}
		path := filepath.Join(dir, "pki", name)
		if err := os.WriteFile(path, []byte(hex.EncodeToString(b)), 0o600); err != nil {
			return nil, "", err
		}
		refs[k] = "file://" + path
		if k == 0 {
			caller = hex.EncodeToString(b)
		}
	}
	copies := make([]*copyProc, n)
	members := make([]string, n)
	// a peer port and an HTTP port a copy, all distinct
	ports, err := freePorts(2 * n)
	if err != nil {
		return nil, "", err
	}
	for i := range n {
		pp, hp := ports[2*i], ports[2*i+1]
		c := &copyProc{
			i: i, name: fmt.Sprintf("c%d", i),
			peerURL:  fmt.Sprintf("https://127.0.0.1:%d", pp),
			listen:   fmt.Sprintf("127.0.0.1:%d", hp),
			httpURL:  fmt.Sprintf("http://127.0.0.1:%d", hp),
			dataDir:  filepath.Join(dir, fmt.Sprintf("c%d-data", i)),
			logPath:  filepath.Join(dir, fmt.Sprintf("c%d.log", i)),
			certFile: certs[i][0], keyFile: certs[i][1], caFile: certs[i][2],
			// A short periodic check so the copies compare their store
			// hashes many times during a run, not once every 3 hours.
			corruptInterval: "15s",
			callerRef:       refs[0], operatorRef: refs[1],
		}
		members[i] = c.name + "=" + c.peerURL
		copies[i] = c
	}
	for _, c := range copies {
		c.initialCluster = strings.Join(members, ",")
	}
	return copies, caller, nil
}

// startCopy starts copy c as a new process. A copy that exits without the
// rig having stopped it is a failure.
func (r *rig) startCopy(c *copyProc) error {
	f, err := os.OpenFile(c.logPath, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return err
	}
	cmd := exec.Command(r.bin,
		"-name", c.name, "-data-dir", c.dataDir,
		"-peer-listen", c.peerURL, "-peer-advertise", c.peerURL,
		"-initial-cluster", c.initialCluster, "-cluster-state", cmp.Or(c.clusterState, "new"),
		"-peer-cert", c.certFile, "-peer-key", c.keyFile, "-peer-ca", c.caFile,
		"-listen", c.listen, "-corrupt-check-every", c.corruptInterval,
		"-caller-token-ref", c.callerRef, "-operator-token-ref", c.operatorRef,
	)
	cmd.Stdout, cmd.Stderr = f, f
	// Its own process group, so a Ctrl-C at the terminal reaches only the
	// rig, which then stops every copy itself.
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := cmd.Start(); err != nil {
		f.Close()
		return err
	}
	ex := make(chan struct{})
	c.mu.Lock()
	c.cmd, c.expectExit, c.exited = cmd, false, ex
	c.mu.Unlock()
	go func() {
		werr := cmd.Wait()
		f.Close()
		c.mu.Lock()
		expected := c.expectExit
		c.mu.Unlock()
		close(ex)
		if !expected {
			r.fail("copy %s exited by itself (%v); its log is %s", c.name, werr, c.logPath)
		}
	}()
	return nil
}

// stopCopy sends sig to copy c and waits for the process to end.
func (r *rig) stopCopy(c *copyProc, sig syscall.Signal) {
	c.mu.Lock()
	cmd, ex := c.cmd, c.exited
	c.expectExit = true
	c.cmd = nil
	c.mu.Unlock()
	if cmd == nil {
		return
	}
	_ = cmd.Process.Signal(sig)
	select {
	case <-ex:
	case <-time.After(15 * time.Second):
		_ = cmd.Process.Kill()
		<-ex
	}
}

func (c *copyProc) running() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.cmd != nil
}

// killAll stops every copy still running with kill -9. It runs on every way
// out of the rig, so no copy outlives it.
func (r *rig) killAll() {
	var wg sync.WaitGroup
	for _, c := range r.copies {
		wg.Add(1)
		go func() { defer wg.Done(); r.stopCopy(c, syscall.SIGKILL) }()
	}
	wg.Wait()
}

// waitReady waits until copy c answers /readyz with 200: it has a leader
// and can serve a linearizable read.
func (r *rig) waitReady(ctx context.Context, c *copyProc) error {
	deadline := time.Now().Add(60 * time.Second)
	hc := &http.Client{Timeout: time.Second}
	for {
		if !c.running() {
			return fmt.Errorf("copy %s is not running", c.name)
		}
		resp, err := hc.Get(c.httpURL + "/readyz")
		if err == nil {
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				return nil
			}
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("copy %s not ready after 60 s; its log is %s", c.name, c.logPath)
		}
		if err := sleepCtx(ctx, 100*time.Millisecond); err != nil {
			return err
		}
	}
}

// leader returns the index of the copy that says it leads, or -1.
func (r *rig) leader() int {
	hc := &http.Client{Timeout: time.Second}
	for _, c := range r.copies {
		if !c.running() {
			continue
		}
		resp, err := hc.Get(c.httpURL + "/metrics")
		if err != nil {
			continue
		}
		sc := bufio.NewScanner(resp.Body)
		sc.Buffer(make([]byte, 64<<10), 1<<20)
		found := false
		for sc.Scan() {
			if sc.Text() == "etcd_server_is_leader 1" {
				found = true
				break
			}
		}
		resp.Body.Close()
		if found {
			return c.i
		}
	}
	return -1
}

func sleepCtx(ctx context.Context, d time.Duration) error {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-t.C:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// makePKI writes a CA and one peer certificate per copy for 127.0.0.1, each
// usable as server and client, as the service's peer TLS requires.
func makePKI(dir string, n int) ([][3]string, error) {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, err
	}
	caKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	caTmpl := &x509.Certificate{
		SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "numbers rig CA"},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(48 * time.Hour),
		IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign,
	}
	caDER, err := x509.CreateCertificate(rand.Reader, caTmpl, caTmpl, &caKey.PublicKey, caKey)
	if err != nil {
		return nil, err
	}
	caCert, err := x509.ParseCertificate(caDER)
	if err != nil {
		return nil, err
	}
	caFile := filepath.Join(dir, "ca.pem")
	if err := writePEM(caFile, "CERTIFICATE", caDER); err != nil {
		return nil, err
	}
	out := make([][3]string, n)
	for i := range n {
		key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
		if err != nil {
			return nil, err
		}
		tmpl := &x509.Certificate{
			SerialNumber: big.NewInt(int64(i + 2)), Subject: pkix.Name{CommonName: fmt.Sprintf("c%d", i)},
			NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(48 * time.Hour),
			IPAddresses: []net.IP{net.ParseIP("127.0.0.1")},
			KeyUsage:    x509.KeyUsageDigitalSignature,
			ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth, x509.ExtKeyUsageClientAuth},
		}
		der, err := x509.CreateCertificate(rand.Reader, tmpl, caCert, &key.PublicKey, caKey)
		if err != nil {
			return nil, err
		}
		kder, err := x509.MarshalECPrivateKey(key)
		if err != nil {
			return nil, err
		}
		cert := filepath.Join(dir, fmt.Sprintf("c%d.pem", i))
		keyFile := filepath.Join(dir, fmt.Sprintf("c%d-key.pem", i))
		if err := writePEM(cert, "CERTIFICATE", der); err != nil {
			return nil, err
		}
		if err := writePEM(keyFile, "EC PRIVATE KEY", kder); err != nil {
			return nil, err
		}
		out[i] = [3]string{cert, keyFile, caFile}
	}
	return out, nil
}

func writePEM(path, typ string, der []byte) error {
	return os.WriteFile(path, pem.EncodeToMemory(&pem.Block{Type: typ, Bytes: der}), 0o600)
}
