"""pytest plugin: a test that times against the host's quiet carries ``loop_timing``, so it runs only apart.

A test whose verdict rests on the host being quiet takes its measurement beside the host's own idle loop
(:class:`threetears.core.testing.loop_lateness.HostTicker`, which ``quietly``, ``trusted`` and
``best_seconds_interleaved`` all start) and fails as ``CouldNotMeasure`` when that loop ran late. In the unit suite it
runs beside other batches (the pool's other projects and suites, the GitHub shards' ``-n 4``), where the host is
seldom quiet: DuckDB's "within twice" ratios failed that way on brooks-nas, brooks-14th-mbp, brooks-5950x and
markpace-mbp (2026-11-13 to 11-15), a red the code did not earn. The ``loop_timing`` marker runs such a test apart:
out of the unit suite, in the pool's ``loop_timing`` suite and CI's serial pass (``scripts/ci-unit-tests.sh
--loop-timing``).

This makes the marker structural. A test not marked ``loop_timing`` that starts a real ``HostTicker`` fails at once,
on every host, naming the marker: a red every run, never a flake. A test that scripts the host (a fake in place of
``HostTicker``) starts none, and is unaffected.

The same holds for a bound on a real-size test's own time that takes no ``HostTicker``: one turn of the loop timed by
``turn_holds()`` (a 10 ms turn while a pass applies 200,000 rows), a best-of-N by ``best_seconds()``, or the CPU of
one by ``best_cpu_seconds()`` on a real clock. A CPU clock skips the time a process waits for a core, yet the pool's
oversubscribed runners still stretched the CPU the same work spent 1.4-3x (brooks-5950x, brooks-nas, 2026-11-26), so
such a bound passed or failed by runner. Each passes ``TimesApart.check`` as it starts
(:class:`threetears.core.testing.loop_lateness.TimesApart`), which this plugin shuts for a test not marked
``loop_timing``. ``best_cpu_seconds`` on a scripted clock measures no host and is unaffected.

A parallel session leaves every ``loop_timing`` test out (``pytest -n 8``, xdist's workers): beside the other workers it
is measured against their load, not its code, and fails where it holds alone (2026-12-02: a copy budget and a loop
check, both red at ``-n 8`` and green alone). The session says how many it left out and how to run them: apart, one
at a time, ``-m loop_timing -n 0``. A serial session runs them as before.

An ``integration`` test is held to it too: the integration suite's speed tests run apart from the rest of it, in the
pool's ``integration_timing`` suite (``.testament.toml``; ``scripts/test-integration.sh`` runs it after the suite).
Beside the suite's other batches they failed on numbers they hold alone (2026-11-16: the visible-customer set 3.0x
its statement on brooks-nas, 1.41-1.99x alone), the same red the code did not earn.
"""

from __future__ import annotations

from collections.abc import Generator
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from threetears.core.testing.loop_lateness import HostTicker, TimesApart

from tests.speed_budgets import speed_budgets_in

#: the real ``HostTicker.__enter__``, put back after every test
_REAL_ENTER = HostTicker.__enter__

#: what a test outside the timing suite is told
REFUSED = (
    "this test times against the host's quiet (a HostTicker beside it), so it runs apart from other work: "
    "mark it @pytest.mark.loop_timing (tests/timing_suite.py)"
)


#: what a test outside the timing suite that times its own work on this host is told, given the timer
REFUSED_TIMER = (
    "this test bounds its own time on this host ({what}), which a busy host stretches, so it runs apart from other "
    "work: mark it @pytest.mark.loop_timing (tests/timing_suite.py)"
)


#: what a test outside the timing suite that asserts a speed budget on a bare clock is told, given where
REFUSED_BUDGET = (
    "this test holds its own measured time under a multiple of another's or under a sub-second budget ({where}), "
    "which a busy host breaks without the code being wrong, so it runs apart from other work: mark it "
    "@pytest.mark.loop_timing (tests/timing_suite.py), or count the work it does instead of timing it"
)

#: tests that assert such a budget unmarked, each named ``<path from the repo root>::<test>`` with why it may. Empty
#: means none may.
BUDGET_EXEMPT: dict[str, str] = {
    "packages/evals/tests/test_concurrent_cells.py::test_a_run_not_measuring_latency_runs_its_cells_concurrently_and_measurably_faster": (
        "the evals line carries this test and its own fix (it rides a separate branch, not this one); until that"
        " branch merges and marks it loop_timing, develop's copy is let through here. Remove this entry then."
    ),
}

_ROOT = Path(__file__).resolve().parent.parent


#: what a parallel session says at its end: its workers left every timing test out
LEFT_OUT = (
    "loop_timing tests were left out of this parallel run: they time against the host, so they run apart, one at a "
    "time: pytest -m loop_timing -n 0 (tests/timing_suite.py)"
)


def _parallel(config: pytest.Config) -> bool:
    """whether this session runs its tests on xdist's workers: the controller asked for some, or this is one."""
    if hasattr(config, "workerinput"):
        return True
    return config.getoption("numprocesses", default=None) not in (None, 0, "0")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """leave every ``loop_timing`` test out of a parallel session, as deselected; a serial session keeps them.

    xdist's workers collect, so this runs on each of them, and each leaves out the same tests.

    :param config: the session's config
    :ptype config: pytest.Config
    :param items: the collected tests, changed in place
    :ptype items: list[pytest.Item]
    :return: nothing
    :rtype: None
    """
    if not _parallel(config):
        return
    timed = [item for item in items if _times_apart(item)]
    if timed:
        items[:] = [item for item in items if not _times_apart(item)]
        config.hook.pytest_deselected(items=timed)


def pytest_terminal_summary(terminalreporter: Any, exitstatus: int, config: pytest.Config) -> None:
    """end a parallel run's report saying the timing tests were left out and how to run them.

    :param terminalreporter: pytest's terminal reporter
    :ptype terminalreporter: Any
    :param exitstatus: the session's exit status
    :ptype exitstatus: int
    :param config: the session's config
    :ptype config: pytest.Config
    :return: nothing
    :rtype: None
    """
    if _parallel(config) and not hasattr(config, "workerinput"):
        terminalreporter.write_line(LEFT_OUT)


def _refused(self: HostTicker) -> HostTicker:
    """``HostTicker.__enter__`` in a test outside the timing suite: fail it, saying why."""
    pytest.fail(REFUSED, pytrace=False)


def _refused_timer(what: str) -> None:
    """``TimesApart``'s refusal in a test outside the timing suite: fail it, naming the timer and the marker."""
    pytest.fail(REFUSED_TIMER.format(what=what), pytrace=False)


def _times_apart(item: pytest.Item) -> bool:
    """whether ``item`` may start the host's idle loop: marked ``loop_timing``, a unit and an integration test alike."""
    return item.get_closest_marker("loop_timing") is not None


@cache
def _unmarked_budgets(path: Path) -> dict[str, list[str]]:
    """the tests of a module that assert a speed ratio or sub-second budget on a clock, by name (see
    tests/speed_budgets.py), read once."""
    return speed_budgets_in(path)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """fail a test not marked ``loop_timing`` that holds its own measured time under a ratio or a sub-second budget.

    :param item: the test
    :ptype item: pytest.Item
    :return: nothing
    :rtype: None
    """
    if _times_apart(item) or not isinstance(item, pytest.Function):
        return
    name = f"{item.cls.__qualname__}.{item.originalname}" if item.cls is not None else item.originalname
    found = _unmarked_budgets(Path(str(item.path))).get(name)
    if not found:
        return
    try:
        key = f"{Path(str(item.path)).resolve().relative_to(_ROOT).as_posix()}::{name}"
    except ValueError:
        key = f"{item.path}::{name}"
    if key in BUDGET_EXEMPT:
        return
    pytest.fail(REFUSED_BUDGET.format(where="; ".join(found)), pytrace=False)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None, Any, Any]:
    """the real ``HostTicker`` and an open ``TimesApart`` for a test that times apart, the refusing ones for any other,
    over its setup, call and teardown; whatever was in place before, after.

    :param item: the test
    :ptype item: pytest.Item
    :param nextitem: the test after it
    :ptype nextitem: pytest.Item | None
    :return: the protocol's result
    :rtype: Generator[None, Any, Any]
    """
    before, refusal_before = HostTicker.__dict__["__enter__"], TimesApart.refusal
    apart = _times_apart(item)
    HostTicker.__enter__ = _REAL_ENTER if apart else _refused  # type: ignore[method-assign]
    TimesApart.refusal = None if apart else _refused_timer
    try:
        return (yield)
    finally:
        HostTicker.__enter__ = before  # type: ignore[method-assign]
        TimesApart.refusal = refusal_before
