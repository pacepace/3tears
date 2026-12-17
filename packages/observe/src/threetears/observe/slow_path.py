"""one way for a fast data path to say it fell back to a slow one: counted, and logged at WARNING.

a data path that cannot take its fast form (Arrow end to end) and runs a slow one instead -- values read
into Python one by one, a request sent as JSON, a whole read -- still answers correctly, so nothing above it
can tell. 3tears met that as the hub's COPY encoder: its ``except`` was marked ``# NOSILENT`` and nothing
counted it, so every write took the slow path for weeks before an audit (2026-11-28) found it, with ten
more like it in 3tears, the hub and the reports pod.

:func:`slow_path` is the one call each such fallback makes. it counts the fallback on
``threetears_slow_path_total{site}`` and the rows it carried on ``threetears_slow_path_rows_total{site}``
(metrics, not alerts: alerting on them is configured in Grafana), and logs one WARNING with the site, why and
rows (and, where the caller names it, what was slow: ``detail``, the log's alone), at most once per site a minute so a
fallback on every write still leaves a readable log.
``tests/enforcement/test_no_silent_swallow.py`` refuses a fallback in a data-path module that does not call it.

the counters are the read side (a test reads ``threetears_slow_path_total`` from the prometheus registry). each
site's WARNING is timed by a small object built once for it (:class:`~threetears.observe.build_once.BuildOnce`),
like the metric's own child.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final

from threetears.observe.build_once import BuildOnce
from threetears.observe.logging import get_logger
from threetears.observe.metrics import counter

__all__ = ["slow_path"]

log = get_logger(__name__)

#: the WARNING for one site is written at most once in this many seconds; every call is still counted
_LOG_INTERVAL_SECONDS: Final = 60.0

#: the stable message every slow-path WARNING carries, so one log query finds them all
_MESSAGE: Final = "slow path taken"

_FALLBACKS = counter(
    "threetears_slow_path_total",
    description="times a data path fell back from its fast form to a slow one, by site",
    label_names=("site",),
)
_ROWS = counter(
    "threetears_slow_path_rows_total",
    description="rows a data path carried through its slow fallback, by site",
    label_names=("site",),
)


@dataclass(eq=False)
class _Site:
    """one site's calls since its last WARNING and when the next may be written, guarded by its own lock."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    #: calls since the last WARNING was written, this one's included
    taken: int = 0
    #: the monotonic time from which the next WARNING may be written; 0 so the first call logs
    log_after: float = 0.0


#: one :class:`_Site` per site name, built on its first fallback
_SITES: BuildOnce[str, _Site] = BuildOnce()


def slow_path(site: str, rows: int, why: str, *, detail: Mapping[str, str] | None = None) -> None:
    """count a fallback from a fast data path to a slow one, and log it at WARNING at most once a minute per site.

    call it in the branch that takes the slow path, every time it is taken.

    :param site: where, a short fixed name (``"schema_backed.save_arrow"``); never a value per call, as it is a
        metric label
    :ptype site: str
    :param rows: the rows (or values) the slow path carried
    :ptype rows: int
    :param why: what sent it there, short (``"no arrow write plan"``); in the log, never a label
    :ptype why: str
    :param detail: what was slow, named for the log alone (a copy's table, column and the kinds of value it held),
        never a label: a table or column name per call would make a metric series of each. Rate-limited with the
        WARNING, so the line written names the call that wrote it
    :ptype detail: Mapping[str, str] | None
    :return: nothing
    :rtype: None
    """
    _FALLBACKS.labels(site=site).inc()
    _ROWS.labels(site=site).inc(rows)
    entry = _SITES.get(site, _Site)
    now = time.monotonic()
    with entry.lock:
        entry.taken += 1
        due = now >= entry.log_after
        taken = entry.taken
        if due:
            entry.log_after = now + _LOG_INTERVAL_SECONDS
            entry.taken = 0
    if due:
        data: dict[str, object] = {"slow_path_site": site, "why": why, "rows": rows, "taken_since_last_warning": taken}
        if detail is not None:
            data["detail"] = dict(detail)
        log.warning(_MESSAGE, extra={"extra_data": data})
