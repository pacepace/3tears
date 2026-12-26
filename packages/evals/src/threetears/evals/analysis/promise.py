"""What "shown" promises over a whole campaign, read off its aspects: how often it would call anything at all if its
versions behaved alike, and whether anything besides the versions may have changed between their runs.

One reader, so the written page and the pages code writes print one limit, and one decision of whether it is shown to hold
(:func:`promise_unshown`), so no page states a limit another says is not shown.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Literal, NamedTuple

from threetears.evals.analysis.bundle.deciding import chosen_after_results
from threetears.evals.analysis.bundle.schema import AnalysisContextBundle
from threetears.evals.analysis.caveats import UnkeptPlan, plan_unshown
from threetears.evals.analysis.comparison_luck import decided_family
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA

if TYPE_CHECKING:
    from threetears.evals.analysis.significance import SeparationTest

__all__ = ["is_whole_campaign", "promise", "promise_unshown"]


class _Promise(NamedTuple):
    """What a campaign's calls promise.

    :ivar at_most: How often it would call any difference if its versions behaved alike, at most; None where nothing decides
        it, and where that is not known (``unknown``).
    :ivar unknown: Why it is not known: the reads before this one are not all counted, when some comparison was added is not
        recorded, a test was never measured over so many reads, or what is compared was chosen once the results could be seen
        (``chosen``). None where it is known, and where nothing decides it.
    :ivar apart: Whether some version ran at another time than the one it is read against, with no version run twice to
        check that nothing else changed.
    """

    at_most: float | None
    unknown: Literal["uncounted", "untimed", "sized", "chosen"] | None
    apart: bool


def _deciding_tests(aspect: AnalysisContextBundle) -> set[SeparationTest | Literal["direction"]]:
    """The tests that call what one aspect is decided on: a campaign's one family, or every comparison of a quick one. A lead
    calls nothing, so a cost read beside the pass rate, by a test never measured over a plan's looks, leaves the promise as it
    is."""
    family = decided_family(aspect)
    families = aspect.multiple_comparisons.families if family is None else [family]
    read = {one.basis for held in families for one in held.comparisons if one.held_back != "late"}
    # Two versions read against each other are in no family: each pair is a pass rate's.
    return {test for test in read if test is not None and test != "identical"} or {"sign_flip"}


def promise_unshown(aspect: AnalysisContextBundle) -> UnkeptPlan | None:
    """Why the looks one aspect had leave it not shown that its calls keep the level the campaign is read at
    (:func:`~threetears.evals.analysis.caveats.plan_unshown`), on the tests that call what it is decided on.
    An aspect past its plan is no reason: it calls nothing, so it adds no chance of a wrong call.

    :param aspect: The aspect's evidence.
    :return: Why; None where they are shown to.
    """
    versions = aspect.versions_counted
    untimed = versions is not None and versions.untimed
    unshown = plan_unshown(aspect.reading_scope.looks, _deciding_tests(aspect), untimed=untimed)
    # prose-canary: allow — UnkeptPlan.why is a Literal code decides (past among them), never prose
    return None if unshown is None or unshown.why == "past" else unshown


def is_whole_campaign(aspect: AnalysisContextBundle) -> bool:
    """Whether every comparison an aspect's campaign is decided on is this aspect's own, so that its evidence alone says what
    the campaign's calls promise. Beside other aspects it cannot: one of them may have been chosen after its results.

    :param aspect: The aspect's evidence, read without the campaign's others.
    :return: Whether they are, on what the aspect records: its comparisons, and the versions the campaign counts here.
    """
    family = decided_family(aspect)
    if family is None:
        return True
    readings = {(one.reading, one.name) for one in family.comparisons}
    counted = 0 if aspect.versions_counted is None else aspect.versions_counted.counted or 0
    return family.family_size <= max(len(family.comparisons), counted * len(readings))


def promise(aspects: Sequence[AnalysisContextBundle], *, pairs: bool = False) -> _Promise:
    """What a campaign's calls promise, over every aspect of it.

    :param aspects: Its aspects' evidence.
    :param pairs: Whether it is decided on its versions read against each other, two by two, with no control.
    :return: The promise.
    """
    counted = [one.versions_counted for one in aspects if one.versions_counted is not None]
    apart = any(one.ran_apart for one in counted) and not any(one.checks for one in aspects)
    decided = [one for one in aspects if pairs or decided_family(one) is not None]
    if not decided:
        return _Promise(None, None, apart)
    whys = [unshown.why for one in decided if (unshown := promise_unshown(one)) is not None]
    # What one aspect's own looks leave open says more than that the times are not recorded, which is the campaign's.
    why = next((one for one in whys if one != "untimed"), whys[0] if whys else None)
    if why is not None and why != "past":
        return _Promise(None, why, apart)
    if any(chosen_after_results(one.reading_scope.late_criteria) for one in decided):
        return _Promise(None, "chosen", apart)
    more = next((one.called_at_most for one in counted if one.called_at_most is not None), None)
    return _Promise(more if more is not None else SIGNIFICANCE_ALPHA, None, apart)
