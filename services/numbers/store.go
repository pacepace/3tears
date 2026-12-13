package numbers

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"time"

	"go.etcd.io/etcd/api/v3/v3rpc/rpctypes"
	clientv3 "go.etcd.io/etcd/client/v3"
)

// Limits on what the service stores and returns.
const (
	maxEntryBytes = 4096 // an entry is a pointer to a file, never data
	maxReadLimit  = 1000
	maxReadWait   = 60 * time.Second
	minClaimTTL   = 2  // seconds; below this a renewal cannot keep up with a leader election
	maxClaimTTL   = 60 // seconds; above this a dead writer blocks its log too long
	// Every etcd call is bounded so a lost quorum answers "unknown" instead of
	// holding the request open forever.
	callTimeout = 5 * time.Second
)

var (
	logNameRe   = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]{0,63}$`)
	idRe        = regexp.MustCompile(`^[A-Za-z0-9_.:-]{1,128}$`)
	tableNameRe = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_.]{0,127}$`)
	sha256Re    = regexp.MustCompile(`^[0-9a-f]{64}$`)
	fileNameRe  = regexp.MustCompile(`^[A-Za-z0-9_./=:-]{1,512}$`)
)

// The only keys the service ever builds. Every one is under /n/<log>/, and
// <log> is checked against logNameRe before any key is made, so no request
// can name a key outside its own log.
func headKey(log string) string            { return "/n/" + log + "/head" }
func writerKey(log string) string          { return "/n/" + log + "/writer" }
func prunedKey(log string) string          { return "/n/" + log + "/pruned" }
func entryPrefix(log string) string        { return "/n/" + log + "/log/" }
func entryKey(log string, n uint64) string { return fmt.Sprintf("%s%020d", entryPrefix(log), n) }

// KeyRange summarises the keys a change touched in one table; the full keys
// stay in the file.
type KeyRange struct {
	Table string `json:"table"`
	First string `json:"first"`
	Last  string `json:"last"`
}

// Entry is one committed change. Number, Log, Token, RequestID and Time are
// set by the service, not taken from the caller.
type Entry struct {
	Number    uint64     `json:"number"`
	Log       string     `json:"log"`
	Tables    []string   `json:"tables"`
	File      string     `json:"file"`
	SHA256    string     `json:"sha256"`
	Ranges    []KeyRange `json:"ranges"`
	Token     int64      `json:"token"`
	RequestID string     `json:"request_id"`
	Time      time.Time  `json:"time"`
}

// AppendRequest asks to commit entry expect_head+1.
type AppendRequest struct {
	Log        string     `json:"log"`
	ExpectHead uint64     `json:"expect_head"`
	Token      int64      `json:"token"`
	RequestID  string     `json:"request_id"`
	Tables     []string   `json:"tables"`
	File       string     `json:"file"`
	SHA256     string     `json:"sha256"`
	Ranges     []KeyRange `json:"ranges"`
}

// AppendResult is committed, head_moved or not_writer.
type AppendResult struct {
	Result   string `json:"result"`
	Number   uint64 `json:"number,omitempty"`
	Revision int64  `json:"revision,omitempty"`
	Head     uint64 `json:"head"`
}

// Result values.
const (
	Committed = "committed"
	HeadMoved = "head_moved"
	NotWriter = "not_writer"
	Claimed   = "claimed"
	Held      = "writer_held"
	Renewed   = "renewed"
	Released  = "released"
	// FloorNotSet: the cluster was restored and its floors are not set yet.
	FloorNotSet = "floor_not_set"
)

// badRequest is a caller error: the request is refused and nothing is written.
type badRequest struct{ msg string }

func (e *badRequest) Error() string { return e.msg }

func bad(format string, args ...any) error { return &badRequest{fmt.Sprintf(format, args...)} }

func checkLog(log string) error {
	if !logNameRe.MatchString(log) {
		return bad("log name %q is not a plain identifier", log)
	}
	return nil
}

func (r *AppendRequest) entry(now time.Time) (Entry, []byte, error) {
	if err := checkLog(r.Log); err != nil {
		return Entry{}, nil, err
	}
	if r.Token <= 0 {
		return Entry{}, nil, bad("token is required")
	}
	if !idRe.MatchString(r.RequestID) {
		return Entry{}, nil, bad("request_id must be 1-128 of A-Z a-z 0-9 _ . : -")
	}
	if len(r.Tables) == 0 {
		return Entry{}, nil, bad("tables is required")
	}
	for _, t := range r.Tables {
		if !tableNameRe.MatchString(t) {
			return Entry{}, nil, bad("table name %q is not a plain identifier", t)
		}
	}
	if !fileNameRe.MatchString(r.File) {
		return Entry{}, nil, bad("file name is required and may hold only A-Z a-z 0-9 _ . / = : -")
	}
	if !sha256Re.MatchString(r.SHA256) {
		return Entry{}, nil, bad("sha256 must be 64 lowercase hex digits")
	}
	for _, kr := range r.Ranges {
		if !tableNameRe.MatchString(kr.Table) {
			return Entry{}, nil, bad("range table %q is not a plain identifier", kr.Table)
		}
	}
	e := Entry{
		Number: r.ExpectHead + 1, Log: r.Log, Tables: r.Tables, File: r.File, SHA256: r.SHA256,
		Ranges: r.Ranges, Token: r.Token, RequestID: r.RequestID, Time: now.UTC(),
	}
	b, err := json.Marshal(e)
	if err != nil {
		return Entry{}, nil, err
	}
	if len(b) > maxEntryBytes {
		return Entry{}, nil, &tooLarge{len(b)}
	}
	return e, b, nil
}

type tooLarge struct{ n int }

func (e *tooLarge) Error() string {
	return fmt.Sprintf("entry is %d bytes; the limit is %d. An entry points to a file; put data in the file", e.n, maxEntryBytes)
}

// headCompare holds when the number stored at key (a head or a pruned mark)
// is still n.
func headCompare(key string, n uint64) clientv3.Cmp {
	if n == 0 {
		// A log that has never committed has no head key.
		return clientv3.Compare(clientv3.Version(key), "=", 0)
	}
	return clientv3.Compare(clientv3.Value(key), "=", strconv.FormatUint(n, 10))
}

func headOf(r *clientv3.GetResponse) uint64 {
	if r == nil || len(r.Kvs) == 0 {
		return 0
	}
	n, _ := strconv.ParseUint(string(r.Kvs[0].Value), 10, 64)
	return n
}

// Append commits entry expect_head+1 in one etcd transaction: the head must
// still be expect_head and the writer key's create revision must still be the
// token. A repeat of a committed request (same request id at the same number)
// answers committed again, so a caller that timed out may simply send it again.
func (s *Service) Append(ctx context.Context, r AppendRequest) (AppendResult, error) {
	e, b, err := r.entry(time.Now())
	if err != nil {
		return AppendResult{}, err
	}
	ctx, cancel := context.WithTimeout(ctx, callTimeout)
	defer cancel()
	n := e.Number
	resp, err := s.cli.Txn(ctx).If(
		headCompare(headKey(r.Log), r.ExpectHead),
		clientv3.Compare(clientv3.CreateRevision(writerKey(r.Log)), "=", r.Token),
		clientv3.Compare(clientv3.Version(floorKey), "=", 0),
	).Then(
		clientv3.OpPut(headKey(r.Log), strconv.FormatUint(n, 10)),
		clientv3.OpPut(entryKey(r.Log, n), string(b)),
	).Else(
		clientv3.OpGet(headKey(r.Log)),
		clientv3.OpGet(writerKey(r.Log)),
		clientv3.OpGet(entryKey(r.Log, n)),
		clientv3.OpGet(floorKey),
	).Commit()
	if err != nil {
		return AppendResult{}, err
	}
	if resp.Succeeded {
		return AppendResult{Result: Committed, Number: n, Revision: resp.Header.Revision, Head: n}, nil
	}
	head := headOf((*clientv3.GetResponse)(resp.Responses[0].GetResponseRange()))
	if kvs := resp.Responses[2].GetResponseRange().Kvs; len(kvs) == 1 {
		var prior Entry
		if json.Unmarshal(kvs[0].Value, &prior) == nil && prior.RequestID == r.RequestID && prior.Token == r.Token {
			return AppendResult{Result: Committed, Number: n, Revision: kvs[0].ModRevision, Head: head}, nil
		}
	}
	if len(resp.Responses[3].GetResponseRange().Kvs) > 0 {
		return AppendResult{Result: FloorNotSet, Head: head}, nil
	}
	w := resp.Responses[1].GetResponseRange().Kvs
	if len(w) == 0 || w[0].CreateRevision != r.Token {
		return AppendResult{Result: NotWriter, Head: head}, nil
	}
	return AppendResult{Result: HeadMoved, Head: head}, nil
}

// ReadResult is the entries after a number, in order, and the head seen in
// the same snapshot. Pruned is the number at or below which entries were
// pruned: a caller behind it catches up from the files, not from here.
type ReadResult struct {
	Entries []json.RawMessage `json:"entries"`
	Head    uint64            `json:"head"`
	Pruned  uint64            `json:"pruned_through,omitempty"`
}

// Read returns up to limit entries after `after`, in order. With wait > 0 and
// nothing to return, it holds open until an entry is committed or wait ends.
func (s *Service) Read(ctx context.Context, log string, after uint64, limit int, wait time.Duration) (ReadResult, error) {
	if err := checkLog(log); err != nil {
		return ReadResult{}, err
	}
	if limit <= 0 || limit > maxReadLimit {
		limit = maxReadLimit
	}
	if wait > maxReadWait {
		wait = maxReadWait
	}
	deadline := time.Now().Add(wait)
	for {
		res, rev, err := s.readOnce(ctx, log, after, limit)
		if err != nil || len(res.Entries) > 0 || !time.Now().Before(deadline) {
			return res, err
		}
		if err := s.waitForEntry(ctx, log, rev, deadline); err != nil {
			return ReadResult{}, err
		}
	}
}

func (s *Service) readOnce(ctx context.Context, log string, after uint64, limit int) (ReadResult, int64, error) {
	ctx, cancel := context.WithTimeout(ctx, callTimeout)
	defer cancel()
	// One read-only transaction so the entries and the head come from the
	// same revision; etcd serves it linearizably from any copy. It reads the
	// first `limit` entries from after+1 on, so a gap left by a floor or a
	// prune is stepped over; each entry carries its own number.
	resp, err := s.cli.Txn(ctx).Then(
		clientv3.OpGet(entryKey(log, after+1), clientv3.WithRange(clientv3.GetPrefixRangeEnd(entryPrefix(log))), clientv3.WithLimit(int64(limit))),
		clientv3.OpGet(headKey(log)),
		clientv3.OpGet(prunedKey(log)),
	).Commit()
	if err != nil {
		return ReadResult{}, 0, err
	}
	kvs := resp.Responses[0].GetResponseRange().Kvs
	res := ReadResult{Entries: make([]json.RawMessage, 0, len(kvs))}
	for _, kv := range kvs {
		res.Entries = append(res.Entries, json.RawMessage(kv.Value))
	}
	res.Head = headOf((*clientv3.GetResponse)(resp.Responses[1].GetResponseRange()))
	res.Pruned = headOf((*clientv3.GetResponse)(resp.Responses[2].GetResponseRange()))
	s.m.head.WithLabelValues(log).Set(float64(res.Head))
	return res, resp.Header.Revision, nil
}

// waitForEntry returns when anything under the log's entry prefix changes
// after rev, or at the deadline. The caller re-reads by key either way, so a
// watch that ends early (compaction, leader change) costs one more read.
func (s *Service) waitForEntry(ctx context.Context, log string, rev int64, deadline time.Time) error {
	s.m.followers.Inc()
	defer s.m.followers.Dec()
	wctx, cancel := context.WithDeadline(clientv3.WithRequireLeader(ctx), deadline)
	defer cancel()
	wc := s.cli.Watch(wctx, entryPrefix(log), clientv3.WithPrefix(), clientv3.WithRev(rev+1))
	select {
	case <-wc:
	case <-wctx.Done():
	}
	return ctx.Err()
}

// Claim takes the writer's pass for a log if nobody holds it. The token is
// the writer key's create revision: a later claim always gets a larger one, so
// an old token never matches again, whatever the old writer believes about
// its own lease.
func (s *Service) Claim(ctx context.Context, log, writerID string, ttl int64) (token int64, head uint64, result string, err error) {
	if err := checkLog(log); err != nil {
		return 0, 0, "", err
	}
	if !idRe.MatchString(writerID) {
		return 0, 0, "", bad("writer_id must be 1-128 of A-Z a-z 0-9 _ . : -")
	}
	if ttl < minClaimTTL || ttl > maxClaimTTL {
		return 0, 0, "", bad("ttl must be %d to %d seconds", minClaimTTL, maxClaimTTL)
	}
	ctx, cancel := context.WithTimeout(ctx, callTimeout)
	defer cancel()
	lease, err := s.cli.Grant(ctx, ttl)
	if err != nil {
		return 0, 0, "", err
	}
	resp, err := s.cli.Txn(ctx).If(
		clientv3.Compare(clientv3.CreateRevision(writerKey(log)), "=", 0),
	).Then(
		clientv3.OpPut(writerKey(log), writerID, clientv3.WithLease(lease.ID)),
		clientv3.OpGet(headKey(log)),
	).Else(
		clientv3.OpGet(headKey(log)),
	).Commit()
	if err != nil || !resp.Succeeded {
		_, _ = s.cli.Revoke(context.WithoutCancel(ctx), lease.ID)
	}
	if err != nil {
		return 0, 0, "", err
	}
	if !resp.Succeeded {
		return 0, headOf((*clientv3.GetResponse)(resp.Responses[0].GetResponseRange())), Held, nil
	}
	s.m.writerChanges.WithLabelValues(log).Inc()
	return resp.Header.Revision, headOf((*clientv3.GetResponse)(resp.Responses[1].GetResponseRange())), Claimed, nil
}

// writerLease returns the lease behind the writer key if token still holds it.
func (s *Service) writerLease(ctx context.Context, log string, token int64) (clientv3.LeaseID, bool, error) {
	if err := checkLog(log); err != nil {
		return 0, false, err
	}
	resp, err := s.cli.Get(ctx, writerKey(log))
	if err != nil {
		return 0, false, err
	}
	if len(resp.Kvs) == 0 || resp.Kvs[0].CreateRevision != token {
		return 0, false, nil
	}
	return clientv3.LeaseID(resp.Kvs[0].Lease), true, nil
}

// Renew keeps the writer's pass alive. A token that no longer holds the pass
// gets not_writer.
func (s *Service) Renew(ctx context.Context, log string, token int64) (string, error) {
	ctx, cancel := context.WithTimeout(ctx, callTimeout)
	defer cancel()
	id, ok, err := s.writerLease(ctx, log, token)
	if err != nil || !ok {
		return NotWriter, err
	}
	// If the pass changed hands after the read above, this lease is already
	// gone and the keep-alive fails, so a stale writer is never renewed.
	if _, err := s.cli.KeepAliveOnce(ctx, id); err != nil {
		if errors.Is(err, rpctypes.ErrLeaseNotFound) {
			return NotWriter, nil
		}
		return "", err
	}
	return Renewed, nil
}

// Release gives the writer's pass up so the next writer need not wait out
// the TTL.
func (s *Service) Release(ctx context.Context, log string, token int64) (string, error) {
	ctx, cancel := context.WithTimeout(ctx, callTimeout)
	defer cancel()
	id, ok, err := s.writerLease(ctx, log, token)
	if err != nil || !ok {
		return NotWriter, err
	}
	// Revoking the lease deletes the writer key bound to it.
	if _, err := s.cli.Revoke(ctx, id); err != nil {
		if errors.Is(err, rpctypes.ErrLeaseNotFound) {
			return NotWriter, nil
		}
		return "", err
	}
	return Released, nil
}
