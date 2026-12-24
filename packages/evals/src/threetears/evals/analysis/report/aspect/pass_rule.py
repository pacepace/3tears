"""What a pass is on an aspect that declares the checks it is made of: the one line under its scoreboard, without which a
reader would take the pass count for every check's."""

from __future__ import annotations

from collections.abc import Callable

from threetears.evals.analysis.bundle.schema import AnalysisContextBundle
from threetears.evals.analysis.bundle.trials import declared_pass_checks
from threetears.evals.analysis.cells import split_arms
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.model import DisclosureBlock
from threetears.evals.analysis.report.parts.appendix_words import (
    PASS_RULE_HEADER,
    PassGap,
    every_check_said,
    pass_said,
)
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.style import judged_name, measure_name_of
from threetears.evals.kernel.metrics import MATCH_MEASURE, RUBRIC_FAMILY, goal_check_of
from threetears.evals.kernel.scoring import PassStandard

__all__ = ["pass_rule_blocks"]


def pass_rule_blocks(
    bundle: AnalysisContextBundle, arm: Callable[[str], str], *, forms: PageForms
) -> list[DisclosureBlock]:
    """What a trial passes on, what of it was never read, what was graded beside it, and each arm's count with every
    check held.

    :param bundle: The aspect's evidence.
    :param arm: What the page calls an arm, by its variant key.
    :param forms: The page's forms.
    :return: One line; none where the aspect declares no pass checks, whose pass holds every check.
    """
    declared = declared_pass_checks(bundle.declared)
    if not declared or not bundle.scoreboard:
        return []
    standard = PassStandard(
        threshold=bundle.frontier.rubric_threshold, catalog=bundle.measure_catalog, pass_checks=declared
    )
    code = {
        name: described
        for name, described in bundle.measure_catalog.items()
        if goal_check_of(name) is not None or name == MATCH_MEASURE or described.is_check
    }
    judged = [measure for measure in bundle.judged_measures if measure.family == RUBRIC_FAMILY]
    capability = [measure for measure in judged if measure.axis == "capability"]
    judged_names = {measure.name for measure in capability}
    held = [name for name in code if standard.holds(name)]

    # A judged dimension answered yes or no is read as a share (`ratio`); one scored 1 to 5, as a mean.
    def named(name: str) -> str:
        return label_case(measure_name_of(bundle, name))

    def dimension(name: str) -> str:
        return label_case(judged_name(name))

    rule = pass_said(
        threshold=standard.threshold,
        checks=[named(name) for name in held if goal_check_of(name) is not None],
        must=[named(name) for name in held if goal_check_of(name) is None and code[name].higher_is_better is not False],
        never=[named(name) for name in held if goal_check_of(name) is None and code[name].higher_is_better is False],
        judged=[dimension(one.name) for one in capability if standard.holds(one.name) and one.scale == "ratio"],
        scored=[dimension(one.name) for one in capability if standard.holds(one.name) and one.scale != "ratio"],
        outside=[
            *(named(name) for name in code if name not in held and not code[name].guardrail),
            *(dimension(one.name) for one in capability if not standard.holds(one.name)),
        ],
        boundary=[dimension(one.name) for one in judged if one.axis == "boundary"],
        guardrails=[named(name) for name in code if name not in held and code[name].guardrail],
        gaps=[
            PassGap(
                arm=arm(board.variant_key),
                unread=forms.count(unread).text if (unread := board.lost.get("pass_unread", 0)) else "",
                ran=forms.count(board.ran).text,
                checks=tuple(
                    dimension(name) if name in judged_names else named(name) for name in board.unread_pass_checks
                ),
            )
            for board in bundle.scoreboard
        ],
    )
    apart = split_arms(bundle.cells)
    counts = [
        (arm(board.variant_key), forms.count(every.passed).text, forms.count(every.usable).text)
        for board in bundle.scoreboard
        if (every := board.held_every_check) is not None and board.variant_key not in apart
    ]
    late = any(criterion.criterion == "pass_rule" for criterion in bundle.reading_scope.late_criteria)
    text = " ".join(filter(None, (PASS_RULE_HEADER, rule, every_check_said(counts, late=late))))
    return [DisclosureBlock(section="scoreboard", source="basis", text=text)]
