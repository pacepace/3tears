"""a test that starts the host's idle loop (a real HostTicker) without ``loop_timing`` fails at once, saying to mark it,
an integration test as much as a unit one; a marked test and a test that scripts the host are left alone
(tests/timing_suite.py). So does one that bounds its own time on the host's clock: ``turn_holds()``, ``best_seconds()``,
``best_cpu_seconds()`` and ``best_tree_cpu_interleaved()`` on a real clock, ``cpu_gaps_while()`` (``TimesApart``). And one that asserts a speed ratio or a sub-second budget on a bare clock (tests/speed_budgets.py)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from threetears.core.testing import loop_lateness
from threetears.core.testing.loop_lateness import HostTicker, TimesApart

_TESTS = """
import pytest

from threetears.core.testing import loop_lateness
from threetears.core.testing.loop_lateness import HostTicker


def test_an_unmarked_timing_test():
    with HostTicker():
        pass


@pytest.mark.loop_timing
def test_a_marked_timing_test():
    with HostTicker():
        pass


@pytest.mark.loop_timing
class TestAMarkedClass:
    def test_inside_it(self):
        with HostTicker():
            pass


@pytest.mark.integration
def test_an_unmarked_integration_speed_test():
    with HostTicker():
        pass


@pytest.mark.integration
@pytest.mark.loop_timing
def test_a_marked_integration_speed_test():
    with HostTicker():
        pass


class _Scripted:
    ticks = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


def test_a_scripted_host(monkeypatch):
    monkeypatch.setattr(loop_lateness, "HostTicker", _Scripted)
    with loop_lateness.HostTicker():
        pass


@pytest.fixture
def ticking():
    with HostTicker():
        yield


def test_an_unmarked_fixture_that_times(ticking):
    pass
"""


def test_only_a_test_that_times_apart_may_start_the_host_s_idle_loop(pytester: pytest.Pytester) -> None:
    """Flips if an unmarked test may start a real HostTicker (in its body or a fixture), an integration test as much as
    a unit one, or a marked or scripted one may not."""
    pytester.makeconftest('pytest_plugins = ["tests.timing_suite"]')
    pytester.makeini("[pytest]\nmarkers =\n    integration: needs a service\n    loop_timing: times apart\n")
    pytester.makepyfile(test_timing=_TESTS)
    result = pytester.runpytest_inprocess("-p", "no:cacheprovider", "-p", "no:asyncio", "-rA")
    result.assert_outcomes(passed=4, failed=2, errors=1)
    result.stdout.fnmatch_lines(
        [
            "*ERROR at setup of test_an_unmarked_fixture_that_times*",
            "*runs apart from other work: mark it @pytest.mark.loop_timing*",
            "*test_an_unmarked_timing_test*",
            "*runs apart from other work: mark it @pytest.mark.loop_timing*",
            "*test_an_unmarked_integration_speed_test*",
            "*runs apart from other work: mark it @pytest.mark.loop_timing*",
        ]
    )


def test_the_real_host_ticker_is_back_after_the_session(pytester: pytest.Pytester) -> None:
    """Flips if a test's refusal outlives it: the class keeps what it had before the inner session."""
    before = HostTicker.__dict__["__enter__"]
    pytester.makeconftest('pytest_plugins = ["tests.timing_suite"]')
    pytester.makeini("[pytest]\nmarkers =\n    loop_timing: times apart\n")
    pytester.makepyfile(test_timing=_TESTS)
    pytester.runpytest_inprocess("-p", "no:cacheprovider", "-p", "no:asyncio")
    assert HostTicker.__dict__["__enter__"] is before
    assert loop_lateness.HostTicker is HostTicker


_TIMER_TESTS = """
import asyncio

import pytest

from threetears.core.testing.calibrate import best_cpu_seconds, best_seconds, best_tree_cpu_interleaved
from threetears.core.testing.loop_lateness import cpu_gaps_while, turn_holds


async def _nothing():
    return None


def test_an_unmarked_hold_bound():
    asyncio.run(cpu_gaps_while(_nothing))


def test_an_unmarked_turn_bound():
    with turn_holds():
        pass


def test_an_unmarked_best_of_n():
    asyncio.run(best_seconds(_nothing))


def test_an_unmarked_cpu_bound():
    asyncio.run(best_cpu_seconds(_nothing))


def test_an_unmarked_tree_cpu_bound():
    asyncio.run(best_tree_cpu_interleaved(_nothing, _nothing, runs=1))


@pytest.mark.integration
def test_an_unmarked_integration_cpu_bound():
    asyncio.run(best_cpu_seconds(_nothing))


@pytest.fixture
def turns():
    with turn_holds() as holds:
        yield holds


def test_an_unmarked_fixture_that_times_turns(turns):
    pass


def test_a_scripted_cpu_clock():
    ticks = iter(range(100))
    assert asyncio.run(best_cpu_seconds(_nothing, runs=2, clock=lambda: float(next(ticks)))) == 1.0


@pytest.mark.loop_timing
def test_a_marked_turn_bound():
    with turn_holds():
        pass


@pytest.mark.loop_timing
def test_a_marked_hold_bound():
    asyncio.run(cpu_gaps_while(_nothing))


@pytest.mark.loop_timing
class TestMarked:
    def test_a_best_of_n(self):
        asyncio.run(best_seconds(_nothing))

    def test_a_cpu_bound(self):
        asyncio.run(best_cpu_seconds(_nothing))

    def test_a_tree_cpu_bound(self):
        asyncio.run(best_tree_cpu_interleaved(_nothing, _nothing, runs=1))
"""


def test_only_a_test_that_times_apart_may_bound_its_own_time_on_the_host(pytester: pytest.Pytester) -> None:
    """Flips if an unmarked test may time a loop turn (turn_holds, in its body or a fixture), a loop's holds
    (cpu_gaps_while), a best-of-N (best_seconds) or a CPU bound on a real clock (best_cpu_seconds, or the process
    tree's, best_tree_cpu_interleaved), an integration test as much as a unit one, or if
    a marked test, or best_cpu_seconds on a scripted clock, may not."""
    pytester.makeconftest('pytest_plugins = ["tests.timing_suite"]')
    pytester.makeini("[pytest]\nmarkers =\n    integration: needs a service\n    loop_timing: times apart\n")
    pytester.makepyfile(test_timers=_TIMER_TESTS)
    recorded = pytester.inline_run("-p", "no:cacheprovider", "-p", "no:asyncio")
    refused = {
        report.nodeid.rsplit("::", 1)[-1]: str(report.longrepr)
        for report in recorded.getreports("pytest_runtest_logreport")
        if report.failed
    }
    expected = {
        "test_an_unmarked_turn_bound": "turn_holds()",
        "test_an_unmarked_hold_bound": "cpu_gaps_while()",
        "test_an_unmarked_fixture_that_times_turns": "turn_holds()",
        "test_an_unmarked_best_of_n": "best_seconds()",
        "test_an_unmarked_cpu_bound": "best_cpu_seconds()",
        "test_an_unmarked_tree_cpu_bound": "best_tree_cpu_interleaved()",
        "test_an_unmarked_integration_cpu_bound": "best_cpu_seconds()",
    }
    assert set(refused) == set(expected), refused
    for test, timer in expected.items():
        assert f"on this host ({timer})" in refused[test], (test, refused[test])
        assert "mark it @pytest.mark.loop_timing" in refused[test], (test, refused[test])
    passed, _, _ = recorded.listoutcomes()
    assert sorted(report.nodeid.rsplit("::", 1)[-1] for report in passed) == [
        "test_a_best_of_n",
        "test_a_cpu_bound",
        "test_a_marked_hold_bound",
        "test_a_marked_turn_bound",
        "test_a_scripted_cpu_clock",
        "test_a_tree_cpu_bound",
    ]


def test_the_timers_gate_is_back_after_the_session(pytester: pytest.Pytester) -> None:
    """Flips if a test's refusal of the timers outlives it: the gate keeps what it had before the inner session."""
    before = TimesApart.refusal
    pytester.makeconftest('pytest_plugins = ["tests.timing_suite"]')
    pytester.makeini("[pytest]\nmarkers =\n    integration: needs a service\n    loop_timing: times apart\n")
    pytester.makepyfile(test_timers=_TIMER_TESTS)
    pytester.runpytest_inprocess("-p", "no:cacheprovider", "-p", "no:asyncio")
    assert TimesApart.refusal is before


_REPO_ROOT = Path(__file__).resolve().parents[2]

#: what each gated helper names itself as when it refuses: ``TimesApart.check("<name>()")``
_GATED = re.compile(r'TimesApart\.check\("(?P<name>\w+)\(\)"\)')


def test_every_gated_helper_is_named_where_a_test_s_suite_is_chosen() -> None:
    """Flips if a helper that refuses an unmarked test (it calls ``TimesApart.check``) is missing from the lists a
    writer reads to choose a test's suite: docs/testing.md's loop_timing sentence and ``TimesApart``'s docstring."""
    testing = _REPO_ROOT / "packages/core/src/threetears/core/testing"
    gated = {match["name"] for source in sorted(testing.rglob("*.py")) for match in _GATED.finditer(source.read_text())}
    assert gated, "no TimesApart.check call was found: the pattern no longer matches the gate's call sites"
    doc = (_REPO_ROOT / "docs/testing.md").read_text()
    docstring = TimesApart.__doc__ or ""
    unnamed = sorted(
        (name, where)
        for name in gated
        for where, text, spelled in (("docs/testing.md", doc, f"`{name}()`"), ("TimesApart", docstring, f"{name}`"))
        if spelled not in text
    )
    assert not unnamed, unnamed


_PARALLEL_TESTS = """
import pytest


@pytest.mark.loop_timing
def test_a_timed_bound():
    pass


def test_an_ordinary_test():
    pass
"""


def _timing_session(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, *args: str) -> pytest.RunResult:
    """a session over one timing test and one ordinary test, with the timing plugin installed, in its own process
    (xdist's workers need one) that imports ``tests`` from this workspace."""
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
    pytester.makeconftest('pytest_plugins = ["tests.timing_suite"]')
    pytester.makeini("[pytest]\nmarkers =\n    loop_timing: times apart\n")
    pytester.makepyfile(test_parallel=_PARALLEL_TESTS)
    return pytester.runpytest_subprocess("-p", "no:cacheprovider", "-p", "no:asyncio", "-rA", *args)


def test_a_parallel_run_leaves_the_timing_tests_out_and_says_how_to_run_them(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a ``-n`` session runs a ``loop_timing`` test beside its other workers (measured against their load,
    it fails where it holds alone), or leaves an ordinary test out, or leaves them out without saying how to run them."""
    result = _timing_session(pytester, monkeypatch, "-n", "2")
    # xdist does not total its workers' deselections, so the left-out test shows as never run
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["*PASSED*test_an_ordinary_test*"])
    result.stdout.fnmatch_lines(["*left out of this parallel run*pytest -m loop_timing -n 0*"])
    result.stdout.no_fnmatch_line("*test_a_timed_bound*PASSED*")


@pytest.mark.parametrize("args", [(), ("-n", "0")], ids=["no -n", "-n 0"])
def test_a_serial_run_keeps_the_timing_tests(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    """Flips if a serial session, the timing suite's own, leaves a ``loop_timing`` test out."""
    result = _timing_session(pytester, monkeypatch, *args)
    result.assert_outcomes(passed=2)
    result.stdout.no_fnmatch_line("*left out of this parallel run*")


_BUDGET_TESTS = """
import time

import pytest

LIMIT_S = 0.25
HANG_S = 5.0


def _timed(work):
    started = time.perf_counter()
    work()
    return time.perf_counter() - started


def test_a_ratio_of_two_timings():
    small = _timed(lambda: None)
    large = _timed(lambda: None)
    assert large < 2 * small


def test_a_ratio_by_division():
    started = time.thread_time()
    arrow = time.thread_time() - started
    started = time.thread_time()
    rows = time.thread_time() - started
    assert arrow < rows / 10


def test_a_ratio_under_a_floor():
    before = [_timed(lambda: None) for _ in range(3)]
    during = [_timed(lambda: None) for _ in range(3)]
    assert max(during) < max(1.0, 5 * max(before))


def test_a_sub_second_budget():
    started = time.monotonic()
    took = time.monotonic() - started
    assert took < 0.5


def test_a_budget_named_by_a_module_constant():
    started = time.monotonic()
    assert time.monotonic() - started < LIMIT_S


def test_a_budget_per_operation():
    started = time.perf_counter()
    per_op = (time.perf_counter() - started) / 50_000
    assert per_op < 2.5e-05


def test_a_budget_in_milliseconds():
    started = time.perf_counter()
    each_ms = (time.perf_counter() - started) * 1000
    assert each_ms < 5.0


class TestInAClass:
    def test_a_budget_in_a_class(self):
        started = time.monotonic()
        assert time.monotonic() - started < 0.1


@pytest.mark.loop_timing
def test_a_marked_ratio():
    small = _timed(lambda: None)
    large = _timed(lambda: None)
    ok = large < 2 * small


@pytest.mark.loop_timing
class TestMarked:
    def test_a_marked_budget_in_a_class(self):
        started = time.monotonic()
        ok = time.monotonic() - started < 0.1


def test_a_seconds_scale_hang_cap():
    started = time.monotonic()
    assert time.monotonic() - started < 2.0
    assert time.monotonic() - started < HANG_S
    assert time.monotonic() - started < 1.0


def test_a_lower_bound():
    started = time.monotonic()
    elapsed = time.monotonic() - started
    ok = elapsed >= 0.4
    also = 0.03 < elapsed


def test_a_poll_loop_deadline():
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        break


def test_a_count_not_a_time():
    calls = [1, 2, 3]
    assert len(calls) < 5
    assert 0.5 < len(calls)
"""

_FLAGGED_BUDGETS = {
    "test_a_ratio_of_two_timings",
    "test_a_ratio_by_division",
    "test_a_ratio_under_a_floor",
    "test_a_sub_second_budget",
    "test_a_budget_named_by_a_module_constant",
    "test_a_budget_per_operation",
    "test_a_budget_in_milliseconds",
    "TestInAClass.test_a_budget_in_a_class",
}


def test_an_unmarked_test_may_not_hold_a_measured_time_under_a_ratio_or_a_sub_second_budget(
    pytester: pytest.Pytester,
) -> None:
    """Flips if an unmarked test that times itself on a bare clock may hold the time under a multiple of another or
    under a budget below a second (in seconds or scaled to milliseconds, a module constant resolved), or if a marked
    test, a seconds-scale hang cap, a lower bound, a poll loop's deadline or a count may not."""
    pytester.makeconftest('pytest_plugins = ["tests.timing_suite"]')
    pytester.makeini("[pytest]\nmarkers =\n    loop_timing: times apart\n")
    pytester.makepyfile(test_budgets=_BUDGET_TESTS)
    recorded = pytester.inline_run("-p", "no:cacheprovider", "-p", "no:asyncio")
    refused = {
        report.nodeid.split("::", 1)[-1].replace("::", "."): str(report.longrepr)
        for report in recorded.getreports("pytest_runtest_logreport")
        if report.failed
    }
    assert set(refused) == _FLAGGED_BUDGETS, refused
    for test, message in refused.items():
        assert "mark it @pytest.mark.loop_timing" in message, (test, message)
    passed, _, _ = recorded.listoutcomes()
    assert sorted(report.nodeid.rsplit("::", 1)[-1] for report in passed) == [
        "test_a_count_not_a_time",
        "test_a_lower_bound",
        "test_a_marked_budget_in_a_class",
        "test_a_marked_ratio",
        "test_a_poll_loop_deadline",
        "test_a_seconds_scale_hang_cap",
    ]


_MORE_BUDGET_TESTS = """
import time

import pytest


class _Fake:
    error_rate = 0.0

    def run(self):
        self.stamped = time.time()
        return self


class _Pod:
    delay = 0.4


def _measured():
    started = time.perf_counter()
    return time.perf_counter() - started


def test_a_quotient_of_two_timings():
    small = _measured()
    large = _measured()
    assert large / small < 2


def test_a_quotient_through_a_name():
    small = _measured()
    large = _measured()
    ratio = large / small
    assert ratio < 3


def test_a_nanosecond_budget():
    started = time.perf_counter_ns()
    elapsed_ns = time.perf_counter_ns() - started
    assert elapsed_ns < 5_000_000


def test_a_millisecond_budget_through_a_derived_name():
    started = time.perf_counter()
    ms = (time.perf_counter() - started) * 1000
    per_op = ms / 50
    assert per_op < 2


def test_a_budget_in_a_local_name():
    budget = 0.05
    started = time.monotonic()
    took = time.monotonic() - started
    assert took < budget


def test_a_budget_on_a_class_attribute():
    started = time.monotonic()
    elapsed = time.monotonic() - started
    assert elapsed < _Pod.delay * 2


def test_a_poll_loop_condition():
    started = time.monotonic()
    while time.monotonic() - started < 0.5:
        break
    if time.monotonic() - started < 0.5:
        pass


def test_a_value_from_a_helper_that_only_stamps_a_clock():
    result = _Fake().run()
    assert result.error_rate < 0.01


def test_a_nanosecond_hang_cap():
    started = time.perf_counter_ns()
    elapsed_ns = time.perf_counter_ns() - started
    assert elapsed_ns < 5_000_000_000


def test_a_hang_cap_in_a_local_name():
    budget = 5.0
    started = time.monotonic()
    took = time.monotonic() - started
    assert took < budget


def test_a_per_operation_hang_cap():
    started = time.monotonic()
    per_op = (time.monotonic() - started) / 50
    assert per_op < 5.0


@pytest.mark.skip(reason="not on this host")
def test_a_skipped_budget():
    started = time.monotonic()
    took = time.monotonic() - started
    assert took < 0.5
"""


def test_the_guard_judges_assertions_on_the_time_a_test_holds_and_the_unit_it_is_in(pytester: pytest.Pytester) -> None:
    """Flips if an unmarked test may hold a quotient of two timings under any bound (directly or through a name), a
    nanosecond or millisecond-derived time under a budget a second makes sub-second, a time under a budget named in the
    test or on a class; or if a poll loop's condition, a name that holds no time (a helper that only stamps a clock), a
    seconds-scale cap in any of those units, or a skipped test is refused."""
    pytester.makeconftest('pytest_plugins = ["tests.timing_suite"]')
    pytester.makeini("[pytest]\nmarkers =\n    loop_timing: times apart\n")
    pytester.makepyfile(test_more=_MORE_BUDGET_TESTS)
    recorded = pytester.inline_run("-p", "no:cacheprovider", "-p", "no:asyncio")
    refused = {
        report.nodeid.rsplit("::", 1)[-1] for report in recorded.getreports("pytest_runtest_logreport") if report.failed
    }
    assert refused == {
        "test_a_quotient_of_two_timings",
        "test_a_quotient_through_a_name",
        "test_a_nanosecond_budget",
        "test_a_millisecond_budget_through_a_derived_name",
        "test_a_budget_in_a_local_name",
        "test_a_budget_on_a_class_attribute",
    }, refused
    passed, skipped, _ = recorded.listoutcomes()
    assert sorted(report.nodeid.rsplit("::", 1)[-1] for report in passed) == [
        "test_a_hang_cap_in_a_local_name",
        "test_a_nanosecond_hang_cap",
        "test_a_per_operation_hang_cap",
        "test_a_poll_loop_condition",
        "test_a_value_from_a_helper_that_only_stamps_a_clock",
    ]
    assert [report.nodeid.rsplit("::", 1)[-1] for report in skipped] == ["test_a_skipped_budget"]


_TIMEOUT_BUDGET_TESTS = """
import asyncio
import time

import pytest

HANG_S = 5.0


async def _nothing():
    return None


def in_virtual_time(test):
    return test


class _VirtualLoop:
    def time(self):
        return 0.0


def test_a_seconds_budget_under_its_own_wait_for():
    began = time.monotonic()
    asyncio.run(asyncio.wait_for(_nothing(), timeout=HANG_S))
    took = time.monotonic() - began
    assert took < 2.0


def test_a_seconds_budget_under_its_own_wait_for_by_position():
    began = time.perf_counter()
    asyncio.run(asyncio.wait_for(_nothing(), 10))
    assert time.perf_counter() - began < 5


async def test_a_seconds_budget_under_its_own_asyncio_timeout():
    began = time.monotonic()
    async with asyncio.timeout(10):
        await _nothing()
    assert time.monotonic() - began < 5


@in_virtual_time
def test_a_wall_clock_budget_in_virtual_time():
    began = time.monotonic()
    assert time.monotonic() - began < 0.5


def test_a_hang_cap_over_the_code_s_own_timeout():
    began = time.monotonic()
    asyncio.run(asyncio.wait_for(_nothing(), timeout=0.2))
    took = time.monotonic() - began
    assert took < 2.0


def test_a_hang_cap_with_a_timeout_before_the_timed_span():
    asyncio.run(asyncio.wait_for(_nothing(), timeout=HANG_S))
    began = time.monotonic()
    took = time.monotonic() - began
    assert took < 2.0


def test_a_hang_cap_on_a_later_span_of_a_reused_name():
    began = time.monotonic()
    asyncio.run(asyncio.wait_for(_nothing(), timeout=HANG_S))
    began = time.monotonic()
    took = time.monotonic() - began
    assert took < 2.0


@pytest.mark.loop_timing
def test_a_marked_seconds_budget_under_its_own_wait_for():
    began = time.monotonic()
    asyncio.run(asyncio.wait_for(_nothing(), timeout=HANG_S))
    assert time.monotonic() - began < 2.0


@in_virtual_time
def test_a_loop_clock_budget_in_virtual_time():
    loop = _VirtualLoop()
    began = loop.time()
    asyncio.run(asyncio.wait_for(_nothing(), timeout=600))
    held_for = loop.time() - began
    assert held_for < 0.5
    assert held_for <= 71
"""


def test_the_guard_refuses_a_seconds_budget_tighter_than_the_timeout_on_the_work_it_timed(
    pytester: pytest.Pytester,
) -> None:
    """Flips if an unmarked test may hold a measured time under a seconds-scale bound smaller than a timeout it set on
    the very work it timed (``asyncio.wait_for``'s ``timeout=`` or second argument, ``asyncio.timeout``): the timeout
    already catches a hang, so the bound only says how fast the work was (2026-12-17: ``took < 2.0`` inside a
    ``wait_for(..., timeout=5.0)`` took 2.72 s on brooks-5950x beside a 44 s test, ~1.3 s alone), or a wall clock read
    in a virtual-time test may go unjudged; or if a cap over the code's own timeout, a timeout outside the timed span
    (a reused start name included), a marked test or a loop clock under ``in_virtual_time`` is refused."""
    pytester.makeconftest('pytest_plugins = ["tests.timing_suite"]')
    pytester.makeini("[pytest]\nmarkers =\n    loop_timing: times apart\n")
    pytester.makepyfile(test_timeouts=_TIMEOUT_BUDGET_TESTS)
    recorded = pytester.inline_run("-p", "no:cacheprovider", "-p", "no:asyncio")
    refused = {
        report.nodeid.rsplit("::", 1)[-1]: str(report.longrepr)
        for report in recorded.getreports("pytest_runtest_logreport")
        if report.failed
    }
    assert set(refused) == {
        "test_a_seconds_budget_under_its_own_wait_for",
        "test_a_seconds_budget_under_its_own_wait_for_by_position",
        "test_a_seconds_budget_under_its_own_asyncio_timeout",
        "test_a_wall_clock_budget_in_virtual_time",
    }, refused
    for test, message in refused.items():
        assert "mark it @pytest.mark.loop_timing" in message, (test, message)
    assert (
        "tighter than the timeout set on the work it timed" in refused["test_a_seconds_budget_under_its_own_wait_for"]
    )
    passed, _, _ = recorded.listoutcomes()
    assert sorted(report.nodeid.rsplit("::", 1)[-1] for report in passed) == [
        "test_a_hang_cap_on_a_later_span_of_a_reused_name",
        "test_a_hang_cap_over_the_code_s_own_timeout",
        "test_a_hang_cap_with_a_timeout_before_the_timed_span",
        "test_a_loop_clock_budget_in_virtual_time",
        "test_a_marked_seconds_budget_under_its_own_wait_for",
    ]
