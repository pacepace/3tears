// Package numbers is the number service: it gives out the number and order of
// each change, one log per name, with the whole etcd server running inside the
// process. It offers only append, read and the writer's pass; no etcd key or
// operation outside its own log prefixes is reachable through it.
package numbers

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// Settings that the owner's rulings fix; they are not knobs.
const (
	// etcd warns above 8 GiB and the design caps the store there. 4 GiB covers
	// about 500,000 live entries of ~1 KiB with room for MVCC history.
	maxQuotaBytes     = 8 << 30
	defaultQuotaBytes = 4 << 30
	// The periodic hash comparison between copies. The design asks for "a few
	// hours"; each pass hashes the whole store, which is small here.
	defaultCorruptCheckEvery = 3 * time.Hour
	// CompactHashCheck needs regular compaction to compare anything. Readers
	// always re-read by key, so dropping older revisions loses nothing they use.
	autoCompactionMode      = "periodic"
	autoCompactionRetention = "1h"
)

// Config is everything the service accepts. There is deliberately no field for
// etcd's client listener: etcd's own client door is never opened.
type Config struct {
	Name           string // this copy's member name
	DataDir        string
	PeerListenURL  string // https://host:port
	PeerAdvertise  string // https://host:port others use to reach this copy
	InitialCluster string // name=https://host:port,...
	ClusterState   string // "new" or "existing"

	PeerCertFile string
	PeerKeyFile  string
	PeerCAFile   string

	QuotaBytes        int64         // 0 means defaultQuotaBytes
	CorruptCheckEvery time.Duration // 0 means defaultCorruptCheckEvery

	// CallerTokenRef and OperatorTokenRef name where each bearer token is
	// read from: env://NAME (an environment variable) or file:///path. The
	// value itself never appears in a flag, a log line or an error.
	CallerTokenRef   string
	OperatorTokenRef string

	// UnsafeNoFsync exists only so that asking for it is refused loudly rather
	// than ignored.
	UnsafeNoFsync bool

	// TestOnlyPlainLoopbackPeers lets the Go tests run three copies in one
	// process without certificates. It is refused unless every peer address is
	// a loopback address, so it can never carry traffic between machines.
	TestOnlyPlainLoopbackPeers bool

	// LogOutput receives etcd's and the service's logs through a writer that
	// never blocks the server. nil means stdout.
	LogOutput io.Writer

	// OnFatal is called once when the process must stop: etcd stopped on its
	// own (critical error, member removed) or a handler panicked. The binary
	// exits; tests record it. nil means exit(1).
	OnFatal func(reason string)
}

// Refusal is a startup refusal. Its message names the fix.
type Refusal struct{ Msg string }

func (r *Refusal) Error() string { return "numbers: refusing to start: " + r.Msg }

func refuse(format string, args ...any) error {
	return &Refusal{Msg: fmt.Sprintf(format, args...)}
}

// IsRefusal reports whether err is a startup refusal.
func IsRefusal(err error) bool {
	var r *Refusal
	return errors.As(err, &r)
}

// validate applies the startup refusals that need no running server and fills
// defaults. The refusal on a failed initial corruption check happens in Start.
func (c *Config) validate() error {
	if c.UnsafeNoFsync {
		return refuse("unsafe no-fsync is set; it acknowledges writes before they are on disk and loses them on a crash. Fix: remove the unsafe no-fsync setting; there is no supported way to run without fsync")
	}
	if c.Name == "" || c.DataDir == "" || c.PeerListenURL == "" || c.PeerAdvertise == "" || c.InitialCluster == "" {
		return refuse("name, data dir, peer listen URL, peer advertise URL and initial cluster are all required. Fix: set every one")
	}
	if c.ClusterState == "" {
		c.ClusterState = "new"
	}
	if c.ClusterState != "new" && c.ClusterState != "existing" {
		return refuse("cluster state %q is not \"new\" or \"existing\". Fix: set one of them", c.ClusterState)
	}
	if c.QuotaBytes == 0 {
		c.QuotaBytes = defaultQuotaBytes
	}
	if c.QuotaBytes < 0 || c.QuotaBytes > maxQuotaBytes {
		return refuse("quota %d bytes is outside 1 byte to 8 GiB; above 8 GiB etcd's own guidance says the store slows and recovery takes too long. Fix: set the quota to 8 GiB or less (default 4 GiB) and prune old entries", c.QuotaBytes)
	}
	if c.CorruptCheckEvery == 0 {
		c.CorruptCheckEvery = defaultCorruptCheckEvery
	}
	if c.CorruptCheckEvery < 0 {
		return refuse("the periodic corruption check cannot be turned off. Fix: leave it unset (3h) or give a positive interval")
	}
	if err := c.startState(); err != nil {
		return err
	}
	urls, err := c.peerURLs()
	if err != nil {
		return err
	}
	if c.TestOnlyPlainLoopbackPeers {
		for _, u := range urls {
			if u.Scheme != "http" || !isLoopback(u.Hostname()) {
				return refuse("the TEST-ONLY plain loopback peers setting is on but peer address %s is not plain http on a loopback address. Fix: turn the test-only setting off and use https peer addresses with certificates", u.String())
			}
		}
		return nil
	}
	for _, u := range urls {
		if u.Scheme != "https" {
			return refuse("peer address %s is not https; peers must use TLS with client certificates. Fix: use https:// peer addresses and set the peer certificate, key and CA", u.String())
		}
	}
	for _, f := range []struct{ what, path string }{
		{"certificate", c.PeerCertFile}, {"key", c.PeerKeyFile}, {"trusted CA", c.PeerCAFile},
	} {
		if f.path == "" {
			return refuse("peer TLS %s is not set. Fix: mount the peer certificate, key and CA and set their paths", f.what)
		}
		if _, err := os.Stat(f.path); err != nil {
			return refuse("peer TLS %s %s cannot be read (%v). Fix: mount the peer certificate, key and CA at the configured paths", f.what, f.path, err)
		}
	}
	return nil
}

// Files the scripts leave in a data directory. replaceMarker says a replace is
// in progress, so an empty directory may join an existing cluster;
// restoreMarker holds the id of the restore that made the directory.
const (
	replaceMarker = "numbers-replacing"
	restoreMarker = "numbers-restored"
)

// startState refuses an existing cluster with no data here, unless a replace
// put its marker down: a copy that lost its disk and rejoins under its old
// identity could vote for or acknowledge things it no longer holds.
func (c *Config) startState() error {
	_, err := os.Stat(filepath.Join(c.DataDir, "member"))
	_, merr := os.Stat(filepath.Join(c.DataDir, replaceMarker))
	if c.ClusterState == "existing" && os.IsNotExist(err) && merr != nil {
		return refuse("the cluster state is \"existing\" but data dir %s holds no data and no replace is in progress. Fix: if this copy's disk was lost or replaced, rejoin it with scripts/numbers/replace-member.sh <copy>; never start it under its old identity on an empty disk", c.DataDir)
	}
	return nil
}

// readTokens resolves both token references. Each token must be at least 32
// characters and the two must differ, so the caller's token never opens an
// operator door. Only their SHA-256 sums are kept.
func (c *Config) readTokens() (caller, operator [32]byte, err error) {
	var vals [2]string
	for i, t := range []struct{ what, ref string }{{"caller", c.CallerTokenRef}, {"operator", c.OperatorTokenRef}} {
		var v string
		switch {
		case strings.HasPrefix(t.ref, "env://"):
			v = os.Getenv(strings.TrimPrefix(t.ref, "env://"))
		case strings.HasPrefix(t.ref, "file://"):
			b, ferr := os.ReadFile(strings.TrimPrefix(t.ref, "file://"))
			if ferr != nil {
				return caller, operator, refuse("the %s token file %s cannot be read (%v). Fix: mount the token file at that path", t.what, strings.TrimPrefix(t.ref, "file://"), ferr)
			}
			v = string(b)
		default:
			// The reference is not echoed: it may be the token itself.
			return caller, operator, refuse("the %s token reference is missing or is not env://NAME or file:///path. Fix: give -%s-token-ref as a reference; never put the token itself on the command line", t.what, t.what)
		}
		if vals[i] = strings.TrimSpace(v); len(vals[i]) < 32 {
			return caller, operator, refuse("the %s token from %s is missing or shorter than 32 characters. Fix: store one made with `openssl rand -hex 32` there", t.what, t.ref)
		}
	}
	if vals[0] == vals[1] {
		return caller, operator, refuse("the caller and operator tokens are the same. Fix: give each its own token, so callers cannot reach the operator doors")
	}
	return sha256.Sum256([]byte(vals[0])), sha256.Sum256([]byte(vals[1])), nil
}

// peerURLs parses every peer address this copy will listen on, advertise or
// dial, so that none of them can slip past the TLS rule.
func (c *Config) peerURLs() ([]*url.URL, error) {
	raw := []string{c.PeerListenURL, c.PeerAdvertise}
	for _, m := range strings.Split(c.InitialCluster, ",") {
		_, u, ok := strings.Cut(m, "=")
		if !ok {
			return nil, refuse("initial cluster member %q is not name=url. Fix: write the initial cluster as name=https://host:port,...", m)
		}
		raw = append(raw, u)
	}
	out := make([]*url.URL, 0, len(raw))
	for _, r := range raw {
		u, err := url.Parse(r)
		if err != nil || u.Host == "" {
			return nil, refuse("peer address %q is not a URL. Fix: use https://host:port", r)
		}
		out = append(out, u)
	}
	return out, nil
}

func isLoopback(host string) bool {
	if host == "localhost" {
		return true
	}
	ip := net.ParseIP(host)
	return ip != nil && ip.IsLoopback()
}
