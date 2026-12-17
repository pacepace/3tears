package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"net"
	"net/http"
	"time"
)

// The rig talks to the service only through its HTTP API, with its own copy
// of the wire format, so it tests the contract a real caller sees.

type appendReq struct {
	Log        string   `json:"log"`
	ExpectHead uint64   `json:"expect_head"`
	Token      int64    `json:"token"`
	RequestID  string   `json:"request_id"`
	Tables     []string `json:"tables"`
	File       string   `json:"file"`
	SHA256     string   `json:"sha256"`
}

type appendResp struct {
	Result   string `json:"result"`
	Number   uint64 `json:"number"`
	Revision int64  `json:"revision"`
	Head     uint64 `json:"head"`
	Error    string `json:"error"`
}

type passReq struct {
	Log        string `json:"log"`
	WriterID   string `json:"writer_id,omitempty"`
	TTLSeconds int64  `json:"ttl_seconds,omitempty"`
	Token      int64  `json:"token,omitempty"`
}

type passResp struct {
	Result string `json:"result"`
	Token  int64  `json:"token"`
	Head   uint64 `json:"head"`
	Error  string `json:"error"`
}

type readReq struct {
	Log   string `json:"log"`
	After uint64 `json:"after"`
	Limit int    `json:"limit"`
}

type readResp struct {
	Entries []json.RawMessage `json:"entries"`
	Head    uint64            `json:"head"`
}

// entryView is the part of a stored entry the checks look at.
type entryView struct {
	Number    uint64   `json:"number"`
	Log       string   `json:"log"`
	Tables    []string `json:"tables"`
	File      string   `json:"file"`
	SHA256    string   `json:"sha256"`
	Token     int64    `json:"token"`
	RequestID string   `json:"request_id"`
}

const (
	// A short client timeout on purpose: a call that outlives it is an
	// "unknown" answer, and the rig wants many of those to exercise the
	// repeat rule.
	callTimeout = 2 * time.Second
	// How long a caller keeps repeating an unknown append before the rig
	// calls the service stuck. A full restart takes a few seconds.
	answerWithin = 90 * time.Second
	readPage     = 1000
)

var errNoAnswer = errors.New("no definite answer")

type client struct {
	hc    *http.Client
	urls  []string
	token string // the caller token, sent on every call
}

func newClient(urls []string, token string) *client {
	tr := &http.Transport{
		DialContext:         (&net.Dialer{Timeout: 500 * time.Millisecond}).DialContext,
		MaxIdleConnsPerHost: 32,
		IdleConnTimeout:     30 * time.Second,
	}
	return &client{hc: &http.Client{Transport: tr, Timeout: callTimeout}, urls: urls, token: token}
}

// post sends body to path on copy i. err is set when no HTTP answer came
// back (timeout, refused connection, cut connection).
func (c *client) post(ctx context.Context, i int, path string, body, out any) (int, error) {
	b, err := json.Marshal(body)
	if err != nil {
		return 0, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.urls[i]+path, bytes.NewReader(b))
	if err != nil {
		return 0, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+c.token)
	resp, err := c.hc.Do(req)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(resp.Body)
	if err != nil {
		return 0, err
	}
	if out != nil && len(data) > 0 {
		if err := json.Unmarshal(data, out); err != nil {
			return 0, fmt.Errorf("status %d with a body that is not JSON (%q): %w", resp.StatusCode, data, err)
		}
	}
	return resp.StatusCode, nil
}

// appendDefinite sends an append and, on any unknown answer (503 unknown, a
// timeout, a cut connection), repeats the very same request, same request id,
// to the next copy until the service gives a definite answer. retries counts
// the repeats. A 400 or 413 is a fault in the rig itself and comes back as an
// error.
func (r *rig) appendDefinite(ctx context.Context, rnd *rand.Rand, req appendReq) (res appendResp, retries int, err error) {
	deadline := time.Now().Add(answerWithin)
	i := rnd.IntN(len(r.copies))
	backoff := 50 * time.Millisecond
	for {
		var out appendResp
		code, perr := r.cl.post(ctx, i, "/v1/append", req, &out)
		if ctx.Err() != nil {
			return out, retries, ctx.Err()
		}
		if perr == nil {
			switch {
			case code == http.StatusOK && out.Result == "committed":
				return out, retries, nil
			case code == http.StatusConflict && (out.Result == "head_moved" || out.Result == "not_writer"):
				return out, retries, nil
			case code == http.StatusBadRequest || code == http.StatusRequestEntityTooLarge:
				return out, retries, fmt.Errorf("append %s refused as a bad request: %d %s", req.RequestID, code, out.Error)
			}
		}
		r.stats.unknownAnswers.Add(1)
		retries++
		if time.Now().After(deadline) {
			return out, retries, fmt.Errorf("append %s: %w after %s", req.RequestID, errNoAnswer, answerWithin)
		}
		if err := sleepCtx(ctx, backoff); err != nil {
			return out, retries, err
		}
		backoff = min(2*backoff, time.Second)
		i = (i + 1) % len(r.copies)
	}
}

// passDefinite sends a claim, renew or release and repeats it on unknown
// answers until a definite one, like appendDefinite.
func (r *rig) passDefinite(ctx context.Context, rnd *rand.Rand, path string, req passReq) (passResp, error) {
	deadline := time.Now().Add(answerWithin)
	i := rnd.IntN(len(r.copies))
	for {
		var out passResp
		code, perr := r.cl.post(ctx, i, path, req, &out)
		if ctx.Err() != nil {
			return out, ctx.Err()
		}
		if perr == nil && (code == http.StatusOK || code == http.StatusConflict) {
			return out, nil
		}
		if perr == nil && code == http.StatusBadRequest {
			return out, fmt.Errorf("%s refused as a bad request: %s", path, out.Error)
		}
		if time.Now().After(deadline) {
			return out, fmt.Errorf("%s: %w after %s", path, errNoAnswer, answerWithin)
		}
		if err := sleepCtx(ctx, 200*time.Millisecond); err != nil {
			return out, err
		}
		i = (i + 1) % len(r.copies)
	}
}

// readFrom reads one page of log after `after` from copy i.
func (r *rig) readFrom(ctx context.Context, i int, log string, after uint64) (readResp, error) {
	var out readResp
	code, err := r.cl.post(ctx, i, "/v1/read", readReq{Log: log, After: after, Limit: readPage}, &out)
	if err != nil {
		return out, err
	}
	if code != http.StatusOK {
		return out, fmt.Errorf("read answered %d", code)
	}
	return out, nil
}

// readAll reads the whole of a log from copy i, page by page.
func (r *rig) readAll(ctx context.Context, i int, log string) ([]json.RawMessage, uint64, error) {
	var all []json.RawMessage
	var head uint64
	for {
		page, err := r.readFrom(ctx, i, log, uint64(len(all)))
		if err != nil {
			return nil, 0, err
		}
		all = append(all, page.Entries...)
		head = page.Head
		if len(page.Entries) < readPage {
			return all, head, nil
		}
	}
}

// readEntry reads entry n of a log from any copy that answers.
func (r *rig) readEntry(ctx context.Context, rnd *rand.Rand, log string, n uint64) (*entryView, error) {
	deadline := time.Now().Add(answerWithin)
	i := rnd.IntN(len(r.copies))
	for {
		var out readResp
		code, err := r.cl.post(ctx, i, "/v1/read", readReq{Log: log, After: n - 1, Limit: 1}, &out)
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if err == nil && code == http.StatusOK {
			if len(out.Entries) == 0 {
				return nil, nil
			}
			var e entryView
			if err := json.Unmarshal(out.Entries[0], &e); err != nil {
				return nil, err
			}
			return &e, nil
		}
		if time.Now().After(deadline) {
			return nil, fmt.Errorf("read of %s entry %d: %w", log, n, errNoAnswer)
		}
		if err := sleepCtx(ctx, 200*time.Millisecond); err != nil {
			return nil, err
		}
		i = (i + 1) % len(r.copies)
	}
}

// readHead reads a log's head from any copy that answers.
func (r *rig) readHead(ctx context.Context, rnd *rand.Rand, log string) (uint64, error) {
	deadline := time.Now().Add(answerWithin)
	i := rnd.IntN(len(r.copies))
	for {
		var out readResp
		code, err := r.cl.post(ctx, i, "/v1/read", readReq{Log: log, After: 0, Limit: 1}, &out)
		if ctx.Err() != nil {
			return 0, ctx.Err()
		}
		if err == nil && code == http.StatusOK {
			return out.Head, nil
		}
		if time.Now().After(deadline) {
			return 0, fmt.Errorf("read of %s head: %w", log, errNoAnswer)
		}
		if err := sleepCtx(ctx, 200*time.Millisecond); err != nil {
			return 0, err
		}
		i = (i + 1) % len(r.copies)
	}
}
