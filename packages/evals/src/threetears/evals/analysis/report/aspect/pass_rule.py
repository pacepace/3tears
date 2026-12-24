"""What a pass is on an aspect that declares the checks it is made of: the one line under its scoreboard, without which a
reader would take the pass count for every check's."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from threetears.evals.analysis.bundle.schema import AnalysisContextBundle, ArmScoreboard
from threetears.evals.analysis.bundle.trials import declared_pass_checks
from threetears.evals.analysis.cells import split_arms
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.model import DisclosureBlock
from threetears.evals.analysis.report.parts.appendix_words import (
    PASS_CHECK_REACH,
    PASS_RULE_HEADER,
    PassGaps,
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
    """What a trial passes on, what of it was not read, what was graded beside it, and each arm's count with every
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
        gaps=PassGaps.of(
            [(arm(board.variant_key), board) for board in bundle.scoreboard],
            named=lambda name: dimension(name) if name in judged_names else named(name),
            count=lambda count: forms.count(count).text,
        ),
    )
    # Beside the counts and never folded: a pass rate over cases a check was never read on is a rate without it.
    reach = [
        DisclosureBlock(
            section="scoreboard",
            source="caveat",
            text=PASS_CHECK_REACH.format(
                name=dimension(key) if key in judged_names else named(key),
                cases=cases,
            ),
        )
        for key, cases in _some_cases(bundle.scoreboard, arm, forms)
    ]
    apart = split_arms(bundle.cells)
    counts = [
        (arm(board.variant_key), forms.count(every.passed).text, forms.count(every.usable).text)
        for board in bundle.scoreboard
        if (every := board.held_every_check) is not None and board.variant_key not in apart
    ]
    late = any(criterion.criterion == "pass_rule" for criterion in bundle.reading_scope.late_criteria)
    text = " ".join(filter(None, (PASS_RULE_HEADER, rule, every_check_said(counts, late=late))))
    return [DisclosureBlock(section="scoreboard", source="basis", text=text), *reach]


def _some_cases(boards: Sequence[ArmScoreboard], arm: Callable[[str], str], forms: PageForms) -> list[tuple[str, str]]:
    """Each declared pass check read on some of an arm's cases and not on all: its key, and how many of how many, said
    once where every arm's are the same. One read on none is what the rule itself says was never read."""
    found = []
    for key in sorted({key for board in boards for key in board.unread_pass_checks}):
        reads = [
            (board, board.cases if (on := board.unread_pass_checks.get(key)) is None else on.cases) for board in boards
        ]
        if all(cases == board.cases for board, cases in reads) or not any(cases for _board, cases in reads):
            continue
        shares = [
            f"{forms.count(cases).text} of {forms.count(board.cases).text} case{'' if board.cases == 1 else 's'}"
            for board, cases in reads
        ]
        named = [f"{share} on {arm(board.variant_key)}" for share, (board, _) in zip(shares, reads, strict=True)]
        found.append((key, shares[0] if len(set(shares)) == 1 else "; ".join(named)))
    return found
