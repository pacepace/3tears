package numbers

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strconv"
	"time"

	clientv3 "go.etcd.io/etcd/client/v3"
)

// The operator doors. Each is reached only with the operator token, and each
// has a script under scripts/numbers/ that runs it dry first.

type adminRequest struct {
	Log     string `json:"log"`
	Through uint64 `json:"through"`
	AtLeast uint64 `json:"at_least"`
	Name    string `json:"name"`
	PeerURL string `json:"peer_url"`
}

// refused is an operator door saying no; nothing was changed. 409.
type refused struct{ msg string }

func (e *refused) Error() string { return e.msg }

func (s *Service) admin(do func(context.Context, adminRequest) (any, error)) http.HandlerFunc {
	return s.operator(func(w http.ResponseWriter, r *http.Request) {
		var req adminRequest
		if r.Method == http.MethodPost {
			if err := decode(w, r, &req); err != nil {
				s.fail(w, err)
				return
			}
		}
		ctx, cancel := context.WithTimeout(r.Context(), callTimeout)
		defer cancel()
		out, err := do(ctx, req)
		if err != nil {
			s.fail(w, err)
			return
		}
		reply(w, http.StatusOK, out)
	})
}

func (s *Service) heads(ctx context.Context, log string) (head, pruned uint64, err error) {
	if err := checkLog(log); err != nil {
		return 0, 0, err
	}
	r, err := s.cli.Txn(ctx).Then(clientv3.OpGet(headKey(log)), clientv3.OpGet(prunedKey(log))).Commit()
	if err != nil {
		return 0, 0, err
	}
	return headOf((*clientv3.GetResponse)(r.Responses[0].GetResponseRange())),
		headOf((*clientv3.GetResponse)(r.Responses[1].GetResponseRange())), nil
}

// Prune drops a log's entries at or below `through`, which the operator
// states every reader has applied. Through 0 changes nothing and reports.
func (s *Service) Prune(ctx context.Context, req adminRequest) (any, error) {
	head, pruned, err := s.heads(ctx, req.Log)
	if err != nil {
		return nil, err
	}
	if req.Through > head {
		return nil, &refused{fmt.Sprintf("through %d is above the head %d; only entries already applied can be pruned", req.Through, head)}
	}
	if req.Through > pruned {
		r, err := s.cli.Txn(ctx).If(headCompare(prunedKey(req.Log), pruned)).Then(
			clientv3.OpDelete(entryKey(req.Log, pruned+1), clientv3.WithRange(entryKey(req.Log, req.Through+1))),
			clientv3.OpPut(prunedKey(req.Log), strconv.FormatUint(req.Through, 10)),
		).Commit()
		if err != nil {
			return nil, err
		}
		if !r.Succeeded {
			return nil, &refused{"another prune of this log ran at the same time; run it again"}
		}
		pruned = req.Through
	}
	return map[string]any{"log": req.Log, "head": head, "pruned_through": pruned}, nil
}

// SetFloor raises a log's head to at least `at_least`, so the next append
// gets a number above anything handed out before a restore. It never lowers
// a head. At least 0 changes nothing and reports.
func (s *Service) SetFloor(ctx context.Context, req adminRequest) (any, error) {
	head, _, err := s.heads(ctx, req.Log)
	if err != nil {
		return nil, err
	}
	out := map[string]any{"log": req.Log, "head_before": head, "head": max(head, req.AtLeast)}
	if req.AtLeast <= head {
		return out, nil
	}
	r, err := s.cli.Txn(ctx).If(headCompare(headKey(req.Log), head)).
		Then(clientv3.OpPut(headKey(req.Log), strconv.FormatUint(req.AtLeast, 10))).Commit()
	if err != nil {
		return nil, err
	}
	if !r.Succeeded {
		return nil, &refused{"the head moved while the floor was being set; run it again"}
	}
	return out, nil
}

// FloorDone opens appends after a restore, once every log's floor is set.
func (s *Service) FloorDone(ctx context.Context, _ adminRequest) (any, error) {
	if _, err := s.cli.Delete(ctx, floorKey); err != nil {
		return nil, err
	}
	return map[string]any{"result": "appends open"}, nil
}

// Status lists the members, the leader, the alarms and whether this copy
// serves; the scripts read it for their dry runs and their checks.
func (s *Service) Status(ctx context.Context, _ adminRequest) (any, error) {
	ml, err := s.cli.MemberList(ctx)
	if err != nil {
		return nil, err
	}
	fl, err := s.cli.Get(ctx, floorKey)
	if err != nil {
		return nil, err
	}
	alarms := []map[string]string{}
	for _, a := range s.etcd.Server.Alarms() {
		alarms = append(alarms, map[string]string{"member": fmt.Sprintf("%x", a.MemberID), "type": a.Alarm.String()})
	}
	return map[string]any{
		"copy": s.cfg.Name, "leader": fmt.Sprintf("%x", uint64(s.etcd.Server.Leader())), "members": ml.Members, "alarms": alarms,
		"floor_needed": len(fl.Kvs) > 0, "serving": s.blocked() == "", "why_not": s.blocked(),
	}, nil
}

// ClearAlarms disarms every alarm, but only after this copy has compared its
// data with every peer and found them all equal: clearing CORRUPT while a
// damaged copy is still a member would let it serve damaged data.
func (s *Service) ClearAlarms(ctx context.Context, _ adminRequest) (any, error) {
	n, differ, err := s.comparePeers(ctx)
	if want := len(s.etcd.Server.Cluster().Members()) - 1; err != nil || n != want || len(differ) > 0 {
		return nil, &refused{fmt.Sprintf("%d of %d peers compared equal, %d differ (%v). Fix: replace the damaged copy with scripts/numbers/replace-member.sh and wait until it is up", n, want, len(differ), err)}
	}
	cleared := []string{}
	for _, a := range s.etcd.Server.Alarms() {
		if _, err := s.cli.AlarmDisarm(ctx, &clientv3.AlarmMember{MemberID: a.MemberID, Alarm: a.Alarm}); err != nil {
			return nil, err
		}
		cleared = append(cleared, a.Alarm.String())
	}
	return map[string]any{"cleared": cleared}, nil
}

// ReplaceMember removes the named copy from the cluster and adds it back at
// the same peer address under a new identity, so it can join again with an
// empty data directory. Safe to repeat: a copy already removed is not
// removed again, and an address already added is not added twice.
func (s *Service) ReplaceMember(ctx context.Context, req adminRequest) (any, error) {
	if req.Name == "" || req.PeerURL == "" || req.Name == s.cfg.Name {
		return nil, &refused{"give the damaged copy's name and peer_url, and send this to a healthy copy, not the one being replaced"}
	}
	ml, err := s.cli.MemberList(ctx)
	if err != nil {
		return nil, err
	}
	present := false
	for _, m := range ml.Members {
		if m.Name == req.Name {
			if _, err := s.cli.MemberRemove(ctx, m.ID); err != nil {
				return nil, err
			}
		} else if slices.Contains(m.PeerURLs, req.PeerURL) {
			present = true
		}
	}
	if !present {
		if _, err := s.cli.MemberAdd(ctx, []string{req.PeerURL}); err != nil {
			return nil, err
		}
	}
	return s.Status(ctx, req)
}

// handleSnapshot streams a snapshot of the whole store, as etcd's own
// snapshot save writes it; scripts/numbers/snapshot.sh saves and checks it.
func (s *Service) handleSnapshot(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 10*time.Minute)
	defer cancel()
	rc, err := s.cli.Snapshot(ctx)
	if err != nil {
		s.fail(w, err)
		return
	}
	defer rc.Close()
	w.Header().Set("Content-Type", "application/octet-stream")
	_, _ = io.Copy(w, rc)
}
