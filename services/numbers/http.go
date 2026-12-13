package numbers

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"go.uber.org/zap"
)

// maxBodyBytes bounds a request body. An entry is at most 4 KiB once stored;
// twice that leaves room for the request's own fields.
const maxBodyBytes = 2 * maxEntryBytes

// Handler is the service's whole HTTP surface. There is no route that takes a
// key, a prefix or a raw etcd operation. /v1 takes the caller token, /admin
// the operator token; health, readiness and metrics are open.
func (s *Service) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/append", s.caller(s.handleAppend))
	mux.HandleFunc("POST /v1/read", s.caller(s.handleRead))
	mux.HandleFunc("POST /v1/claim", s.caller(s.handleClaim))
	mux.HandleFunc("POST /v1/renew", s.caller(s.handleRenew))
	mux.HandleFunc("POST /v1/release", s.caller(s.handleRelease))
	mux.HandleFunc("POST /admin/prune", s.admin(s.Prune))
	mux.HandleFunc("POST /admin/set_floor", s.admin(s.SetFloor))
	mux.HandleFunc("POST /admin/floor_done", s.admin(s.FloorDone))
	mux.HandleFunc("POST /admin/clear_alarms", s.admin(s.ClearAlarms))
	mux.HandleFunc("POST /admin/replace_member", s.admin(s.ReplaceMember))
	mux.HandleFunc("GET /admin/status", s.admin(s.Status))
	mux.HandleFunc("GET /admin/snapshot", s.operator(s.handleSnapshot))
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
	mux.HandleFunc("GET /readyz", s.handleReady)
	mux.Handle("GET /metrics", promhttp.HandlerFor(
		prometheus.Gatherers{s.m.reg, prometheus.DefaultGatherer}, promhttp.HandlerOpts{}))
	return s.recoverFatal(mux)
}

// recoverFatal stops the process on a handler panic. net/http would otherwise
// recover it and keep serving, and some etcd code paths panic on states that
// must not be served through (for example this member missing from the
// member list after it was removed).
func (s *Service) recoverFatal(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer func() {
			if p := recover(); p != nil {
				if p == http.ErrAbortHandler {
					panic(p)
				}
				s.die(fmt.Sprintf("handler panic: %v", p))
				w.WriteHeader(http.StatusInternalServerError)
			}
		}()
		next.ServeHTTP(w, r)
	})
}

// hasToken compares the request's bearer token with want in constant time
// (both as SHA-256 sums, so the length does not show either).
func hasToken(r *http.Request, want *[32]byte) bool {
	got := sha256.Sum256([]byte(strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")))
	return subtle.ConstantTimeCompare(got[:], want[:]) == 1
}

func unauthorized(w http.ResponseWriter) {
	reply(w, http.StatusUnauthorized, map[string]string{"result": "unauthorized", "error": "missing or wrong bearer token for this route"})
}

func (s *Service) operator(h http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !hasToken(r, &s.operatorTok) {
			unauthorized(w)
			return
		}
		h(w, r)
	}
}

// caller also refuses while this copy is closed (see blocked): 503
// not_ready, which an append's caller treats like any unknown answer.
func (s *Service) caller(h http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !hasToken(r, &s.callerTok) {
			unauthorized(w)
			return
		}
		if why := s.blocked(); why != "" {
			if r.URL.Path == "/v1/append" {
				s.m.appends.WithLabelValues("not_ready").Inc()
			}
			reply(w, http.StatusServiceUnavailable, map[string]string{"result": "not_ready", "error": why})
			return
		}
		h(w, r)
	}
}

func decode(w http.ResponseWriter, r *http.Request, v any) error {
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxBodyBytes))
	dec.DisallowUnknownFields()
	if err := dec.Decode(v); err != nil {
		var mb *http.MaxBytesError
		if errors.As(err, &mb) {
			return &tooLarge{int(mb.Limit) + 1}
		}
		return bad("body is not the expected JSON: %v", err)
	}
	return nil
}

func reply(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

// fail maps an error to a status. Anything from etcd is 503 with result
// "unknown": for an append the caller must read back or repeat the same
// request id, never assume it failed.
func (s *Service) fail(w http.ResponseWriter, err error) string {
	var br *badRequest
	var tl *tooLarge
	var rf *refused
	switch {
	case errors.As(err, &rf):
		reply(w, http.StatusConflict, map[string]string{"result": "refused", "error": rf.msg})
		return "refused"
	case errors.As(err, &br):
		reply(w, http.StatusBadRequest, map[string]string{"result": "bad_request", "error": br.msg})
		return "bad_request"
	case errors.As(err, &tl):
		reply(w, http.StatusRequestEntityTooLarge, map[string]string{"result": "too_large", "error": tl.Error()})
		return "too_large"
	default:
		s.log.Warn("etcd call failed", zap.Error(err))
		reply(w, http.StatusServiceUnavailable, map[string]string{"result": "unknown", "error": err.Error()})
		return "unknown"
	}
}

func (s *Service) handleAppend(w http.ResponseWriter, r *http.Request) {
	start := time.Now()
	result := s.appendHTTP(w, r)
	s.m.appends.WithLabelValues(result).Inc()
	s.m.appendSeconds.Observe(time.Since(start).Seconds())
}

func (s *Service) appendHTTP(w http.ResponseWriter, r *http.Request) string {
	var req AppendRequest
	if err := decode(w, r, &req); err != nil {
		return s.fail(w, err)
	}
	res, err := s.Append(r.Context(), req)
	if err != nil {
		return s.fail(w, err)
	}
	code := http.StatusOK
	if res.Result != Committed {
		code = http.StatusConflict
	} else {
		s.m.head.WithLabelValues(req.Log).Set(float64(res.Head))
	}
	reply(w, code, res)
	return res.Result
}

func (s *Service) handleRead(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Log         string  `json:"log"`
		After       uint64  `json:"after"`
		Limit       int     `json:"limit"`
		WaitSeconds float64 `json:"wait_seconds"`
	}
	if err := decode(w, r, &req); err != nil {
		s.fail(w, err)
		return
	}
	res, err := s.Read(r.Context(), req.Log, req.After, req.Limit, time.Duration(req.WaitSeconds*float64(time.Second)))
	if err != nil {
		s.fail(w, err)
		return
	}
	reply(w, http.StatusOK, res)
}

type passRequest struct {
	Log        string `json:"log"`
	WriterID   string `json:"writer_id,omitempty"`
	TTLSeconds int64  `json:"ttl_seconds,omitempty"`
	Token      int64  `json:"token,omitempty"`
}

func (s *Service) handleClaim(w http.ResponseWriter, r *http.Request) {
	var req passRequest
	if err := decode(w, r, &req); err != nil {
		s.fail(w, err)
		return
	}
	token, head, result, err := s.Claim(r.Context(), req.Log, req.WriterID, req.TTLSeconds)
	if err != nil {
		s.fail(w, err)
		return
	}
	code := http.StatusOK
	if result != Claimed {
		code = http.StatusConflict
	}
	reply(w, code, map[string]any{"result": result, "token": token, "head": head})
}

func (s *Service) handlePass(w http.ResponseWriter, r *http.Request, op func(context.Context, string, int64) (string, error), ok string) {
	var req passRequest
	if err := decode(w, r, &req); err != nil {
		s.fail(w, err)
		return
	}
	result, err := op(r.Context(), req.Log, req.Token)
	if err != nil {
		s.fail(w, err)
		return
	}
	code := http.StatusOK
	if result != ok {
		code = http.StatusConflict
	}
	reply(w, code, map[string]string{"result": result})
}

func (s *Service) handleRenew(w http.ResponseWriter, r *http.Request) {
	s.handlePass(w, r, s.Renew, Renewed)
}

func (s *Service) handleRelease(w http.ResponseWriter, r *http.Request) {
	s.handlePass(w, r, s.Release, Released)
}

// handleReady answers 200 only when this copy serves (see blocked), sees a
// leader and can answer a linearizable read, which needs a quorum, and the
// cluster is not waiting for its floors after a restore. Otherwise it says why.
func (s *Service) handleReady(w http.ResponseWriter, r *http.Request) {
	if why := s.blocked(); why != "" {
		http.Error(w, why, http.StatusServiceUnavailable)
		return
	}
	if s.etcd.Server.Leader() == 0 {
		http.Error(w, "no leader", http.StatusServiceUnavailable)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
	defer cancel()
	fl, err := s.cli.Get(ctx, floorKey)
	if err != nil {
		http.Error(w, "linearizable read failed: "+err.Error(), http.StatusServiceUnavailable)
		return
	}
	if len(fl.Kvs) > 0 {
		http.Error(w, "restored from a snapshot: appends are refused until scripts/numbers/restore-floor.sh sets every log's floor", http.StatusServiceUnavailable)
		return
	}
	w.WriteHeader(http.StatusOK)
}
