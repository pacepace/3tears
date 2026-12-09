"""Moved to :mod:`threetears.core.request_timing` (0.97.0): this path re-exports its names, the same objects.

The counter sends nothing and touches no backend, so it no longer lives under ``threetears.core.backends``, which a
consumer's "no L3 here" gate treats as L3 access whole. Import it from :mod:`threetears.core.request_timing`; this
path stays for the code that imports it here (expand/contract: it goes once no consumer does).
"""

from __future__ import annotations

from threetears.core.request_timing import (
    RequestTimings,
    built_here,
    clock,
    note_round_trip,
    timed_build,
    timing_requests,
)

__all__ = [
    "RequestTimings",
    "built_here",
    "clock",
    "note_round_trip",
    "timed_build",
    "timing_requests",
]
