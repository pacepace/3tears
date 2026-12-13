// Command numbers runs one copy of the number service.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	numbers "github.com/pacepace/3tears/services/numbers"
)

func main() {
	var c numbers.Config
	var listen string
	flag.StringVar(&c.Name, "name", "", "this copy's member name")
	flag.StringVar(&c.DataDir, "data-dir", "", "data directory on this copy's own disk")
	flag.StringVar(&c.PeerListenURL, "peer-listen", "", "https://host:port to listen on for peers")
	flag.StringVar(&c.PeerAdvertise, "peer-advertise", "", "https://host:port peers use to reach this copy")
	flag.StringVar(&c.InitialCluster, "initial-cluster", "", "name=https://host:port,... for every copy")
	flag.StringVar(&c.ClusterState, "cluster-state", "new", "new or existing")
	flag.StringVar(&c.PeerCertFile, "peer-cert", "", "peer TLS certificate")
	flag.StringVar(&c.PeerKeyFile, "peer-key", "", "peer TLS key")
	flag.StringVar(&c.PeerCAFile, "peer-ca", "", "CA that signs every copy's peer certificate")
	flag.Int64Var(&c.QuotaBytes, "quota-bytes", 0, "store size limit, at most 8 GiB (default 4 GiB)")
	flag.DurationVar(&c.CorruptCheckEvery, "corrupt-check-every", 0, "time between corruption checks across copies (default 3h)")
	flag.BoolVar(&c.UnsafeNoFsync, "unsafe-no-fsync", false, "refused: present only so that asking for it fails loudly")
	flag.BoolVar(&c.TestOnlyPlainLoopbackPeers, "TEST-ONLY-plain-loopback-peers", false, "TEST ONLY: plain http peers, refused unless every peer address is loopback")
	flag.StringVar(&listen, "listen", ":8080", "address for the HTTP API, health and metrics")
	flag.Parse()

	svc, err := numbers.Start(c)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	srv := &http.Server{Addr: listen, Handler: svc.Handler(), ReadHeaderTimeout: 10 * time.Second}
	go func() {
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			fmt.Fprintln(os.Stderr, "numbers: HTTP listener failed:", err)
			os.Exit(1)
		}
	}()

	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGTERM, syscall.SIGINT)
	<-sig
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	_ = srv.Shutdown(ctx)
	svc.Close()
}
