package main

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"
)

// probe is one copy's probe log and the pass the prober appends with.
type probe struct {
	log      string
	token    int64
	head     uint64
	offset   int64
	accepted time.Time
	refused  int64
}

// cleanLine is what a copy logs once its data compared equal with a peer;
// only then does it accept a log call.
const cleanLine = "numbers: peer data comparison clean"

// probedRestart kills all three copies, waits down, starts them all and
// checks that no copy accepts an append before it has compared its data
// with a peer. Before the kill each copy gets a probe log with a pass of its
// own. From the moment each copy starts, a prober sends one append to that
// copy only, again and again, until it commits. The append must not commit
// before the time the copy logged its clean comparison. Etcd's own initial
// check cannot compare anything in a full restart (no peer is up to answer
// it), so this comparison is the one that stands between a damaged copy and
// a commit.
func (r *rig) probedRestart(down time.Duration) string {
	probes := r.claimProbes("")
	if probes == nil {
		return ""
	}
	r.killAll()
	if sleepCtx(r.ctx, down) != nil {
		return ""
	}
	var wg sync.WaitGroup
	for i, c := range r.copies {
		p := probes[i]
		if st, err := os.Stat(c.logPath); err == nil {
			p.offset = st.Size()
		}
		if err := r.startCopy(c); err != nil {
			r.fail("start %s: %v", c.name, err)
			return ""
		}
		wg.Add(1)
		go func() {
			defer wg.Done()
			req := appendReq{Log: p.log, ExpectHead: p.head, Token: p.token, RequestID: p.log + "-probe",
				Tables: []string{"probe"}, File: fileOf(p.log, p.log+"-probe"), SHA256: shaOf(p.log + "-probe")}
			ctx, cancel := context.WithTimeout(r.ctx, answerWithin)
			defer cancel()
			for ctx.Err() == nil {
				var out appendResp
				code, err := r.cl.post(ctx, i, "/v1/append", req, &out)
				switch {
				case err == nil && code == http.StatusOK && out.Result == "committed":
					p.accepted = time.Now()
					return
				case err == nil && code == http.StatusServiceUnavailable && out.Result == "not_ready":
					p.refused++
				case err == nil && code != http.StatusServiceUnavailable:
					r.fail("probe on %s answered %d %+v", c.name, code, out)
					return
				}
				_ = sleepCtx(ctx, 20*time.Millisecond)
			}
		}()
	}
	for _, c := range r.copies {
		if err := r.waitReady(r.ctx, c); err != nil {
			r.fail("%v", err)
			return ""
		}
	}
	wg.Wait()
	refused := make([]string, len(r.copies))
	for i, c := range r.copies {
		p := probes[i]
		if p.accepted.IsZero() {
			r.fail("probe on %s never committed after the full restart", c.name)
			return ""
		}
		clean, err := cleanSince(c.logPath, p.offset)
		if err != nil {
			r.fail("%s: %v", c.name, err)
			return ""
		}
		if p.accepted.Before(clean) {
			r.fail("%s accepted an append at %s, before its peer data comparison at %s", c.name,
				p.accepted.Format(time.RFC3339Nano), clean.Format(time.RFC3339Nano))
			return ""
		}
		r.stats.probesChecked.Add(1)
		r.stats.probeRefusals.Add(p.refused)
		refused[i] = fmt.Sprint(p.refused)
	}
	return "probes: no append before the peer comparison, refused while waiting [" + strings.Join(refused, " ") + "]"
}

// cleanSince returns the time of the first clean comparison a copy logged
// after offset in its log file.
func cleanSince(path string, offset int64) (time.Time, error) {
	f, err := os.Open(path)
	if err != nil {
		return time.Time{}, err
	}
	defer f.Close()
	if _, err := f.Seek(offset, 0); err != nil {
		return time.Time{}, err
	}
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 64<<10), 1<<20)
	for sc.Scan() {
		if !strings.Contains(sc.Text(), cleanLine) {
			continue
		}
		var l struct {
			TS float64 `json:"ts"`
		}
		if err := json.Unmarshal(sc.Bytes(), &l); err != nil {
			return time.Time{}, err
		}
		return time.Unix(0, int64(l.TS*1e9)), nil
	}
	return time.Time{}, fmt.Errorf("no %q line in %s after the restart", cleanLine, path)
}
