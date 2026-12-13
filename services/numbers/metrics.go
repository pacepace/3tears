package numbers

import (
	"github.com/prometheus/client_golang/prometheus"
)

// metrics are this copy's own. They live in a per-service registry so several
// copies can run in one test process; etcd's metrics sit on the default
// registry and both are served together on /metrics.
type metrics struct {
	reg           *prometheus.Registry
	appends       *prometheus.CounterVec
	appendSeconds prometheus.Histogram
	head          *prometheus.GaugeVec
	writerChanges *prometheus.CounterVec
	followers     prometheus.Gauge
}

func newMetrics(s *Service) *metrics {
	m := &metrics{
		reg: prometheus.NewRegistry(),
		appends: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "numbers_append_total", Help: "Appends by result.",
		}, []string{"result"}),
		appendSeconds: prometheus.NewHistogram(prometheus.HistogramOpts{
			Name: "numbers_append_seconds", Help: "Time to answer an append.",
			// A commit is one fsync on each of a quorum; etcd's disk target is
			// a 10 ms p99 fsync, so the interesting range is 1 ms to 5 s.
			Buckets: prometheus.ExponentialBuckets(0.001, 2.5, 10),
		}),
		head: prometheus.NewGaugeVec(prometheus.GaugeOpts{
			Name: "numbers_head", Help: "Last committed number per log, as last seen by this copy.",
		}, []string{"log"}),
		writerChanges: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "numbers_writer_changes_total", Help: "Writer's passes granted per log.",
		}, []string{"log"}),
		followers: prometheus.NewGauge(prometheus.GaugeOpts{
			Name: "numbers_followers", Help: "Reads held open waiting for a new entry.",
		}),
	}
	m.reg.MustRegister(m.appends, m.appendSeconds, m.head, m.writerChanges, m.followers,
		&alarmCollector{s},
		prometheus.NewGaugeFunc(prometheus.GaugeOpts{
			Name: "numbers_serving", Help: "1 when this copy serves the log's calls; 0 while it waits for its peer comparison, finds a difference or a CORRUPT alarm is on (/readyz says why).",
		}, func() float64 { return map[bool]float64{true: 1}[s.blocked() == ""] }),
		prometheus.NewCounterFunc(prometheus.CounterOpts{
			Name: "numbers_log_lines_dropped_total", Help: "Log lines dropped because the output was not keeping up.",
		}, func() float64 { return float64(s.logw.dropped.Load()) }),
	)
	return m
}

var alarmDesc = prometheus.NewDesc("numbers_alarm", "Active etcd alarms by type (NOSPACE, CORRUPT).", []string{"type"}, nil)

// alarmCollector reads the alarm list at scrape time. Both known types are
// always reported, at 0 when clear, so a dashboard sees the series exist.
type alarmCollector struct{ s *Service }

func (c *alarmCollector) Describe(ch chan<- *prometheus.Desc) { ch <- alarmDesc }

func (c *alarmCollector) Collect(ch chan<- prometheus.Metric) {
	counts := map[string]float64{"NOSPACE": 0, "CORRUPT": 0}
	for _, a := range c.s.etcd.Server.Alarms() {
		counts[a.Alarm.String()]++
	}
	for t, n := range counts {
		ch <- prometheus.MustNewConstMetric(alarmDesc, prometheus.GaugeValue, n, t)
	}
}
