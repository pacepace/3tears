"""Thin shell over the canonical no-silent-swallow walker.

An exception handler logs, re-raises, or carries a ``# NOSILENT: <reason>`` marker. A
handler whose body is only ``pass`` hides the failure until the failure is the outage, and
a ``contextlib.suppress`` is the same thing with better manners.

**Workspace-wide.** ``src_roots`` is left unset so the runner discovers every
transitively-reachable src tree rather than reading a hand-maintained list. A new package
is covered the moment it is a path-dep, and cannot be added while quietly sitting outside
the gate.

The scope was widened one package at a time, each only after every handler in it had
actually been read and either fixed or given a reason, because marking them unread would
have produced exactly the rubber-stamp this rule exists to prevent, in the rule that can
least afford one. What that review kept turning up was not the bare ``pass`` but the
handler that returns a plausible value: a memory search answering "nothing found" when
three of its four branches had failed, a replay ending short of the stream head and
reporting a clean tail, a restore reporting success after feeding a partial archive. Those
read as ordinary results at every layer above them.

A marker is for the case where the failure is the expected outcome and there is nothing to
tell anyone: a probing loop trying each candidate encoding in turn. Everything else logs.

**Broad and cancellation handlers are held to more, and no marker excuses them.** An
``except Exception`` re-raises or calls :func:`threetears.observe.contain`, which logs the
traceback and counts the site on ``contained_errors_total``; an ``except CancelledError``
re-raises, and stopping another task is :func:`threetears.observe.cancel_and_wait`. A log line
was never enough there: the caller still carried on with an answer it could not tell from a
real one. Every package is checked, a new one included.

**In a data-path module a fallback to a slow path is counted, and a marker alone is refused.** The hub's COPY
encoder fell back from Arrow to per-value Python on every write for weeks behind a ``# NOSILENT`` marker; an audit
(2026-11-28) found ten more. In the modules :data:`_DATA_PATH_MODULES` names, a handler or a fast path's None/False
branch that runs a slow path (values made Python, rows as dicts, JSON, a whole read) calls
:func:`threetears.observe.slow_path` there (:mod:`threetears.enforcement.no_silent_swallow.slow_paths`). A path slow
by design is listed in :data:`_SLOW_BY_DESIGN` with its reason.
"""

from __future__ import annotations

from pathlib import Path

from threetears.enforcement.no_silent_swallow import (
    NoSilentSwallowConfig,
    run_no_silent_swallow_enforcement,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: the data-path modules: where rows and keys move, and a slow fallback costs per row
_DATA_PATH_MODULES = (
    "packages/core/src/threetears/core/backends/*",
    "packages/core/src/threetears/core/collections/*",
    "packages/core/src/threetears/core/keyed/*",
    "packages/core/src/threetears/core/keyset.py",
    "packages/core/src/threetears/core/shared_arrow.py",
    "packages/core/src/threetears/core/cache/*",
    "packages/interfaces/src/threetears/interfaces/keyed/*",
)

#: paths slow by design, ``path:qualname`` to the reason
_SLOW_BY_DESIGN = (
    (
        "packages/core/src/threetears/core/backends/arrow_copy.py:<module>",
        "the optional pyarrow import probe at load; no rows pass here, and the JSON copy it leads to is counted at "
        "nats_proxy.copy_json",
    ),
    (
        "packages/core/src/threetears/core/cache/duckdb.py:<module>",
        "the optional pyarrow import probe at load; no rows pass here",
    ),
    (
        "packages/core/src/threetears/core/collections/quiet_cleanup.py:QuietCleanup._clean_scope",
        "one row's values a batch, the paging cursor (the batch's last row), never the batch's rows",
    ),
    (
        "packages/core/src/threetears/core/collections/file_set_files.py:write_file_set_first_job",
        "no fallback: the branch is a first view's one write (no record of it yet), in the worker process, and the "
        "file already there is the fast answer; the record's JSON is one small file, never rows",
    ),
)

_CONFIG = NoSilentSwallowConfig(
    repo_root=_REPO_ROOT,
    exemptions_path=_REPO_ROOT / "tests" / "enforcement" / "_no_silent_swallow_exemptions.txt",
    data_path_modules=_DATA_PATH_MODULES,
    slow_by_design=_SLOW_BY_DESIGN,
)


def test_no_handler_swallows_without_saying_why() -> None:
    """Deliberate silence is fine and has to be stated; accidental silence is the bug."""
    run_no_silent_swallow_enforcement(_CONFIG)
