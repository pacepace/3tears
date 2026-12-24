"""What an aspect is decided on: the readings that may be called better or worse, settled by what the campaign declared
and what the aspect grades, never by how a figure came out.

Every further reading makes each one harder to call, so a campaign decides on few and says which (owner rulings,
2026-12-24). :func:`what_decides` is the one owner; :mod:`~threetears.evals.analysis.bundle.comparisons` builds the
family and the labels from it:

- **Primary readings declared before the first result:** those alone.
- **Primary readings not declared before it:** every reading they could have been picked from, corrected together. Read
  alone, the best of fourteen readings nothing moved is called about a third of the time.
- **None declared:** the aspect's pass rate, and the readings on each axis but quality its question names (cost,
  latency, reliability). An unscoped question names none, so its pass rate alone decides it.
- **None declared, and nothing the aspect grades can fail a trial,** so there is no pass rate: every reading its
  question asks about.
- **No question asked:** the pass rate, which reads as a lead; with no pass rate, nothing.

Every other reading is a lead: its gap, its own luck and its own range are shown, and it is called nothing.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Literal, NamedTuple

from threetears.evals.analysis.aspects import AspectDeclaration
from threetears.evals.analysis.bundle.schema import ComparisonReading, late_criteria, question_axes
from threetears.evals.kernel.declaration import JUDGED_MERIT_AXIS, PASS_RATE_READING, family_measure
from threetears.evals.kernel.metrics import MeritAxis, MetricDescriptor, goal_check_of

__all__ = ["Deciding", "what_decides"]

#: How a sentence names each axis a question may add to its pass rate.
_AXIS_WORDS: dict[MeritAxis, str] = {"cost": "cost", "latency": "speed", "reliability": "reliability"}


class Deciding(NamedTuple):
    """What one aspect is decided on (:func:`what_decides`).

    :ivar by: Which rule settled it: ``declared`` primary readings, ones declared ``late``, the ``pass_rate``, every
        reading ``asked`` about, or ``nothing``.
    :ivar asked: Whether a question asks the aspect.
    :ivar primaries: The primary readings its design declares, in declared order.
    :ivar axes: The axes whose readings decide beside the pass rate, where the pass rate does.
    """

    by: Literal["declared", "late", "pass_rate", "asked", "nothing"]
    asked: bool
    primaries: tuple[str, ...] = ()
    axes: tuple[MeritAxis, ...] = ()

    def primary(self, reading: tuple[ComparisonReading, str], *, whole_pass: bool) -> set[str]:
        """The declared primary readings ``reading`` is, as the design names them, empty where it is none: the overall pass
        rate, or the one check a pass is made of (``whole_pass``), by
        :data:`~threetears.evals.kernel.declaration.PASS_RATE_READING`; a goal-state check by its verbatim text or the name
        the bundle reads its rate under; any other by its name. One contrast is two of them where a design names both the
        pass rate and the one check it is."""
        kind, name = reading
        named = {PASS_RATE_READING} if kind == "trial" or whole_pass else set()
        if kind != "trial":
            named.add(name)
        if kind == "measure" and (check := goal_check_of(name)) is not None:
            named.add(check)
        return named & set(self.primaries)

    def holds(
        self,
        reading: tuple[ComparisonReading, str],
        catalog: Mapping[str, MetricDescriptor],
        *,
        whole_pass: bool = False,
    ) -> bool:
        """Whether ``reading`` decides the aspect; ``whole_pass`` where it is the one check a pass is made of, which is
        the pass rate under its own name."""
        if self.by in ("asked", "late"):
            return True
        if self.by == "nothing":
            return False
        if self.by == "declared":
            return bool(self.primary(reading, whole_pass=whole_pass))
        kind, name = reading
        if kind == "trial" or whole_pass:
            return True
        return (
            bool(self.axes) and kind == "measure" and name in catalog and family_measure(name, catalog[name], self.axes)
        )

    def missing(self, carried: Collection[str]) -> str:
        """Which declared primary readings no contrast carried (``carried`` names those some did), as the disclosure of a
        family of them closes; empty where every one was, and where every reading decides."""
        absent = [name for name in self.primaries if name not in carried] if self.by == "declared" else []
        if not absent:
            return ""
        one = len(absent) == 1
        return (
            f" {', '.join(absent)} {'was' if one else 'were'} declared primary and no contrast carried "
            f"{'it' if one else 'them'}, so the question is decided without {'it' if one else 'them'}."
        )

    @property
    def sentence(self) -> str:
        """What the aspect is decided on, as its family's disclosure opens."""
        beside = "every other reading is a lead, which keeps its own figures and decides nothing"
        listed = ", ".join(self.primaries)
        if self.by == "declared":
            return f"The question is decided on the primary readings its design declared ({listed}) alone; {beside}."
        if self.by == "late":
            return (
                f"Its primary readings ({listed}) were not declared before its first result, so the question is decided "
                "on every reading they could have been picked from, corrected together."
            )
        if self.by == "asked":
            return (
                "Nothing this aspect grades can fail a trial, so it has no pass rate, and its question is decided on "
                "every reading it asks about."
            )
        if self.by == "nothing":
            return (
                "This campaign asks no question of this aspect, and nothing it grades can fail a trial, so nothing "
                "here is decided: every reading is a lead."
            )
        if not self.asked:
            return (
                "This campaign asks no question of this aspect, so what it finds is a lead: its pass rate is read as "
                "one, and every other reading keeps its own figures and is called nothing."
            )
        named = [_AXIS_WORDS[axis] for axis in self.axes]
        also = f", with its readings on {_listed(named)}, which the question asks about" if named else ""
        return f"No reading was declared to decide this question, so its pass rate decides it{also}; {beside}."


def _listed(words: Sequence[str]) -> str:
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


def what_decides(declared: AspectDeclaration | None, *, rated: bool, first_result_at: str | None) -> Deciding:
    """What an aspect of a campaign is decided on (the module's rules). A quick comparison is decided on its first
    grader and is not read here.

    :param declared: What the campaign declared, as the aspect reads it; None when it declared no design.
    :param rated: Whether anything the aspect grades can fail a trial, so it has a pass rate
        (:func:`~threetears.evals.analysis.bundle.trials.holds_a_check`): a fact about what was declared.
    :param first_result_at: The aspect's first stored result's time, which a primary reading is late after.
    :return: What it is decided on.
    :raises ValueError: ``first_result_at`` is not an ISO-8601 time with an offset.
    """
    axes = question_axes(declared)
    if axes is None or declared is None:
        return Deciding("pass_rate" if rated else "nothing", asked=False)
    if primaries := tuple(declared.design.primary_readings):
        late = any(one.criterion == "primary_reading" for one in late_criteria(declared, first_result_at))
        return Deciding("late" if late else "declared", asked=True, primaries=primaries)
    if not rated:
        return Deciding("asked", asked=True)
    return Deciding("pass_rate", asked=True, axes=tuple(axis for axis in axes if axis != JUDGED_MERIT_AXIS))
