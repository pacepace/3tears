package main

import (
	"context"
	"fmt"
	"math/rand/v2"
	"sync/atomic"
	"time"
)

const (
	passTTL    = 3 // seconds; short so a dead writer's pass frees up quickly
	renewEvery = time.Second
)

// passInfo is a writer's pass as it stood when the writer was paused.
type passInfo struct {
	token int64
	head  uint64
}

// writer is one caller appending to one log. Several writers may share a
// log; only the one holding the pass appends, the others wait to claim it.
type writer struct {
	r      *rig
	id     string
	slot   int
	ls     *logState
	rnd    *rand.Rand
	ctx    context.Context
	cancel context.CancelFunc

	pause     chan chan passInfo
	resume    chan struct{}
	killAfter atomic.Int64 // >0: cut the next append this many nanoseconds after it starts
	done      chan struct{}
	hasPass   atomic.Bool

	token int64
	head  uint64
	seq   int
}

func (r *rig) startWriter(slot int) *writer {
	n := r.writerCount.Add(1)
	ctx, cancel := context.WithCancel(r.ctx)
	w := &writer{
		r: r, id: fmt.Sprintf("w%d", n), slot: slot, ls: r.logs[slot%len(r.logs)],
		rnd: rand.New(rand.NewPCG(uint64(r.seed), uint64(n))),
		ctx: ctx, cancel: cancel,
		pause: make(chan chan passInfo), resume: make(chan struct{}), done: make(chan struct{}),
	}
	r.writersMu.Lock()
	r.writers[slot] = w
	r.writersMu.Unlock()
	go w.run()
	return w
}

func (w *writer) run() {
	defer close(w.done)
	defer w.cancel()
	interval := time.Duration(float64(time.Second) / w.r.rate)
	next := time.Now()
	var lastRenew time.Time
	for {
		if w.ctx.Err() != nil {
			return
		}
		if w.r.stopping.Load() {
			w.release()
			return
		}
		select {
		case reply := <-w.pause:
			had := w.hasPass.Load()
			info := passInfo{}
			if had {
				info = passInfo{w.token, w.head}
			}
			reply <- info
			select {
			case <-w.resume:
			case <-w.ctx.Done():
				return
			}
			if had {
				// Its pass went stale while it slept; the rig has
				// already tried it again. Start over with a new claim.
				w.hasPass.Store(false)
			}
			continue
		default:
		}
		if !w.hasPass.Load() {
			w.claim()
			continue
		}
		// Sleep in short steps so a pause or stop is seen quickly.
		if d := time.Until(next); d > 0 {
			if sleepCtx(w.ctx, min(d, 50*time.Millisecond)) != nil {
				return
			}
			continue
		}
		next = next.Add(interval)
		if now := time.Now(); next.Before(now) {
			next = now
		}
		if time.Since(lastRenew) > renewEvery {
			w.renew()
			lastRenew = time.Now()
			if !w.hasPass.Load() {
				continue
			}
		}
		w.appendOne()
		// Now and then give the pass up, so passes change hands.
		if w.hasPass.Load() && w.rnd.Float64() < 0.01 {
			w.release()
			_ = sleepCtx(w.ctx, time.Duration(w.rnd.IntN(500))*time.Millisecond)
		}
	}
}

func (w *writer) claim() {
	var out passResp
	code, err := w.r.cl.post(w.ctx, w.rnd.IntN(len(w.r.copies)), "/v1/claim",
		passReq{Log: w.ls.name, WriterID: w.id, TTLSeconds: passTTL}, &out)
	if err == nil && code == 200 && out.Result == "claimed" {
		w.ls.noteClaim(out.Token)
		maxAcked, _ := w.ls.snapshot()
		if out.Head < maxAcked {
			w.r.fail("log %s: claim by %s answered head %d, below %d already acknowledged", w.ls.name, w.id, out.Head, maxAcked)
			return
		}
		w.token, w.head = out.Token, out.Head
		w.hasPass.Store(true)
		return
	}
	if err == nil && code == 400 {
		w.r.fail("claim refused as a bad request: %s", out.Error)
		return
	}
	// writer_held or unknown: wait and try again. An unknown claim may have
	// taken the pass after all; its lease then runs out in passTTL.
	_ = sleepCtx(w.ctx, time.Duration(200+w.rnd.IntN(200))*time.Millisecond)
}

func (w *writer) renew() {
	var out passResp
	code, err := w.r.cl.post(w.ctx, w.rnd.IntN(len(w.r.copies)), "/v1/renew",
		passReq{Log: w.ls.name, Token: w.token}, &out)
	if err == nil && code == 409 && out.Result == "not_writer" {
		w.hasPass.Store(false)
	}
	// An unknown renew is let be: the next append says whether the pass holds.
}

func (w *writer) release() {
	if !w.hasPass.Load() {
		return
	}
	w.hasPass.Store(false)
	ctx, cancel := context.WithTimeout(context.WithoutCancel(w.ctx), 10*time.Second)
	defer cancel()
	_, _ = w.r.passDefinite(ctx, w.rnd, "/v1/release", passReq{Log: w.ls.name, Token: w.token})
}

// appendOne appends the next entry and follows the repeat rule to a definite
// answer. If the rig kills this writer during the append, the writer never
// learns the answer: its request id is recorded as unknown, and the final
// check accepts it either committed once at its own number or not at all.
func (w *writer) appendOne() {
	w.seq++
	id := fmt.Sprintf("%s-%d", w.id, w.seq)
	req := appendReq{
		Log: w.ls.name, ExpectHead: w.head, Token: w.token, RequestID: id,
		Tables: []string{"t_" + w.ls.name}, File: fileOf(w.ls.name, id), SHA256: shaOf(id),
	}
	w.ls.noteSent(id, w.head, w.token)
	if d := w.killAfter.Load(); d > 0 {
		time.AfterFunc(time.Duration(d), w.cancel)
	}
	res, retries, err := w.r.appendDefinite(w.ctx, w.rnd, req)
	if w.ctx.Err() != nil {
		w.ls.noteUnknown(id)
		if err != nil {
			w.r.stats.killedMidAppend.Add(1)
		} else {
			w.r.stats.killedAfterReply.Add(1)
		}
		return
	}
	if err != nil {
		w.r.fail("%v", err)
		return
	}
	if retries > 0 {
		w.r.stats.resolvedByRepeat.Add(1)
	}
	w.r.settle(w.ctx, w.rnd, w.ls, req, res, retries)
	switch res.Result {
	case "committed":
		w.head = res.Number
	case "not_writer":
		w.hasPass.Store(false)
	case "head_moved":
		w.r.fail("log %s: head moved under %s's own pass (expected %d, head %d)", w.ls.name, w.id, req.ExpectHead, res.Head)
	}
}

// settle records a definite append answer and checks it. After any repeat,
// a refusal is checked by reading the entry back: if it holds this request,
// the service refused a repeat of a committed request.
func (r *rig) settle(ctx context.Context, rnd *rand.Rand, ls *logState, req appendReq, res appendResp, retries int) {
	n := req.ExpectHead + 1
	switch res.Result {
	case "committed":
		if res.Number != n {
			r.fail("log %s: request %s for number %d was committed at %d", ls.name, req.RequestID, n, res.Number)
			return
		}
		if err := ls.noteAck(n, req.RequestID); err != nil {
			r.fail("%v", err)
		}
		r.stats.acked.Add(1)
	default:
		ls.noteRefused(req.RequestID)
		r.stats.refused.Add(1)
		if retries == 0 {
			return
		}
		e, err := r.readEntry(ctx, rnd, ls.name, n)
		if err != nil {
			if ctx.Err() == nil {
				r.fail("%v", err)
			}
			return
		}
		if e != nil && e.RequestID == req.RequestID {
			r.fail("log %s: the service answered %s to a repeat of %s, which is committed at %d", ls.name, res.Result, req.RequestID, n)
		}
	}
}
