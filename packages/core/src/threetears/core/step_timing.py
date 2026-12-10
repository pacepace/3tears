"""Where one piece of work's time went, step by step: one clock, one naming, one line of fields.

The export path's L3 load (the hub's ``l3.load_files``, 3tears' ``SchemaBackedCollection.load_files``, a consumer's
table load) was the largest loss against a plain COPY, and none of its steps were timed, so its parts could only be
guessed from timestamps (reports ``diagnosis-lsf-write-steps-2026-12-09.md`` section 5). Each such place names its
steps up front and times them here, so every repo's step lines read alike:

- every step a float of seconds, logged as ``<step>_s`` rounded to 4 places (the hub's ``L3 operation timing``
  naming), each named step present on every line, 0.0 when it did not run;
- ``total_s``: from the timing's start (a request's arrival, when given) to when its fields are read;
- ``other_s``: ``total_s`` less every step's seconds, never below 0: the time no step names.

Steps are meant to be the work's own path, one after another, so their sum is within ``total_s``; work running beside
it (a file fetched ahead) is timed by the caller apart and logged under its own names, never added as a step.

Two ways to add time: on the timing itself (:meth:`StepTimings.step`, :meth:`StepTimings.since`), or, for a site deep
in the work that is handed no timing, through every timing open in the task (:func:`timing_steps`, then
:func:`spent` / :func:`since`), each adding only to the timings that name the step, so a timing at one level never
takes another level's steps. Outside an open timing nothing is kept.

Costs: a few clock reads a step and one small map rebuilt whole as a step ends (a handful of names), nothing that
grows with rows. Timings only: the work runs exactly as before.

Stdlib only, like :mod:`threetears.core.request_timing`, so any package (the hub's broker, a consumer's pod) imports
it without the L3 backends.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

__all__ = [
    "ROUND_PLACES",
    "StepTimings",
    "clock",
    "since",
    "spent",
    "timing_steps",
]

#: the clock every step is read on: the one the NATS client dates a message's receipt on
#: (``IncomingMessage.monotonic_received``), so a request's timing may start at its arrival
clock: Callable[[], float] = time.monotonic

#: the places each step's seconds are logged to, as the hub's ``L3 operation timing`` line rounds them
ROUND_PLACES: Final = 4

#: every timing open in this task, innermost last (:func:`timing_steps`)
_OPEN: ContextVar[tuple[StepTimings, ...]] = ContextVar("step_timings", default=())


@dataclass
class StepTimings:
    """one piece of work's steps, each a sum of seconds.

    :ivar names: the steps it times, in the order its line names them
    :ivar began: when the work began, on :data:`clock`
    :ivar seconds: step -> seconds so far; a small read-only map rebuilt whole as a step ends
    """

    names: tuple[str, ...]
    began: float
    seconds: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))

    @classmethod
    def start(cls, *names: str, began: float | None = None) -> StepTimings:
        """a timing of the steps ``names``, begun at ``began`` or now.

        :param names: the steps, in the order its line names them
        :ptype names: str
        :param began: when the work began, on :data:`clock` (a request's arrival); None for now
        :ptype began: float | None
        :return: the timing
        :rtype: StepTimings
        """
        return cls(names=names, began=clock() if began is None else began)

    def add(self, step: str, seconds: float) -> None:
        """add ``seconds`` to ``step`` (a step not named up front is added to the line after those that are).

        :param step: the step
        :ptype step: str
        :param seconds: the time, never below 0 counted
        :ptype seconds: float
        :return: nothing
        :rtype: None
        """
        self.seconds = MappingProxyType({**self.seconds, step: self.seconds.get(step, 0.0) + max(seconds, 0.0)})

    def since(self, step: str, began: float) -> float:
        """add the time since ``began`` to ``step``.

        :param step: the step
        :ptype step: str
        :param began: when it began, on :data:`clock`
        :ptype began: float
        :return: now, on :data:`clock`: where the next step begins
        :rtype: float
        """
        now = clock()
        self.add(step, now - began)
        return now

    @contextmanager
    def step(self, step: str) -> Iterator[None]:
        """time the block into ``step``, however it ends.

        :param step: the step
        :ptype step: str
        :return: the block's context
        :rtype: Iterator[None]
        """
        began = clock()
        try:
            yield
        finally:
            self.since(step, began)

    def fields(self) -> dict[str, float]:
        """the line's fields: each step's ``<step>_s``, then ``other_s`` and ``total_s``.

        :return: name -> seconds, rounded to :data:`ROUND_PLACES`
        :rtype: dict[str, float]
        """
        total = max(clock() - self.began, 0.0)
        named = (*self.names, *(step for step in self.seconds if step not in self.names))
        steps = {f"{step}_s": round(self.seconds.get(step, 0.0), ROUND_PLACES) for step in named}
        steps["other_s"] = round(max(total - sum(self.seconds.values()), 0.0), ROUND_PLACES)
        steps["total_s"] = round(total, ROUND_PLACES)
        return steps


@contextmanager
def timing_steps(*names: str, began: float | None = None) -> Iterator[StepTimings]:
    """open a timing of the steps ``names`` in this task until the block ends, so :func:`spent` and :func:`since`
    deeper in the work add to it (a timing inside another: each takes the steps it names).

    :param names: the steps, in the order its line names them
    :ptype names: str
    :param began: when the work began, on :data:`clock`; None for now
    :ptype began: float | None
    :return: the timing
    :rtype: Iterator[StepTimings]
    """
    timing = StepTimings.start(*names, began=began)
    token = _OPEN.set((*_OPEN.get(), timing))
    try:
        yield timing
    finally:
        _OPEN.reset(token)


def since(step: str, began: float) -> float:
    """add the time since ``began`` to ``step`` of every timing open in this task that names it.

    :param step: the step
    :ptype step: str
    :param began: when it began, on :data:`clock`
    :ptype began: float
    :return: now, on :data:`clock`: where the next step begins
    :rtype: float
    """
    now = clock()
    for timing in _OPEN.get():
        if step in timing.names:
            timing.add(step, now - began)
    return now


@contextmanager
def spent(step: str) -> Iterator[None]:
    """time the block into ``step`` of every timing open in this task that names it, however it ends; nothing
    outside one.

    :param step: the step
    :ptype step: str
    :return: the block's context
    :rtype: Iterator[None]
    """
    began = clock()
    try:
        yield
    finally:
        since(step, began)
