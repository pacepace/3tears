---
schema: 1
type: feature
scope: observe-render-metrics
date: 2026-12-24
title: threetears.observe renders the default metrics registry for a host's /metrics route
closes: []
---
`counter`, `histogram`, `gauge` and `metered` register on prometheus_client's default registry, but observe exported no
way to render it: its one renderer, `InflightRequestsGauge.render`, serves that gauge's own registry. A host serving
`/metrics` imported prometheus_client for `generate_latest(REGISTRY)` and `CONTENT_TYPE_LATEST` and declared it as a
dependency of its own. `threetears.observe.render_metrics()` returns `(content_type, body)` for the default registry,
the shape `HealthServer`'s `metrics_provider` takes, and an empty plain-text body without prometheus_client, with one
WARNING at the first such render naming the extra to install (`3tears-observe[prometheus]`), so a host that dropped
its own prometheus_client and lacks the extra finds out why its dashboards went blank.

Asked for by scriob's release review (a consumer that keeps one telemetry substrate).

## Consumer note
New: `threetears.observe.render_metrics`. A host may drop its own prometheus_client import for `/metrics`: serve the
body it returns with the content type it returns, or pass it as `HealthServer(metrics_provider=render_metrics)`.
Install `3tears-observe[prometheus]` when doing so, or the body is empty.
