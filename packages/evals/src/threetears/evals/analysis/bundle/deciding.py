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
- **No question asked:** the pass rate; with no pass rate, nothing.

Every other reading is a lead: its gap, its own luck and its own range are shown, and it is called nothing.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Literal, NamedTuple

from threetears.evals.analysis.aspects import AspectDeclaration
from threetears.evals.analysis.bundle.schema import (
    TRIAL_PASS_NAME,
    AnalysisContextBundle,
    ComparisonReading,
    CriterionKind,
    LateCriterion,
    asks_a_question,
    late_criteria,
    question_axes,
)
from threetears.evals.analysis.bundle.trials import holds_a_check, reads_a_rate
from threetears.evals.kernel.declaration import JUDGED_MERIT_AXIS, PASS_RATE_READING, family_measure
from threetears.evals.kernel.metrics import MeritAxis, MetricDescriptor, goal_check_of

__all__ = [
    "UNASKED_QUICK_SENTENCE",
    "DecidedOn",
    "chosen_after_results",
    "decides_a_choice",
    "unasked_disclosure",
    "what_decides",
]

#: How a sentence names each axis a question may add to its pass rate.
_AXIS_WORDS: dict[MeritAxis, str] = {"cost": "cost", "latency": "speed", "reliability": "reliability"}

#: What settles which comparisons are read, beside a primary reading: one of those set late is corrected for every reading
#: it could have been picked from, and one of these for nothing.
_CHOOSES_WHAT_IS_READ: frozenset[CriterionKind] = frozenset({"aspect", "control", "pass_rule"})


class DecidedOn(NamedTuple):
    """What one aspect is decided on (:func:`what_decides`).

    :ivar by: Which rule settled it: ``declared`` primary readings, ones declared ``late``, the ``pass_rate``, every
        reading ``asked`` about, or ``nothing``.
    :ivar asked: Whether a question asks the aspect.
    :ivar primaries: The primary readings its design declares, in declared order.
    :ivar axes: The axes but quality its question names, whose readings decide beside the pass rate where the pass rate does.
    :ivar after_results: Whether what it reads was chosen after its results (:func:`chosen_after_results`).
    :ivar rated: Whether it has a pass rate, which is what versions with no control among them are compared on.
    """

    by: Literal["declared", "late", "pass_rate", "asked", "nothing"]
    asked: bool
    primaries: tuple[str, ...] = ()
    axes: tuple[MeritAxis, ...] = ()
    after_results: bool = False
    rated: bool = True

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

    @property
    def foreseen(self) -> int:
        """How many readings its declaration says decide it, where it holds no comparison to count them by: each declared
        primary, or the pass rate and one on each axis asked about beside it, whichever is more where they were declared
        late; one where it says nothing."""
        return len(self.primaries) if self.by == "declared" else max(len(self.primaries), 1 + len(self.axes))

    def uncarried(self, carried: Collection[str]) -> list[str]:
        """The declared primary readings no contrast carried, where they alone decide it."""
        return [name for name in self.primaries if name not in carried] if self.by == "declared" else []

    def missing(self, carried: Collection[str]) -> str:
        """Which declared primary readings no contrast carried (``carried`` names those some did), as the disclosure of a
        family of them closes; empty where every one was, and where every reading decides."""
        absent = self.uncarried(carried)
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
                "This campaign asks no question of this aspect, so its pass rate decides it. Every other reading is a "
                "lead."
            )
        named = [_AXIS_WORDS[axis] for axis in self.axes]
        also = f", with its readings on {_listed(named)}, which the question asks about" if named else ""
        return f"No reading was declared to decide this question, so its pass rate decides it{also}; {beside}."


#: What decides a quick comparison that asks no question, as its family's disclosure opens too.
UNASKED_QUICK_SENTENCE = "This comparison asks no question, so every reading decides it, all corrected together."

#: What an aspect that is asked nothing is told of its declaration: it declared no design, or its campaign's question is
#: about axes it does not measure.
_NO_DESIGN = "It declares no design, so the one its comparisons read was inferred from the runs."
_NO_AXIS = "The campaign's question names no axis this aspect measures."


def unasked_disclosure(declared: AspectDeclaration | None, deciding: DecidedOn | None) -> str | None:
    """What decides an aspect its campaign asks no question of, and why nothing is asked of it where that is no plain
    choice.

    :param declared: What the campaign declared, as the aspect reads it; None when it declared no design.
    :param deciding: What the aspect is decided on (:func:`what_decides`); None on a quick comparison.
    :return: The disclosure; None where a question is asked.
    """
    if asks_a_question(declared):
        return None
    said = [UNASKED_QUICK_SENTENCE if deciding is None else deciding.sentence]
    if declared is None:
        said.append(_NO_DESIGN)
    elif declared.question.strip():
        said.append(_NO_AXIS)
    return " ".join(said)


def _listed(words: Sequence[str]) -> str:
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


def chosen_after_results(late: Iterable[LateCriterion]) -> bool:
    """Whether ``late`` holds a choice of which comparisons to read that nothing corrects for: the question, its control or
    what a pass is made of, set once the results could be seen. The rate of false calls a campaign states does not
    cover it.

    :param late: The criteria set after the first result (:func:`~threetears.evals.analysis.bundle.schema.late_criteria`).
    :return: Whether one of them is such a choice.
    """
    return any(one.criterion in _CHOOSES_WHAT_IS_READ for one in late)


def what_decides(declared: AspectDeclaration | None, *, rated: bool, first_result_at: str | None) -> DecidedOn:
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
    late = late_criteria(declared, first_result_at)
    after = chosen_after_results(late)
    beside = tuple(axis for axis in axes or () if axis != JUDGED_MERIT_AXIS)
    if axes is None or declared is None:
        return DecidedOn("pass_rate" if rated else "nothing", asked=False, after_results=after, rated=rated)
    if primaries := tuple(declared.design.primary_readings):
        picked_late = any(one.criterion == "primary_reading" for one in late)
        by: Literal["declared", "late"] = "late" if picked_late else "declared"
        return DecidedOn(by, asked=True, primaries=primaries, axes=beside, after_results=after, rated=rated)
    # Before its first result an aspect may grade nothing yet known to fail a trial, and still count what it asks about.
    return DecidedOn("pass_rate" if rated else "asked", asked=True, axes=beside, after_results=after, rated=rated)


def decides_a_choice(bundle: AnalysisContextBundle) -> bool:
    """Whether the pass rate a choice's pairs are compared on decides the aspect, so each pair counts. With no control the
    bundle holds no family, so it is read off the declaration the family would be built from; a primary reading naming
    the one check the design makes a pass of names the pass rate. One with no result yet counts, unless its design
    declares other readings primary; one whose every trial passes whatever it answers tells no arm ahead, and does not.

    :param bundle: The aspect's evidence.
    :return: Whether it does.
    """
    if bundle.scoreboard and not reads_a_rate(bundle):
        return False
    deciding = what_decides(bundle.declared, rated=holds_a_check(bundle), first_result_at=bundle.first_result_at)
    if deciding.holds(("trial", TRIAL_PASS_NAME), bundle.measure_catalog):
        return True
    if not bundle.scoreboard and not deciding.primaries:
        return True
    checks = bundle.declared.design.pass_checks if bundle.declared is not None else []
    return len(checks) == 1 and checks[0] in deciding.primaries
