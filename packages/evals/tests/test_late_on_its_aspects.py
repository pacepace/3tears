"""A criterion set late names the aspects it is late on, and no surface calls it late on another.

Each aspect's results came at their own time, so one criterion can follow one aspect's first result and precede
another's. A page that says only "the control was set late" says it of every aspect it reports.
"""

from __future__ import annotations

from packages.evals.tests.campaign_bundle_support import campaign_bundle
from packages.evals.tests.run_facts_support import CASES, aspect_bundle, result_of, run_of
from threetears.evals.analysis.analyst.facts import campaign_overview, caveats_list
from threetears.evals.analysis.analyst.snapshot import analyst_input
from threetears.evals.analysis.bundle.schema import LateCriterion
from threetears.evals.analysis.caveats import late_on
from threetears.evals.analysis.report_input import ReportInput

_LATE = LateCriterion(criterion="control", set_at="2026-10-02T00:00:00+00:00")


#: The two aspects of the campaign.
_FIRST, _SECOND = "first", "second"


def _late_on(*labels: str) -> ReportInput:
    """A campaign of two aspects whose control was set late on ``labels`` alone."""
    trials = [(run, [result_of(run, index) for index in range(CASES)]) for run in (run_of("base"), run_of("fast"))]
    _, bundle, _ = aspect_bundle(trials)
    aspects = [
        bundle.model_copy(
            update={
                "aspect": label,
                "reading_scope": bundle.reading_scope.model_copy(
                    update={"late_criteria": [_LATE] if label in labels else []}
                ),
            }
        )
        for label in (_FIRST, _SECOND)
    ]
    return analyst_input(campaign_bundle(*aspects))


def test_a_criterion_late_on_one_aspect_names_it_everywhere_it_is_read() -> None:
    held = _late_on(_SECOND)
    (late,) = held.caveats.late_criteria
    assert late.aspects == [_SECOND] == late_on(held, late)
    (entry,) = [caveat for caveat in held.caveat_list or [] if caveat.id == "late:control"]
    assert entry.readings == [f"{_SECOND}/passed"]
    (row,) = campaign_overview(held, "snapshot").late_criteria
    assert row.aspects == [_SECOND]
    (caveat,) = [caveat for caveat in caveats_list(held).caveats if caveat.id == "late:control"]
    assert caveat.touches_aspects == [_SECOND]
    assert caveat.says == f"the control was set after the results on {_SECOND} only"


def test_a_criterion_late_on_every_aspect_is_one_caveat_on_the_whole_report() -> None:
    held = _late_on(_FIRST, _SECOND)
    (late,) = held.caveats.late_criteria
    assert sorted(late.aspects) == [_FIRST, _SECOND] and late_on(held, late) == []
    (entry,) = [caveat for caveat in held.caveat_list or [] if caveat.id == "late:control"]
    assert entry.readings == []
    (caveat,) = [caveat for caveat in caveats_list(held).caveats if caveat.id == "late:control"]
    assert caveat.says == "the control was set after the results"
