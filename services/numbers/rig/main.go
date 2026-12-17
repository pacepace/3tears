// Command rig is the kill-everything rig for the number service. It builds
// the real binary, runs three copies as separate processes with their own
// data directories and peer TLS, appends from several writers at a steady
// rate, and at random kills copies and writers, lets a writer's pass go stale
// and restarts everything. It checks all the while, and once more after a
// last full restart, that no number is lost, doubled or out of order and that
// a stale pass is always refused. See the README for how to run it.
package main

import (
	"context"
	"flag"
	"fmt"
	"math/rand/v2"
	"os"
	"os/signal"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

type stats struct {
	acked, refused, unknownAnswers, resolvedByRepeat atomic.Int64
	killedMidAppend, killedAfterReply, staleRefused  atomic.Int64
	unknownCommitted, unknownNotCommitted            atomic.Int64
	checkerSkips, finalEntries                       atomic.Int64
	probesChecked, probeRefusals                     atomic.Int64
}

type rig struct {
	seed   int64
	rnd    *rand.Rand // the event schedule; used by the main goroutine only
	route  *rand.Rand // which copy the main goroutine calls; kept apart so timing never shifts the schedule
	rate   float64
	dir    string
	bin    string
	copies []*copyProc
	cl     *client
	logs   []*logState

	writersMu   sync.Mutex
	writers     []*writer
	writerCount atomic.Int64

	ctx    context.Context
	cancel context.CancelFunc

	failMu   sync.Mutex
	failures []string

	stopping    atomic.Bool
	checkerStop atomic.Bool
	checkerDone chan struct{}
	stats       stats
	probeRound  int
	start       time.Time
	events      map[string]int
}

func (r *rig) logf(format string, args ...any) {
	fmt.Printf("%7.1fs  %s\n", time.Since(r.start).Seconds(), fmt.Sprintf(format, args...))
}

// fail records a failed check and stops the run.
func (r *rig) fail(format string, args ...any) {
	msg := fmt.Sprintf(format, args...)
	r.failMu.Lock()
	r.failures = append(r.failures, msg)
	count := len(r.failures)
	r.failMu.Unlock()
	if count <= 10 {
		r.logf("FAIL: %s", msg)
	}
	r.cancel()
}

func (r *rig) failed() bool {
	r.failMu.Lock()
	defer r.failMu.Unlock()
	return len(r.failures) > 0
}

func main() {
	rounds := flag.Int("rounds", 20, "fault rounds to run (the default finishes in a few minutes; a soak is e.g. -rounds 300)")
	seed := flag.Int64("seed", 0, "seed for the fault schedule; 0 picks one from the clock. The seed is printed so a run can be replayed")
	rate := flag.Float64("rate", 20, "appends per second on each log")
	writers := flag.Int("writers", 4, "writers; writer k appends to log k mod -logs, so writers above -logs wait to take a pass over")
	logs := flag.Int("logs", 2, "logs to append to")
	dir := flag.String("dir", "", "directory for the binary, certificates, data and copy logs (default a new temporary directory)")
	keep := flag.Bool("keep", false, "keep the directory after a clean run (it is always kept after a failure)")
	src := flag.String("src", ".", "the services/numbers directory to build the binary from")
	flag.Parse()
	if *writers < *logs || *logs < 1 || *rate <= 0 || *rounds < 0 {
		fmt.Fprintln(os.Stderr, "rig: need -logs >= 1, -writers >= -logs, -rate > 0 and -rounds >= 0")
		os.Exit(2)
	}
	if *seed == 0 {
		*seed = time.Now().UnixNano() & (1<<62 - 1)
	}
	os.Exit(run(*rounds, *seed, *rate, *writers, *logs, *dir, *keep, *src))
}

func run(rounds int, seed int64, rate float64, nWriters, nLogs int, dir string, keep bool, src string) int {
	replay := fmt.Sprintf("go run ./rig -seed %d -rounds %d -rate %g -writers %d -logs %d", seed, rounds, rate, nWriters, nLogs)
	fmt.Printf("rig: seed=%d rounds=%d rate=%g/s per log writers=%d logs=%d\nrig: replay with: %s\n", seed, rounds, rate, nWriters, nLogs, replay)
	if dir == "" {
		d, err := os.MkdirTemp("", "numbers-rig-")
		if err != nil {
			fmt.Fprintln(os.Stderr, "rig:", err)
			return 2
		}
		dir = d
	} else if err := os.MkdirAll(dir, 0o755); err != nil {
		fmt.Fprintln(os.Stderr, "rig:", err)
		return 2
	}
	r := &rig{
		seed: seed, rnd: rand.New(rand.NewPCG(uint64(seed), 0)), route: rand.New(rand.NewPCG(uint64(seed), 1<<41)), rate: rate, dir: dir,
		checkerDone: make(chan struct{}), start: time.Now(), events: map[string]int{},
	}
	r.ctx, r.cancel = context.WithCancel(context.Background())
	defer r.cancel()

	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGINT, syscall.SIGTERM)
	go func() {
		if _, ok := <-sig; ok {
			r.fail("interrupted")
		}
	}()
	defer signal.Stop(sig)

	ok := r.runAll(rounds, nWriters, nLogs, src)
	r.killAll()
	r.report(rounds)
	if !ok || r.failed() {
		fmt.Printf("rig: FAIL seed=%d. Data and copy logs kept in %s\nrig: replay with: %s\n", seed, dir, replay)
		return 1
	}
	fmt.Printf("rig: PASS seed=%d rounds=%d\n", seed, rounds)
	if keep {
		fmt.Printf("rig: kept %s\n", dir)
	} else {
		_ = os.RemoveAll(dir)
	}
	return 0
}

func (r *rig) runAll(rounds, nWriters, nLogs int, src string) bool {
	var err error
	r.logf("building the service binary from %s", src)
	if r.bin, err = buildBinary(src, r.dir); err != nil {
		r.fail("%v", err)
		return false
	}
	var token string
	if r.copies, token, err = newCopies(r.dir, 3); err != nil {
		r.fail("%v", err)
		return false
	}
	urls := make([]string, len(r.copies))
	for i, c := range r.copies {
		urls[i] = c.httpURL
	}
	r.cl = newClient(urls, token)
	for k := range nLogs {
		r.logs = append(r.logs, newLogState(fmt.Sprintf("rig_log_%d", k)))
	}
	if !r.startAllCopies() {
		return false
	}
	r.logf("three copies ready in %s", r.dir)

	go r.checker(r.ctx, rand.New(rand.NewPCG(uint64(r.seed), 1<<40)))
	r.writers = make([]*writer, nWriters)
	for slot := range nWriters {
		r.startWriter(slot)
	}

	type event struct {
		name string
		run  func(round int) string
	}
	events := []event{
		{"kill-9-copy", r.evKillCopy},
		{"kill-writer", r.evKillWriter},
		{"stale-writer", r.evStaleWriter},
		{"restart-all", r.evRestartAll},
		{"restart-one-by-one", r.evRolling},
	}
	for round := 1; round <= rounds && !r.failed(); round++ {
		t0 := time.Now()
		before := make([]uint64, len(r.logs))
		for k, ls := range r.logs {
			before[k], _ = ls.snapshot()
		}
		ev := events[r.rnd.IntN(len(events))]
		r.events[ev.name]++
		what := ev.run(round)
		if r.failed() {
			break
		}
		// Steady load between faults.
		if sleepCtx(r.ctx, time.Duration(1000+r.rnd.IntN(2000))*time.Millisecond) != nil {
			break
		}
		if !r.waitProgress(before) {
			break
		}
		heads := make([]string, len(r.logs))
		for k, ls := range r.logs {
			h, _ := ls.snapshot()
			heads[k] = fmt.Sprint(h)
		}
		r.logf("round %d/%d %-19s %s | heads [%s] acked %d unknown-answers %d (%.1fs)",
			round, rounds, ev.name, what, strings.Join(heads, " "),
			r.stats.acked.Load(), r.stats.unknownAnswers.Load(), time.Since(t0).Seconds())
	}
	if r.failed() {
		return false
	}
	// Once per run, outside the seeded schedule so a seed still replays the
	// same rounds: a damaged copy that etcd's own start check lets in.
	before := make([]uint64, len(r.logs))
	for k, ls := range r.logs {
		before[k], _ = ls.snapshot()
	}
	what := r.damagedRestart(src)
	if r.failed() || !r.waitProgress(before) {
		return false
	}
	r.logf("damaged restart: %s", what)
	return r.finish()
}

func (r *rig) startAllCopies() bool {
	for _, c := range r.copies {
		if err := r.startCopy(c); err != nil {
			r.fail("start %s: %v", c.name, err)
			return false
		}
	}
	for _, c := range r.copies {
		if err := r.waitReady(r.ctx, c); err != nil {
			r.fail("%v", err)
			return false
		}
	}
	return true
}

// waitProgress checks that every log moved past where it stood at the start
// of the round. Late is allowed for a while; a log stuck for 60 s fails.
func (r *rig) waitProgress(before []uint64) bool {
	deadline := time.Now().Add(60 * time.Second)
	for {
		stuck := -1
		for k, ls := range r.logs {
			if h, _ := ls.snapshot(); h <= before[k] {
				stuck = k
				break
			}
		}
		if stuck < 0 {
			return true
		}
		if time.Now().After(deadline) {
			r.fail("log %s made no progress in 60 s after the fault", r.logs[stuck].name)
			return false
		}
		if sleepCtx(r.ctx, 100*time.Millisecond) != nil {
			return false
		}
	}
}

// finish stops the writers (each settles its last append and gives its pass
// up), restarts all three copies at once with kill -9, and runs the final
// check against what every copy answers.
func (r *rig) finish() bool {
	r.logf("stopping writers")
	r.stopping.Store(true)
	for _, w := range r.writers {
		select {
		case <-w.done:
		case <-time.After(answerWithin + 10*time.Second):
			r.fail("writer %s did not stop", w.id)
			return false
		}
	}
	// Let the checker catch up on the last entries, then stop it.
	_ = sleepCtx(r.ctx, 500*time.Millisecond)
	r.checkerStop.Store(true)
	<-r.checkerDone
	if r.failed() {
		return false
	}
	r.logf("full restart: kill -9 all three, start all three")
	if what := r.probedRestart(0); r.failed() {
		return false
	} else {
		r.logf("full restart: %s", what)
	}
	r.logf("final check: every log read whole from each copy")
	if err := r.finalCheck(r.ctx); err != nil {
		r.fail("%v", err)
		return false
	}
	return true
}

func (r *rig) report(rounds int) {
	s := &r.stats
	var ev []string
	for _, name := range []string{"kill-9-copy", "kill-writer", "stale-writer", "restart-all", "restart-one-by-one"} {
		ev = append(ev, fmt.Sprintf("%s=%d", name, r.events[name]))
	}
	fmt.Printf("rig: %d rounds in %.0fs; events %s\n", rounds, time.Since(r.start).Seconds(), strings.Join(ev, " "))
	fmt.Printf("rig: appends acknowledged %d, refused %d, unknown answers %d, settled by repeating %d\n",
		s.acked.Load(), s.refused.Load(), s.unknownAnswers.Load(), s.resolvedByRepeat.Load())
	fmt.Printf("rig: writers killed mid-append %d (just after the reply %d): committed %d, not committed %d\n",
		s.killedMidAppend.Load()+s.killedAfterReply.Load(), s.killedAfterReply.Load(),
		s.unknownCommitted.Load(), s.unknownNotCommitted.Load())
	fmt.Printf("rig: stale passes refused %d; entries checked after the full restart %d (x3 copies); checker reads skipped on a down copy %d\n",
		s.staleRefused.Load(), s.finalEntries.Load(), s.checkerSkips.Load())
	fmt.Printf("rig: full restarts probed %d copies: no append accepted before a copy's peer comparison (%d refused while it waited)\n",
		s.probesChecked.Load(), s.probeRefusals.Load())
	r.failMu.Lock()
	defer r.failMu.Unlock()
	for _, f := range r.failures {
		fmt.Printf("rig: failure: %s\n", f)
	}
}
