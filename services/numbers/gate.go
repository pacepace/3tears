package numbers

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	pb "go.etcd.io/etcd/api/v3/etcdserverpb"
	clientv3 "go.etcd.io/etcd/client/v3"
	"go.etcd.io/etcd/server/v3/etcdserver"
	"go.etcd.io/etcd/server/v3/etcdserver/api/membership"
	"go.uber.org/zap"
)

// floorKey exists while a restored cluster waits for its floors; appends
// compare it in their own transaction. restoreKey records that a restore
// already locked the cluster, so a copy started late does not lock it again.
const floorKey = "/numbers/floor_needed"

func restoreKey(id string) string { return "/numbers/restores/" + id }

func (s *Service) setWhy(w string) { s.why.Store(&w) }

// blocked says why this copy refuses the log's calls, or "" when it serves.
// A CORRUPT alarm closes every copy: a damaged copy must not answer reads
// from its damaged data. Late, not wrong.
func (s *Service) blocked() string {
	for _, a := range s.etcd.Server.Alarms() {
		if a.Alarm == pb.AlarmType_CORRUPT {
			return "CORRUPT alarm: a copy's data differs from the others. Fix: scripts/numbers/replace-member.sh <copy>, then scripts/numbers/alarms.sh --clear"
		}
	}
	if s.open.Load() {
		return ""
	}
	return *s.why.Load()
}

// openWhenChecked keeps this copy's log calls closed until it has compared
// its data with at least one peer and found it equal. etcd's own initial
// check passes without comparing anything when no peer answers it, which is
// what happens when all three copies start at once; this closes that gap. A
// cluster of one copy has no peer to compare with and opens at once. A peer
// that differs raises etcd's CORRUPT alarm, as etcd's own periodic check
// would: every copy then refuses until the damaged one is replaced.
func (s *Service) openWhenChecked() {
	select {
	case <-s.etcd.Server.ReadyNotify():
	case <-s.etcd.Server.StopNotify():
		return
	}
	ctx, cancel := context.WithCancel(context.Background())
	go func() { <-s.etcd.Server.StopNotify(); cancel() }()
	alarmed := false
	for ctx.Err() == nil {
		if err := s.registerRestore(ctx); err != nil {
			s.setWhy("restored: cannot record the restore yet (" + err.Error() + ")")
		} else if clean, differ, err := s.comparePeers(ctx); len(differ) > 0 {
			names := []string{}
			for _, m := range differ {
				names = append(names, m.Name)
			}
			s.setWhy("this copy's data differs from " + strings.Join(names, ", ") + ". Fix: replace the damaged copy with scripts/numbers/replace-member.sh <copy>")
			s.log.Error("numbers: peer data comparison found a difference", zap.Strings("peers", names))
			alarmed = alarmed || s.raiseCorrupt(ctx, clean, differ)
		} else if clean > 0 || len(s.etcd.Server.Cluster().Members()) == 1 {
			s.log.Info("numbers: peer data comparison clean", zap.Int("peers", clean))
			s.open.Store(true)
			return
		} else {
			s.setWhy(fmt.Sprintf("waiting to compare this copy's data with a peer (%v)", err))
		}
		select {
		case <-ctx.Done():
		case <-time.After(time.Second):
		}
	}
}

// comparePeers compares this copy's store hash with each peer's at this
// copy's revision, the way etcd's initial check does: the same peer call
// (etcdserver.HashByRev on the peer port) and the same rule (hashes must be
// equal when the compaction revisions are). It returns how many peers were
// compared equal and the peers that differ.
func (s *Service) comparePeers(ctx context.Context) (int, []*membership.Member, error) {
	srv := s.etcd.Server
	h, _, err := srv.KV().HashStorage().HashByRev(0)
	if err != nil {
		return 0, nil, err
	}
	n, differ, last := 0, []*membership.Member(nil), error(nil)
	for _, m := range srv.Cluster().Members() {
		if m.ID == srv.MemberID() || len(m.PeerURLs) == 0 {
			continue
		}
		cctx, cancel := context.WithTimeout(ctx, 2*time.Second)
		r, err := etcdserver.HashByRev(cctx, srv.Cluster().ID(), s.peerHTTP, m.PeerURLs[0], h.Revision)
		cancel()
		switch {
		case err != nil:
			last = err
		case r.CompactRevision != h.CompactRevision:
			last = fmt.Errorf("peer %s is at another compaction; trying again", m.Name)
		case r.Hash != h.Hash:
			differ = append(differ, m)
		default:
			n++
		}
	}
	return n, differ, last
}

// raiseCorrupt raises the CORRUPT alarm, which stops every read and write on
// every copy: late, not wrong. Like etcd's own check it names the copy in
// the minority when that is clear, and no copy (0) when it is not.
func (s *Service) raiseCorrupt(ctx context.Context, clean int, differ []*membership.Member) bool {
	var id uint64
	if clean > 0 && len(differ) == 1 {
		id = uint64(differ[0].ID)
	} else if clean == 0 && len(differ) > 1 {
		id = uint64(s.etcd.Server.MemberID())
	}
	_, err := s.etcd.Server.Alarm(ctx, &pb.AlarmRequest{Action: pb.AlarmRequest_ACTIVATE, Alarm: pb.AlarmType_CORRUPT, MemberID: id})
	return err == nil
}

// registerRestore locks appends cluster-wide the first time a copy of a
// restore starts, and removes this copy's marker once that is recorded.
func (s *Service) registerRestore(ctx context.Context) error {
	marker := filepath.Join(s.cfg.DataDir, restoreMarker)
	b, err := os.ReadFile(marker)
	if os.IsNotExist(err) {
		return nil
	} else if err != nil {
		return err
	}
	id := strings.TrimSpace(string(b))
	ctx, cancel := context.WithTimeout(ctx, callTimeout)
	defer cancel()
	if _, err := s.cli.Txn(ctx).If(clientv3.Compare(clientv3.Version(restoreKey(id)), "=", 0)).Then(
		clientv3.OpPut(restoreKey(id), time.Now().UTC().Format(time.RFC3339)),
		clientv3.OpPut(floorKey, id),
	).Commit(); err != nil {
		return err
	}
	s.log.Warn("numbers: restored from a snapshot; appends stay refused until scripts/numbers/restore-floor.sh sets every log's floor", zap.String("restore", id))
	return os.Remove(marker)
}
