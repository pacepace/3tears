package main

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

// damagedRestart flips a bit in one copy's store file during a full restart
// in a way etcd's own start check cannot see, and checks that no copy then
// accepts an append, until the copy is replaced by script.
//
// The victim is killed first and falls behind while the writers carry on.
// Then the other two are killed, one stored entry is damaged on the victim's
// disk, and the victim starts alone: its check finds no peer up and passes.
// The other two start next: their checks cannot compare with a copy behind
// their revision and pass too. All three are in. Once the victim catches up,
// the service's own peer comparison sees the difference: the victim must
// never commit an append (a prober keeps trying it, and every answer must be
// 503 not_ready), and the CORRUPT alarm it raises closes every copy. Then scripts/numbers/replace-member.sh replaces the
// victim, it rejoins with -cluster-state existing, scripts/numbers/alarms.sh
// clears any CORRUPT alarm once all three compare equal, and the writers go
// on. The checks of the run and the final check cover every number.
func (r *rig) damagedRestart(src string) string {
	v := r.copies[r.rnd.IntN(len(r.copies))]
	ls := r.logs[0]
	ls.mu.Lock()
	id, ok := ls.acked[1]
	ls.mu.Unlock()
	if !ok {
		r.fail("damaged restart: log %s has no acknowledged entry 1 to damage", ls.name)
		return ""
	}
	marker := []byte(fileOf(ls.name, id))
	probes := r.claimProbes("damage")
	if probes == nil {
		return ""
	}
	p := probes[v.i]
	r.stopCopy(v, syscall.SIGKILL)
	if sleepCtx(r.ctx, 1500*time.Millisecond) != nil {
		return ""
	}
	for _, c := range r.copies {
		r.stopCopy(c, syscall.SIGKILL)
	}
	db := filepath.Join(v.dataDir, "member", "snap", "db")
	data, err := os.ReadFile(db)
	if err != nil {
		r.fail("damaged restart: %v", err)
		return ""
	}
	hits := 0
	for off := 0; ; off++ {
		k := bytes.Index(data[off:], marker)
		if k < 0 {
			break
		}
		off += k
		data[off] ^= 1
		hits++
	}
	if hits == 0 {
		r.fail("damaged restart: entry %s not found in %s", marker, db)
		return ""
	}
	if err := os.WriteFile(db, data, 0o600); err != nil {
		r.fail("damaged restart: %v", err)
		return ""
	}
	if err := r.startCopy(v); err != nil || !r.waitHealthy(v) {
		r.fail("damaged restart: start %s alone: %v", v.name, err)
		return ""
	}
	for _, c := range r.copies {
		if c != v {
			if err := r.startCopy(c); err != nil {
				r.fail("damaged restart: start %s: %v", c.name, err)
				return ""
			}
		}
	}
	// The victim must refuse every probe; every copy must end up closed by
	// the CORRUPT alarm.
	pctx, stop := context.WithCancel(r.ctx)
	var refused atomic.Int64
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		req := appendReq{Log: p.log, ExpectHead: p.head, Token: p.token, RequestID: p.log + "-probe",
			Tables: []string{"probe"}, File: fileOf(p.log, p.log+"-probe"), SHA256: shaOf(p.log + "-probe")}
		for pctx.Err() == nil {
			var out appendResp
			code, err := r.cl.post(pctx, v.i, "/v1/append", req, &out)
			switch {
			case err == nil && code == http.StatusServiceUnavailable && out.Result == "not_ready":
				refused.Add(1)
			case err == nil && code == http.StatusOK:
				r.fail("the damaged copy %s committed an append", v.name)
				return
			}
			_ = sleepCtx(pctx, 20*time.Millisecond)
		}
	}()
	for _, c := range r.copies {
		if !r.waitReadyzSays(c, "CORRUPT") {
			stop()
			wg.Wait()
			return ""
		}
	}
	_ = sleepCtx(r.ctx, 3*time.Second)
	stop()
	wg.Wait()
	if r.failed() {
		return ""
	}

	healthy := r.copies[(v.i+1)%len(r.copies)]
	r.stopCopy(v, syscall.SIGKILL)
	scripts := filepath.Join(src, "..", "..", "scripts", "numbers")
	if !r.script(scripts, "replace-member.sh", "--url", healthy.httpURL, "--copy", v.name, "--data-dir", v.dataDir, "--apply") {
		return ""
	}
	v.clusterState = "existing"
	err = r.startCopy(v)
	v.clusterState = ""
	if err != nil {
		r.fail("damaged restart: start the replaced %s: %v", v.name, err)
		return ""
	}
	if !r.script(scripts, "alarms.sh", "--url", healthy.httpURL, "--clear", "--wait", "60", "--apply") {
		return ""
	}
	for _, c := range r.copies {
		if err := r.waitReady(r.ctx, c); err != nil {
			r.fail("damaged restart: %v", err)
			return ""
		}
	}
	return fmt.Sprintf("%s damaged (%d places), let in by etcd's start check; it refused %d probe appends, CORRUPT closed every copy; replaced by script", v.name, hits, refused.Load())
}

// claimProbes gives each copy a probe log of its own with a pass.
func (r *rig) claimProbes(tag string) []*probe {
	r.probeRound++
	probes := make([]*probe, len(r.copies))
	for i := range r.copies {
		p := &probe{log: fmt.Sprintf("rig_probe_%s%d_%d", tag, r.probeRound, i)}
		out, err := r.passDefinite(r.ctx, r.route, "/v1/claim", passReq{Log: p.log, WriterID: "prober", TTLSeconds: 60})
		if err != nil || out.Result != "claimed" {
			r.fail("probe claim on %s: %v %+v", p.log, err, out)
			return nil
		}
		p.token, p.head = out.Token, out.Head
		probes[i] = p
	}
	return probes
}

// waitHealthy waits until copy c's HTTP port answers, which it does only
// once etcd has started (after its start check).
func (r *rig) waitHealthy(c *copyProc) bool {
	hc := &http.Client{Timeout: time.Second}
	for deadline := time.Now().Add(60 * time.Second); time.Now().Before(deadline); {
		if resp, err := hc.Get(c.httpURL + "/healthz"); err == nil {
			resp.Body.Close()
			return true
		}
		if !c.running() || sleepCtx(r.ctx, 100*time.Millisecond) != nil {
			return false
		}
	}
	return false
}

// waitReadyzSays waits until copy c's /readyz answers 503 with want in its
// reason.
func (r *rig) waitReadyzSays(c *copyProc, want string) bool {
	hc := &http.Client{Timeout: time.Second}
	last := ""
	for deadline := time.Now().Add(60 * time.Second); time.Now().Before(deadline); {
		if resp, err := hc.Get(c.httpURL + "/readyz"); err == nil {
			b, _ := io.ReadAll(resp.Body)
			resp.Body.Close()
			last = fmt.Sprintf("%d %s", resp.StatusCode, strings.TrimSpace(string(b)))
			if resp.StatusCode == http.StatusServiceUnavailable && strings.Contains(last, want) {
				return true
			}
		}
		if sleepCtx(r.ctx, 100*time.Millisecond) != nil {
			return false
		}
	}
	r.fail("damaged restart: %s's /readyz never said %q (last: %s)", c.name, want, last)
	return false
}

// script runs one of the operator scripts with the operator token by
// reference, as an operator would, and fails the run if it fails.
func (r *rig) script(dir, name string, args ...string) bool {
	cmd := exec.CommandContext(r.ctx, "bash", append([]string{filepath.Join(dir, name)}, args...)...)
	cmd.Env = append(os.Environ(), "NUMBERS_OPERATOR_TOKEN_REF="+r.copies[0].operatorRef)
	out, err := cmd.CombinedOutput()
	f, ferr := os.OpenFile(filepath.Join(r.dir, "scripts.log"), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if ferr == nil {
		fmt.Fprintf(f, "$ %s %s\n%s\n", name, strings.Join(args, " "), out)
		f.Close()
	}
	if err != nil {
		r.fail("%s failed (%v); its output is in %s", name, err, filepath.Join(r.dir, "scripts.log"))
		return false
	}
	return true
}
