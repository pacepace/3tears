package numbers

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	clientv3 "go.etcd.io/etcd/client/v3"
	"go.etcd.io/etcd/pkg/v3/featuregate"
	"go.etcd.io/etcd/server/v3/embed"
	"go.etcd.io/etcd/server/v3/etcdserver/api/v3client"
	"go.etcd.io/etcd/server/v3/features"
	"go.uber.org/zap"
)

// clusterToken is etcd's initial cluster token; a restore must use the same.
const clusterToken = "numbers"

// Service is one copy of the number service.
type Service struct {
	cfg     Config
	etcd    *embed.Etcd
	cli     *clientv3.Client
	log     *zap.Logger
	logw    *nonBlockingWriter
	m       *metrics
	closing atomic.Bool
	fatal   sync.Once

	callerTok, operatorTok [32]byte // SHA-256 of each token
	peerHTTP               *http.Client
	// open is false until this process has compared its data with a peer
	// and found it equal; why says what it waits for.
	open atomic.Bool
	why  atomic.Pointer[string]
}

// Start validates cfg, applies the startup refusals and starts the embedded
// etcd server. It returns before the copy has joined its cluster; use Ready.
func Start(cfg Config) (*Service, error) {
	if err := cfg.validate(); err != nil {
		return nil, err
	}
	out := cfg.LogOutput
	if out == nil {
		out = os.Stdout
	}
	s := &Service{cfg: cfg, logw: newNonBlockingWriter(out)}
	var err error
	if s.callerTok, s.operatorTok, err = cfg.readTokens(); err != nil {
		return nil, err
	}
	s.setWhy("starting: waiting for a leader")
	s.log = newLogger(s.logw)
	if cfg.TestOnlyPlainLoopbackPeers {
		s.log.Warn("TEST-ONLY plain loopback peers are on: peer traffic is not encrypted or authenticated; never use outside tests")
	}
	ec, err := s.etcdConfig()
	if err != nil {
		return nil, err
	}
	s.peerHTTP = &http.Client{Timeout: 2 * time.Second}
	if !cfg.TestOnlyPlainLoopbackPeers {
		tc, err := ec.PeerTLSInfo.ClientConfig()
		if err != nil {
			return nil, refuse("the peer TLS files do not load (%v). Fix: mount a matching peer certificate, key and CA", err)
		}
		s.peerHTTP.Transport = &http.Transport{TLSClientConfig: tc}
	}
	e, err := embed.StartEtcd(ec)
	if err != nil {
		// etcd returns this as a plain formatted error; the text is matched so
		// the refusal can name the fix.
		if strings.Contains(err.Error(), "data inconsistency with peers") {
			return nil, refuse("the initial corruption check found this copy's data differs from its peers (%v). Fix: replace this copy from its peers with scripts/numbers/replace-member.sh <copy>; do not start it on this data", err)
		}
		return nil, fmt.Errorf("numbers: etcd did not start: %w", err)
	}
	// The member directory exists now, so the replace marker has done its job.
	_ = os.Remove(filepath.Join(cfg.DataDir, replaceMarker))
	s.etcd = e
	s.cli = v3client.New(e.Server)
	s.m = newMetrics(s)
	go s.watchForFatal()
	go s.openWhenChecked()
	return s, nil
}

func (s *Service) etcdConfig() (*embed.Config, error) {
	c := s.cfg
	// Starting from NewConfig keeps etcd's defaults for everything not set
	// here, among them the 300 ms slow-request warning that an empty config
	// leaves at zero (which logs every request).
	ec := embed.NewConfig()
	ec.Name = c.Name
	ec.Dir = c.DataDir
	ec.ZapLoggerBuilder = embed.NewZapLoggerBuilder(s.log)

	// etcd's client door stays closed: no client, client-HTTP or metrics
	// listener. The service reaches etcd only through the in-process client.
	ec.ListenClientUrls = nil
	ec.AdvertiseClientUrls = nil
	ec.ListenClientHttpUrls = nil
	ec.ListenMetricsUrls = nil

	pl, err := url.Parse(c.PeerListenURL)
	if err != nil {
		return nil, err
	}
	pa, err := url.Parse(c.PeerAdvertise)
	if err != nil {
		return nil, err
	}
	ec.ListenPeerUrls = []url.URL{*pl}
	ec.AdvertisePeerUrls = []url.URL{*pa}
	ec.InitialCluster = c.InitialCluster
	ec.ClusterState = c.ClusterState
	ec.InitialClusterToken = clusterToken
	if !c.TestOnlyPlainLoopbackPeers {
		ec.PeerTLSInfo.CertFile = c.PeerCertFile
		ec.PeerTLSInfo.KeyFile = c.PeerKeyFile
		ec.PeerTLSInfo.TrustedCAFile = c.PeerCAFile
		ec.PeerTLSInfo.ClientCertAuth = true
	}

	ec.UnsafeNoFsync = false
	ec.QuotaBackendBytes = c.QuotaBytes
	ec.AutoCompactionMode = autoCompactionMode
	ec.AutoCompactionRetention = autoCompactionRetention
	ec.CorruptCheckTime = c.CorruptCheckEvery
	// Both checks are Alpha and off by default in etcd 3.7. A copy whose data
	// differs is then refused at start, and a difference found while running
	// raises the CORRUPT alarm, which stops every write cluster-wide: late,
	// not wrong.
	gate, ok := ec.ServerFeatureGate.(featuregate.MutableFeatureGate)
	if !ok {
		return nil, errors.New("numbers: etcd feature gate is not settable")
	}
	if err := gate.SetFromMap(map[string]bool{
		string(features.InitialCorruptCheck): true,
		string(features.CompactHashCheck):    true,
	}); err != nil {
		return nil, fmt.Errorf("numbers: setting corruption checks: %w", err)
	}
	return ec, nil
}

// Ready waits until this copy has joined its cluster and can serve.
func (s *Service) Ready(ctx context.Context) error {
	select {
	case <-s.etcd.Server.ReadyNotify():
		return nil
	case <-s.etcd.Server.StopNotify():
		return errors.New("numbers: etcd stopped before it was ready")
	case <-ctx.Done():
		return ctx.Err()
	}
}

// watchForFatal stops the process when etcd stops on its own. Embedded, etcd
// reports critical errors (including this member being removed from the
// cluster) by stopping its server, not by exiting; a process that kept
// answering health checks with a stopped server would look alive and serve
// nothing.
func (s *Service) watchForFatal() {
	select {
	case <-s.etcd.Server.StopNotify():
		s.die("etcd server stopped (critical error or this member was removed from the cluster)")
	case err := <-s.etcd.Err():
		s.die(fmt.Sprintf("etcd listener failed: %v", err))
	}
}

func (s *Service) die(reason string) {
	if s.closing.Load() {
		return
	}
	s.fatal.Do(func() {
		s.log.Error("numbers: stopping the process", zap.String("reason", reason))
		if s.cfg.OnFatal != nil {
			s.cfg.OnFatal(reason)
			return
		}
		// Give the log line a moment to drain; the writer never blocks.
		time.Sleep(200 * time.Millisecond)
		os.Exit(1)
	})
}

// Close stops this copy. It is not a fatal event.
func (s *Service) Close() {
	if !s.closing.CompareAndSwap(false, true) {
		return
	}
	_ = s.cli.Close()
	s.etcd.Close()
	s.peerHTTP.CloseIdleConnections()
}
