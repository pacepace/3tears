package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math/rand/v2"
	"sync"
	"time"
)

// sent is what the rig asked for in one append.
type sent struct {
	expect uint64
	token  int64
}

// logState is the rig's own record of one log: every request it ever sent,
// what the service answered, and what the checker has read back so far.
type logState struct {
	name string

	mu        sync.Mutex
	sent      map[string]sent   // request id -> the append as sent; recorded before sending
	acked     map[uint64]string // number -> request id, for every "committed" answer
	ackQueue  []uint64          // acked numbers the checker has not yet matched to the log
	refused   map[string]bool   // request ids the service definitely refused
	unknown   map[string]bool   // request ids whose caller was killed before it learned the answer
	maxAcked  uint64
	lastClaim int64 // largest token any claim by the rig has received
	view      logView
}

// logView is the log as read back: entries in order, with what the checks
// need to see each new entry against the ones before it.
type logView struct {
	entries   []json.RawMessage
	reqAt     map[string]uint64
	lastToken int64
	maxHead   uint64
}

func newLogState(name string) *logState {
	return &logState{
		name: name, sent: map[string]sent{}, acked: map[uint64]string{},
		refused: map[string]bool{}, unknown: map[string]bool{},
		view: logView{reqAt: map[string]uint64{}},
	}
}

func shaOf(reqID string) string {
	h := sha256.Sum256([]byte(reqID))
	return hex.EncodeToString(h[:])
}

func fileOf(log, reqID string) string { return "rig/" + log + "/" + reqID + ".parquet" }

func (ls *logState) noteSent(reqID string, expect uint64, token int64) {
	ls.mu.Lock()
	defer ls.mu.Unlock()
	ls.sent[reqID] = sent{expect, token}
}

// noteAck records a "committed" answer. Two different requests acknowledged
// at one number is a doubled number.
func (ls *logState) noteAck(n uint64, reqID string) error {
	ls.mu.Lock()
	defer ls.mu.Unlock()
	if prev, ok := ls.acked[n]; ok && prev != reqID {
		return fmt.Errorf("log %s number %d acknowledged twice: to %s and to %s", ls.name, n, prev, reqID)
	}
	if ls.refused[reqID] {
		return fmt.Errorf("log %s request %s acknowledged after it was refused", ls.name, reqID)
	}
	ls.acked[n] = reqID
	ls.ackQueue = append(ls.ackQueue, n)
	ls.maxAcked = max(ls.maxAcked, n)
	return nil
}

func (ls *logState) noteRefused(reqID string) {
	ls.mu.Lock()
	defer ls.mu.Unlock()
	ls.refused[reqID] = true
}

func (ls *logState) noteUnknown(reqID string) {
	ls.mu.Lock()
	defer ls.mu.Unlock()
	ls.unknown[reqID] = true
}

func (ls *logState) noteClaim(token int64) {
	ls.mu.Lock()
	defer ls.mu.Unlock()
	ls.lastClaim = max(ls.lastClaim, token)
}

func (ls *logState) snapshot() (maxAcked uint64, lastClaim int64) {
	ls.mu.Lock()
	defer ls.mu.Unlock()
	return ls.maxAcked, ls.lastClaim
}

// extend checks entries read after len(v.entries) and adds them to v. The
// caller holds ls.mu. These are the per-entry checks:
//   - in order: entry k of the log has number k;
//   - it is ours: the request id was sent by the rig, for exactly this
//     number, with the token it carries, and the file and sha256 match it;
//   - not doubled: no request id appears at two numbers;
//   - never after a refusal: a request the service refused is never in the log;
//   - stale passes fenced: tokens never go down along the log.
func (ls *logState) extend(v *logView, raw []json.RawMessage) error {
	for _, b := range raw {
		n := uint64(len(v.entries)) + 1
		var e entryView
		if err := json.Unmarshal(b, &e); err != nil {
			return fmt.Errorf("log %s entry %d is not JSON: %v", ls.name, n, err)
		}
		if e.Number != n || e.Log != ls.name {
			return fmt.Errorf("log %s: entry in place %d says number %d of log %q (out of order or lost)", ls.name, n, e.Number, e.Log)
		}
		s, ok := ls.sent[e.RequestID]
		if !ok {
			return fmt.Errorf("log %s entry %d holds request %q that the rig never sent", ls.name, n, e.RequestID)
		}
		if s.expect+1 != n || s.token != e.Token {
			return fmt.Errorf("log %s entry %d holds request %s sent for number %d with token %d, but it sits at %d with token %d",
				ls.name, n, e.RequestID, s.expect+1, s.token, n, e.Token)
		}
		if e.File != fileOf(ls.name, e.RequestID) || e.SHA256 != shaOf(e.RequestID) {
			return fmt.Errorf("log %s entry %d: file or sha256 does not match request %s", ls.name, n, e.RequestID)
		}
		if at, dup := v.reqAt[e.RequestID]; dup {
			return fmt.Errorf("log %s request %s is doubled: at %d and %d", ls.name, e.RequestID, at, n)
		}
		if ls.refused[e.RequestID] {
			return fmt.Errorf("log %s entry %d holds request %s, which the service refused", ls.name, n, e.RequestID)
		}
		if e.Token < v.lastToken {
			return fmt.Errorf("log %s entry %d has token %d after an entry with token %d: a stale pass committed", ls.name, n, e.Token, v.lastToken)
		}
		v.reqAt[e.RequestID] = n
		v.lastToken = e.Token
		v.entries = append(v.entries, b)
	}
	return nil
}

// matchAcks checks every acknowledged number the view now covers: the entry
// there must be the acknowledged request. A miss is a lost commit.
func (ls *logState) matchAcks(v *logView) error {
	keep := ls.ackQueue[:0]
	for _, n := range ls.ackQueue {
		if n > uint64(len(v.entries)) {
			keep = append(keep, n)
			continue
		}
		var e entryView
		_ = json.Unmarshal(v.entries[n-1], &e)
		if e.RequestID != ls.acked[n] {
			return fmt.Errorf("log %s number %d was acknowledged to %s but holds %s: an acknowledged commit is lost", ls.name, n, ls.acked[n], e.RequestID)
		}
	}
	ls.ackQueue = keep
	return nil
}

// checker reads every log from a random running copy a few times a second
// and runs the checks on what is new. A copy that is down is skipped.
func (r *rig) checker(ctx context.Context, rnd *rand.Rand) {
	defer close(r.checkerDone)
	for {
		if err := sleepCtx(ctx, 250*time.Millisecond); err != nil {
			return
		}
		for _, ls := range r.logs {
			if err := r.checkOnce(ctx, rnd.IntN(len(r.copies)), ls); err != nil {
				r.fail("%v", err)
				return
			}
		}
		if r.checkerStop.Load() {
			return
		}
	}
}

// checkOnce reads what is new in one log from copy i. Besides the per-entry
// checks it checks the head: it never goes back, it is at least every number
// acknowledged before the read began (a linearizable read must see them),
// and every number up to it has an entry (no hole).
func (r *rig) checkOnce(ctx context.Context, i int, ls *logState) error {
	if !r.copies[i].running() {
		return nil
	}
	for {
		ls.mu.Lock()
		after := uint64(len(ls.view.entries))
		ackedBefore := ls.maxAcked
		ls.mu.Unlock()
		page, err := r.readFrom(ctx, i, ls.name, after)
		if err != nil {
			r.stats.checkerSkips.Add(1)
			return nil
		}
		ls.mu.Lock()
		err = func() error {
			if uint64(len(ls.view.entries)) != after {
				return nil // only the checker extends the view; kept as a guard
			}
			if page.Head < ls.view.maxHead {
				return fmt.Errorf("log %s head went back from %d to %d on copy c%d", ls.name, ls.view.maxHead, page.Head, i)
			}
			if page.Head < ackedBefore {
				return fmt.Errorf("log %s copy c%d answered head %d, below %d already acknowledged: an acknowledged commit is lost", ls.name, i, page.Head, ackedBefore)
			}
			ls.view.maxHead = page.Head
			if err := ls.extend(&ls.view, page.Entries); err != nil {
				return err
			}
			if len(page.Entries) < readPage && uint64(len(ls.view.entries)) != page.Head {
				return fmt.Errorf("log %s copy c%d: head is %d but entries stop at %d (a hole)", ls.name, i, page.Head, len(ls.view.entries))
			}
			return ls.matchAcks(&ls.view)
		}()
		more := len(page.Entries) == readPage
		ls.mu.Unlock()
		if err != nil || !more {
			return err
		}
	}
}

// finalCheck runs after the last full restart. It reads every log whole from
// each copy and checks: all three copies answer the same bytes; the whole log
// passes the per-entry checks from the start; what the checker read during
// the run is an unchanged prefix of it; and every acknowledged commit is in
// it. It reports how the unknown appends of killed writers ended.
func (r *rig) finalCheck(ctx context.Context) error {
	for _, ls := range r.logs {
		var first []json.RawMessage
		for i := range r.copies {
			all, head, err := r.readAll(ctx, i, ls.name)
			if err != nil {
				return fmt.Errorf("final read of log %s from c%d: %v", ls.name, i, err)
			}
			if head != uint64(len(all)) {
				return fmt.Errorf("log %s on c%d: head %d but %d entries", ls.name, i, head, len(all))
			}
			if i == 0 {
				first = all
				continue
			}
			if len(all) != len(first) {
				return fmt.Errorf("log %s: c0 holds %d entries, c%d holds %d", ls.name, len(first), i, len(all))
			}
			for k := range all {
				if !bytes.Equal(all[k], first[k]) {
					return fmt.Errorf("log %s entry %d differs between c0 and c%d", ls.name, k+1, i)
				}
			}
		}
		ls.mu.Lock()
		err := func() error {
			fresh := logView{reqAt: map[string]uint64{}}
			if err := ls.extend(&fresh, first); err != nil {
				return fmt.Errorf("after the full restart: %v", err)
			}
			if len(ls.view.entries) > len(first) {
				return fmt.Errorf("log %s: the checker read %d entries during the run, only %d after the full restart", ls.name, len(ls.view.entries), len(first))
			}
			for k, b := range ls.view.entries {
				if !bytes.Equal(b, first[k]) {
					return fmt.Errorf("log %s entry %d changed between the run and the full restart", ls.name, k+1)
				}
			}
			for n, id := range ls.acked {
				if n > uint64(len(first)) || fresh.reqAt[id] != n {
					return fmt.Errorf("log %s: acknowledged commit %d (%s) is missing after the full restart", ls.name, n, id)
				}
			}
			for id := range ls.unknown {
				if _, in := fresh.reqAt[id]; in {
					r.stats.unknownCommitted.Add(1)
				} else {
					r.stats.unknownNotCommitted.Add(1)
				}
			}
			r.stats.finalEntries.Add(int64(len(first)))
			return nil
		}()
		ls.mu.Unlock()
		if err != nil {
			return err
		}
	}
	return nil
}
