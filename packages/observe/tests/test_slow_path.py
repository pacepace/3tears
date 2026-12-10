"""unit tests for ``threetears.observe.slow_path``.

a fallback from a fast data path to a slow one is counted on two metrics (times, rows) by site and logged
at WARNING at most once per site a minute; every call counts, logged or not.
"""

from __future__ import annotations

import importlib
import logging
import uuid

import pytest
from prometheus_client import REGISTRY

from threetears.observe import slow_path

#: the module itself: ``threetears.observe.slow_path`` names the function once the package is imported
slow_path_module = importlib.import_module("threetears.observe.slow_path")


def _site() -> str:
    return f"test.site_{uuid.uuid4().hex[:8]}"


def _sample(name: str, site: str) -> float:
    return REGISTRY.get_sample_value(name, {"site": site}) or 0.0


def _warnings(caplog: pytest.LogCaptureFixture, site: str) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.getMessage() == "slow path taken" and getattr(r, "extra_data", {}).get("slow_path_site") == site
    ]


class TestSlowPath:
    def test_each_call_counts_times_and_rows_on_the_metrics(self) -> None:
        site = _site()
        assert _sample("threetears_slow_path_total", site) == 0
        slow_path(site, 10, "no arrow plan")
        slow_path(site, 5, "no arrow plan")
        assert _sample("threetears_slow_path_total", site) == 2
        assert _sample("threetears_slow_path_rows_total", site) == 15

    def test_the_warning_is_written_once_a_minute_per_site(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        site, other = _site(), _site()
        now = [1000.0]
        monkeypatch.setattr(slow_path_module.time, "monotonic", lambda: now[0])
        with caplog.at_level(logging.WARNING):
            slow_path(site, 3, "json copy")
            slow_path(site, 3, "json copy")
            slow_path(other, 1, "json copy")
            now[0] += 59.0
            slow_path(site, 3, "json copy")
            assert len(_warnings(caplog, site)) == 1
            assert len(_warnings(caplog, other)) == 1
            now[0] += 1.0
            slow_path(site, 4, "json copy")
        logged = _warnings(caplog, site)
        assert len(logged) == 2
        assert all(r.levelno == logging.WARNING for r in logged)
        assert getattr(logged[0], "extra_data") == {
            "slow_path_site": site,
            "why": "json copy",
            "rows": 3,
            "taken_since_last_warning": 1,
        }
        # the second WARNING carries the calls since the first: the two it held back, and its own
        assert getattr(logged[1], "extra_data")["taken_since_last_warning"] == 3
        assert _sample("threetears_slow_path_total", site) == 4

    def test_the_warning_carries_the_detail_it_is_given_and_never_a_label_of_it(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        site = _site()
        now = [2000.0]
        monkeypatch.setattr(slow_path_module.time, "monotonic", lambda: now[0])
        detail = {"table": "state_fingerprints", "column": "date_created", "kinds": "datetime"}
        with caplog.at_level(logging.WARNING):
            slow_path(site, 4, "a column of mixed kinds or no arrow kind", detail=detail)
        [logged] = _warnings(caplog, site)
        assert getattr(logged, "extra_data") == {
            "slow_path_site": site,
            "why": "a column of mixed kinds or no arrow kind",
            "rows": 4,
            "taken_since_last_warning": 1,
            "detail": detail,
        }
        # the metrics stay one series a site: the detail is the log's alone
        assert _sample("threetears_slow_path_total", site) == 1
        labelled = [
            sample.labels
            for metric in REGISTRY.collect()
            for sample in metric.samples
            if sample.name == "threetears_slow_path_total" and sample.labels.get("site") == site
        ]
        assert labelled == [{"site": site}]
