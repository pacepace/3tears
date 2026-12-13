package main

import (
	"fmt"
	"syscall"
	"time"
)

// Each event draws all its random choices from r.rnd up front and in a fixed
// order, so the same seed gives the same schedule of faults and waits. The
// timing between processes still differs from run to run.

// evKillCopy kills one copy with kill -9, half the time the leader, keeps it
// down while the writers carry on, then starts it again.
func (r *rig) evKillCopy(int) string {
	i := r.rnd.IntN(len(r.copies))
	pickLeader := r.rnd.IntN(2) == 0
	down := time.Duration(500+r.rnd.IntN(2500)) * time.Millisecond
	tag := ""
	if pickLeader {
		if l := r.leader(); l >= 0 {
			i, tag = l, " (leader)"
		}
	}
	c := r.copies[i]
	r.stopCopy(c, syscall.SIGKILL)
	if sleepCtx(r.ctx, down) != nil {
		return ""
	}
	if err := r.startCopy(c); err != nil {
		r.fail("start %s: %v", c.name, err)
		return ""
	}
	if err := r.waitReady(r.ctx, c); err != nil {
		r.fail("%v", err)
	}
	return fmt.Sprintf("%s%s down %.1fs", c.name, tag, down.Seconds())
}

// evRestartAll kills all three copies with kill -9 at once and starts them
// all again. Writers keep sending; every call meanwhile is unknown.
func (r *rig) evRestartAll(int) string {
	down := time.Duration(r.rnd.IntN(1000)) * time.Millisecond
	r.killAll()
	if sleepCtx(r.ctx, down) != nil {
		return ""
	}
	r.startAllCopies()
	return fmt.Sprintf("all down %.1fs", down.Seconds())
}

// evRolling restarts the copies one by one, each with kill -9 or a clean
// stop, waiting for each to be ready before the next.
func (r *rig) evRolling(int) string {
	order := r.rnd.Perm(len(r.copies))
	sigs := make([]syscall.Signal, len(order))
	desc := ""
	for k := range order {
		sigs[k] = syscall.SIGTERM
		if r.rnd.IntN(2) == 0 {
			sigs[k] = syscall.SIGKILL
		}
	}
	for k, i := range order {
		c := r.copies[i]
		r.stopCopy(c, sigs[k])
		if err := r.startCopy(c); err != nil {
			r.fail("start %s: %v", c.name, err)
			return ""
		}
		if err := r.waitReady(r.ctx, c); err != nil {
			r.fail("%v", err)
			return ""
		}
		name := "term"
		if sigs[k] == syscall.SIGKILL {
			name = "kill-9"
		}
		desc += fmt.Sprintf("%s:%s ", c.name, name)
		if sleepCtx(r.ctx, 300*time.Millisecond) != nil {
			return ""
		}
	}
	return desc
}

// holder finds a writer that holds a pass, starting at slot from, waiting up
// to 15 s for one.
func (r *rig) holder(from int) *writer {
	deadline := time.Now().Add(15 * time.Second)
	for time.Now().Before(deadline) {
		for k := range r.writers {
			w := r.writers[(from+k)%len(r.writers)]
			if w.hasPass.Load() {
				return w
			}
		}
		if sleepCtx(r.ctx, 100*time.Millisecond) != nil {
			return nil
		}
	}
	return nil
}

// evKillWriter cuts a writer off in the middle of an append: its request is
// cancelled a few microseconds to milliseconds after it starts, and the
// writer is gone without learning the answer. A new writer takes its place
// and must wait out the dead one's pass.
func (r *rig) evKillWriter(int) string {
	from := r.rnd.IntN(len(r.writers))
	after := time.Duration(1+r.rnd.IntN(5000)) * time.Microsecond
	w := r.holder(from)
	if w == nil {
		if !r.failed() {
			r.fail("kill-writer: no writer held a pass for 15 s")
		}
		return ""
	}
	w.killAfter.Store(int64(after))
	select {
	case <-w.done:
	case <-time.After(10 * time.Second):
		w.cancel() // it never reached an append: kill it where it stands
		<-w.done
	}
	nw := r.startWriter(w.slot)
	return fmt.Sprintf("%s cut %s into an append, %s takes its slot", w.id, after, nw.id)
}

// evStaleWriter pauses every writer on one log, one of which holds the pass,
// and keeps them paused until that pass runs out and the rig claims a newer
// one, appends one entry with it and gives it up. With every writer of the
// log paused the log is quiet, so its head stays put. Then the old pass is
// tried again, and every call must answer not_writer: its next append as it
// would have sent it, the same append at the log's current head (so only the
// token check stands in the way), a renew and a release.
func (r *rig) evStaleWriter(round int) string {
	ls := r.logs[r.rnd.IntN(len(r.logs))]
	var paused []*writer
	resumeAll := func() {
		for _, pw := range paused {
			select {
			case pw.resume <- struct{}{}:
			case <-pw.done:
			}
		}
		paused = nil
	}
	defer resumeAll()
	var w *writer
	var info passInfo
	deadline := time.Now().Add(20 * time.Second)
	for info.token == 0 {
		if r.failed() {
			return ""
		}
		if time.Now().After(deadline) {
			r.fail("stale-writer: could not pause the writers of log %s with one of them holding its pass", ls.name)
			return ""
		}
		all := true
		for _, cand := range r.writers {
			if cand.ls != ls {
				continue
			}
			reply := make(chan passInfo, 1)
			select {
			case cand.pause <- reply:
				paused = append(paused, cand)
				if pi := <-reply; pi.token != 0 {
					w, info = cand, pi
				}
			case <-cand.done:
			case <-time.After(10 * time.Second):
				all = false
			}
		}
		if info.token == 0 || !all {
			w, info = nil, passInfo{}
			resumeAll()
			if sleepCtx(r.ctx, 200*time.Millisecond) != nil {
				return ""
			}
		}
	}
	paused0 := time.Now()
	thief := ""
	for thief == "" {
		if time.Since(paused0) > 30*time.Second {
			r.fail("stale-writer: the rig could not claim log %s 30 s after %s stopped renewing (ttl %d s)", ls.name, w.id, passTTL)
			return ""
		}
		if time.Since(paused0) > passTTL*time.Second {
			thief = r.thiefClaim(round, ls, info.token)
		}
		if r.failed() || sleepCtx(r.ctx, 300*time.Millisecond) != nil {
			return ""
		}
	}
	waited := time.Since(paused0)
	head, err := r.readHead(r.ctx, r.route, ls.name)
	if err != nil {
		r.fail("%v", err)
		return ""
	}
	for k, expect := range []uint64{info.head, head} {
		id := fmt.Sprintf("%s-stale%d-%c", w.id, round, 'a'+k)
		req := appendReq{
			Log: ls.name, ExpectHead: expect, Token: info.token, RequestID: id,
			Tables: []string{"t_" + ls.name}, File: fileOf(ls.name, id), SHA256: shaOf(id),
		}
		ls.noteSent(id, expect, info.token)
		res, retries, err := r.appendDefinite(r.ctx, r.route, req)
		if err != nil {
			r.fail("%v", err)
			return ""
		}
		r.settle(r.ctx, r.route, ls, req, res, retries)
		if res.Result != "not_writer" {
			r.fail("stale pass accepted: log %s, %s's old token %d, expect_head %d answered %s (number %d)",
				ls.name, w.id, info.token, expect, res.Result, res.Number)
			return ""
		}
		r.stats.staleRefused.Add(1)
	}
	for _, path := range []string{"/v1/renew", "/v1/release"} {
		res, err := r.passDefinite(r.ctx, r.route, path, passReq{Log: ls.name, Token: info.token})
		if err != nil {
			r.fail("%v", err)
			return ""
		}
		if res.Result != "not_writer" {
			r.fail("stale pass accepted: %s with %s's old token %d answered %s", path, w.id, info.token, res.Result)
			return ""
		}
		r.stats.staleRefused.Add(1)
	}
	return fmt.Sprintf("%s paused %.1fs, pass taken by %s, 4 stale calls refused", w.id, waited.Seconds(), thief)
}

// thiefClaim tries once to claim a log for the rig itself. If it gets the
// pass it checks the new token is above the stale one, appends one entry and
// gives the pass up. It returns its writer id when it got the pass.
func (r *rig) thiefClaim(round int, ls *logState, stale int64) string {
	id := fmt.Sprintf("thief%d", round)
	var out passResp
	code, err := r.cl.post(r.ctx, r.route.IntN(len(r.copies)), "/v1/claim",
		passReq{Log: ls.name, WriterID: id, TTLSeconds: passTTL}, &out)
	if err != nil || code != 200 || out.Result != "claimed" {
		return ""
	}
	ls.noteClaim(out.Token)
	if out.Token <= stale {
		r.fail("log %s: a new claim got token %d, not above the stale pass's %d", ls.name, out.Token, stale)
		return ""
	}
	if maxAcked, _ := ls.snapshot(); out.Head < maxAcked {
		r.fail("log %s: claim by %s answered head %d, below %d already acknowledged", ls.name, id, out.Head, maxAcked)
		return ""
	}
	reqID := id + "-1"
	req := appendReq{
		Log: ls.name, ExpectHead: out.Head, Token: out.Token, RequestID: reqID,
		Tables: []string{"t_" + ls.name}, File: fileOf(ls.name, reqID), SHA256: shaOf(reqID),
	}
	ls.noteSent(reqID, out.Head, out.Token)
	res, retries, err := r.appendDefinite(r.ctx, r.route, req)
	if err != nil {
		r.fail("%v", err)
		return ""
	}
	r.settle(r.ctx, r.route, ls, req, res, retries)
	if res.Result != "committed" {
		r.fail("log %s: %s holds a fresh pass but its append answered %s", ls.name, id, res.Result)
		return ""
	}
	_, _ = r.passDefinite(r.ctx, r.route, "/v1/release", passReq{Log: ls.name, Token: out.Token})
	return id
}
