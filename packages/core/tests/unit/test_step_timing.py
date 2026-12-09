"""One piece of work's steps, timed on one clock and read as one line of fields (``threetears.core.step_timing``).

What is pinned: every named step is on the line once, in order, 0.0 when it did not run; ``total_s`` runs from the
timing's start (a request's arrival, when given); ``other_s`` is the rest; and a site timing through the open timings
adds only to those that name its step, so a timing at one level never takes another level's steps.
"""

from __future__ import annotations

import pytest

from threetears.core import step_timing
from threetears.core.step_timing import StepTimings, since, spent, timing_steps


class _Clock:
    """a clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    moved = _Clock()
    monkeypatch.setattr(step_timing, "clock", moved)
    return moved


def test_every_named_step_is_on_the_line_once_with_the_rest_and_the_whole(clock: _Clock) -> None:
    """Flips if a step that did not run is left off the line, a step is named twice, or ``other_s`` and ``total_s``
    do not close the line on the timing's start."""
    timing = StepTimings.start("wait", "work", "end", began=99.0)
    with timing.step("wait"):
        clock.now += 0.5
    began = clock.now
    clock.now += 2.0
    timing.since("work", began)
    clock.now += 0.25

    fields = timing.fields()

    assert list(fields) == ["wait_s", "work_s", "end_s", "other_s", "total_s"]
    assert fields == {"wait_s": 0.5, "work_s": 2.0, "end_s": 0.0, "other_s": 1.25, "total_s": 3.75}


def test_a_step_timed_through_the_open_timings_reaches_only_those_that_name_it(clock: _Clock) -> None:
    """Flips if a step timed deep in the work (handed no timing) is lost, or lands on a timing that does not name it:
    a caller's timing around a callee's would then count the callee's steps twice over its own."""
    with timing_steps("outer_step", "shared") as outer, timing_steps("inner_step", "shared") as inner:
        with spent("inner_step"):
            clock.now += 1.0
        with spent("shared"):
            clock.now += 0.5
        began = clock.now
        clock.now += 0.25
        since("outer_step", began)

    assert inner.seconds == {"inner_step": 1.0, "shared": 0.5}
    assert outer.seconds == {"shared": 0.5, "outer_step": 0.25}
    # closed: nothing is kept outside an open timing
    with spent("shared"):
        clock.now += 9.0
    assert outer.seconds["shared"] == 0.5


def test_a_step_that_raises_is_still_timed(clock: _Clock) -> None:
    """Flips if a step's time is lost when it raises: a failed request's line must still say where its time went."""
    timing = StepTimings.start("work")
    with pytest.raises(RuntimeError), timing.step("work"):
        clock.now += 0.75
        raise RuntimeError("stopped")
    assert timing.fields()["work_s"] == 0.75
