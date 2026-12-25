"""What "shown" promises over a whole campaign, read off its aspects: how often it would call anything at all if its
versions behaved alike, and whether anything besides the versions may have changed between their runs.

One reader, so the written page and the pages code writes print one limit.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, NamedTuple

from threetears.evals.analysis.bundle.schema import AnalysisContextBundle
from threetears.evals.analysis.caveats import unkept_plan
from threetears.evals.analysis.comparison_luck import decided_family
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA

__all__ = ["Promise", "promise"]


class Promise(NamedTuple):
    """What a campaign's calls promise.

    :ivar at_most: How often it would call any difference if its versions behaved alike, at most; None where nothing decides
        it, and where that is not known (``unknown``).
    :ivar unknown: Why it is not known: the reads before this one are not all counted, when some comparison was added is not
        recorded, or a test was never measured over so many reads. None where it is, and where nothing decides it.
    :ivar apart: Whether some version ran at another time than the one it is read against, with no version run twice to
        check that nothing else changed.
    """

    at_most: float | None
    unknown: Literal["uncounted", "untimed", "sized"] | None
    apart: bool


def promise(aspects: Sequence[AnalysisContextBundle], *, pairs: bool = False) -> Promise:
    """What a campaign's calls promise, over every aspect of it.

    :param aspects: Its aspects' evidence.
    :param pairs: Whether it is decided on its versions read against each other, two by two, with no control.
    :return: The promise.
    """
    counted = [one.versions_counted for one in aspects if one.versions_counted is not None]
    apart = any(one.ran_apart for one in counted) and not any(one.checks for one in aspects)
    decided = [one for one in aspects if pairs or decided_family(one) is not None]
    if not decided:
        return Promise(None, None, apart)
    for one in decided:
        looks = one.reading_scope.looks
        # A count nobody recorded is no sign that anyone read it twice, unless a plan has to be kept to.
        if looks is None or (looks.taken is None and (looks.planned or 1) < 2):
            continue
        unkept = unkept_plan(looks)
        # Past its plan an aspect calls nothing, so it adds no chance of a wrong call.
        # prose-canary: allow — UnkeptPlan.why is a Literal code decides (past among them), never prose
        if unkept is not None and unkept.why != "past":
            return Promise(None, unkept.why, apart)
    if any(one.untimed for one in counted):
        return Promise(None, "untimed", apart)
    more = next((one.called_at_most for one in counted if one.called_at_most is not None), None)
    return Promise(more if more is not None else SIGNIFICANCE_ALPHA, None, apart)
