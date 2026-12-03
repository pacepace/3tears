"""a test that starts the host's idle loop (a real HostTicker) without ``loop_timing`` fails at once, saying to mark it,
an integration test as much as a unit one; a marked test and a test that scripts the host are left alone
(tests/timing_suite.py). So does one that bounds its own time on the host's clock: ``turn_holds()``, ``best_seconds()``,
``best_cpu_seconds()`` and ``best_tree_cpu_interleaved()`` on a real clock, ``cpu_gaps_while()`` (``TimesApart``)."""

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
