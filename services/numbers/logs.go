package numbers

import (
	"io"
	"sync/atomic"

	"go.uber.org/zap"
	"go.uber.org/zap/zapcore"
)

// logQueueLines bounds the lines held while the output is slow. etcd logs a
// few lines per second in steady state, so this absorbs a stall of minutes;
// past it lines are dropped and counted rather than stalling the server.
const logQueueLines = 4096

// nonBlockingWriter hands each line to a drain goroutine. A stalled stdout
// (a full pipe, a paused log shipper) would otherwise block etcd's raft loop
// inside a log call, which can cost the copy its leadership or its place.
type nonBlockingWriter struct {
	lines   chan []byte
	dropped atomic.Uint64
}

func newNonBlockingWriter(out io.Writer) *nonBlockingWriter {
	w := &nonBlockingWriter{lines: make(chan []byte, logQueueLines)}
	go func() {
		for l := range w.lines {
			_, _ = out.Write(l)
		}
	}()
	return w
}

// Write never blocks: it queues a copy of p or drops it.
func (w *nonBlockingWriter) Write(p []byte) (int, error) {
	line := append([]byte(nil), p...)
	select {
	case w.lines <- line:
	default:
		w.dropped.Add(1)
	}
	return len(p), nil
}

// Sync is a no-op: waiting for the output is exactly what this writer avoids.
func (w *nonBlockingWriter) Sync() error { return nil }

func newLogger(w *nonBlockingWriter) *zap.Logger {
	enc := zapcore.NewJSONEncoder(zap.NewProductionEncoderConfig())
	return zap.New(zapcore.NewCore(enc, w, zap.InfoLevel), zap.ErrorOutput(w))
}
