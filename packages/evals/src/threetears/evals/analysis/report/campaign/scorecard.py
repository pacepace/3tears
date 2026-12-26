"""What code read on each aspect, as one matrix per campaign kind, with every kind's bars, in the page's Scorecard.

The matrix's form follows the campaign's kind (:func:`~threetears.evals.analysis.campaign_readings.campaign_kind`):

- **A change**: one row per aspect, one column per candidate, each head naming the measure and the control
  (``v2 · pass rate vs v1``). Each cell is the candidate's own level, then its change from the control's, signed in
  points at one decimal (``23.0% · +2.5 pts``), its interval drawn against the aspect's margin, and what it shows
  (shown better, shown worse, no worse than the margin, or unclear), with a floor's status beside it where the floor
  reads otherwise. The control's column holds the level the changes are read from, the mean of the cases they read,
  so the levels close on each change: its trials passed where the two agree, else ``mean of N cases``; marked where it
  cannot move (a rate at or below the margin cannot show a drop; one at 100% cannot show a gain). The line under the
  matrix says the glyph's tick is the control and which way is better. Under it, folded, the same readings one row per aspect × candidate with their counts; then the
  lines that change how a cell reads; then one table of what would settle each unclear reading, on the pass rate and
  on every rate a floor reads.
- **A choice**: one row per aspect, one column per arm, each cell the arm's pass rate with its count and the arms it
  is shown better than; folded under it, every pair; then the frontier's reading of which arm clears a bar cheapest.
- **A measurement**: one row per aspect, one column per measure, where several arms were measured; for one arm, turned:
  a row per measure on each aspect, its value, interval and cases, with no glyph, a pass rate with its count; folded
  under it, every measure.

A level in a matrix carries the count it is computed over: the control's and a choice's arm's in its cell
(``100.0% (40 of 40 trials, 20 cases)``, or ``20.5% (mean of 380 cases)``), a candidate's in its row's Cases cell and,
counted in trials, in the fold under the matrix. How the intervals were read is the page's methods, not its
scorecard.

A change's or a choice's matrix carries one more row where
:func:`~threetears.evals.analysis.report.campaign.aggregate.equal_weight_figures` gives it each arm's figure across every
aspect (:data:`~threetears.evals.analysis.report.campaign.aggregate.EQUAL_WEIGHT_ROW`), each cell in its column's
unit, which the cell states (``TableCell.unit``) and the matrix checks: in a change, the control's mean pass rate in
percent and each candidate's mean change against it in points; in a choice, each arm's mean pass rate in percent. A
cell in another unit, for an arm with no column, or handed back where no matrix is laid out (a measurement, or a
change or choice with nothing read) is refused, never dropped. Every kind then shows its bars table. Beside each aspect's fold, a few words say what code read there (:func:`aspect_shows`).
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import reduce
from types import MappingProxyType
from typing import NamedTuple

from threetears.evals.analysis.arms import short_digest
from threetears.evals.analysis.bundle.deciding import chosen_after_results
from threetears.evals.analysis.bundle.schema import (
    TRIAL_PASS_NAME,
    AnalysisContextBundle,
    FamilyComparison,
)
from threetears.evals.analysis.campaign_readings import (
    AggregateFigure,
    AspectReading,
    BarStatus,
    CampaignReadings,
    MeasureReading,
    PairReading,
    PASSED_READING,
    bar_unread,
    measure_interval_withheld,
    reading_name,
    GapRerun,
    gap_rerun,
    margin_open,
    open_on_unread,
    reading_projection,
    reading_reason,
)
from threetears.evals.analysis.quantities import PERCENT, POINTS, is_money
from threetears.evals.analysis.promise import promise_unshown
from threetears.evals.analysis.report.campaign import aggregate
from threetears.evals.analysis.report.cost_unit import MoneyRuler
from threetears.evals.analysis.report.campaign.measure_kinds import (
    counted_rates,
    measure_summary,
    money_rulers,
    rate_measures,
    shown_measures,
)
from threetears.evals.analysis.report.figures import MeasureRuler, Rulers, bundle_rulers
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.number_forms.fixed import Printed
from threetears.evals.kernel.surface import DecisionSurface
from threetears.evals.analysis.report.campaign.common import (
    ANSWERED_WORDS,
    PASS_WORDS,
    RateWords,
    floor_of,
    rate_words,
)
from threetears.evals.analysis.report.campaign.names import AspectNames
from threetears.evals.analysis.floors import (
    CasesNeeded,
    RateReading,
    RateVerdict,
    SampleProjection,
    aspect_pass_rate,
    case_cost_usd,
    control_cannot_show,
    cost_held_note,
    floor_readings,
    rate_projections,
    read_floor,
)
from threetears.evals.analysis.report.projection_words import AT_LEAST, projected_cell
from threetears.evals.analysis.report.blocks import bare_columns
from threetears.evals.analysis.report.model import (
    CellValue,
    DisclosureBlock,
    Report,
    ReportBlock,
    TableBlock,
    TableCell,
    TableColumn,
    table_row,
)
from threetears.evals.analysis.bundle.trials import holds_a_check, pass_count, reads_answered
from threetears.evals.analysis.cells import unread_arms
from threetears.evals.analysis.report.verdict import (
    NOTHING_GRADED,
    VerdictLine,
    answered_nothing,
    arms_tie_on_pass_rate,
    interval_words,
    not_graded_words,
    passed_clause,
)
from threetears.evals.analysis.caveats import UnkeptPlan
from threetears.evals.analysis.report.keys.vocabulary import joint_guarantee, plan_condition
from threetears.evals.analysis.report.keys.luck import ChangeLuck, pass_rate_change, pass_rate_withheld, ranges_read
from threetears.evals.analysis.report.luck_words import (
    CALLED_INTERVAL,
    accepted_words,
    LEAD,
    LIKELY_RANGE,
    LUCK_HEADER,
    LUCK_TAGS,
    LUCK_UNKNOWN,
    SO_HEADER,
    NO_WORSE,
    NO_LUCK,
    UNDECIDED,
    WITHIN_MARGIN,
    Withheld,
    RangeKind,
    likely_range_head,
    range_levels,
    rate_unknown,
    not_judged,
)
from threetears.evals.analysis.report.parts.appendix_words import (
    CALLED_HEADER,
    CALLED_WORDS,
)
from threetears.evals.analysis.report.parts.words import FAMILY_LEVEL_TEMPLATE
from threetears.evals.analysis.report.words import PASS_RATE, decided_instead, label_case, reason_words
from threetears.evals.analysis.report.unit_once import interval_beside
from threetears.evals.analysis.stats import INTERVAL_LEVEL, SMALL_N_BAND_FLOOR
from threetears.evals.analysis.style import (
    COUNTED_SINCE,
    LATE_COMPARISON,
    UNDECIDED_TERM,
    all_alike,
    as_clause,
    judged_name,
    left_undecided,
    unfinished_said,
    unread_trials_said,
)
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.declaration import RateDrop
from threetears.evals.analysis.style import measure_name_of

__all__ = [
    "BAR_WORDS",
    "CHOICE_NOTE",
    "MARGIN_UNCLEAR",
    "ASK_AGAIN",
    "arms_withheld",
    "READING_WORDS",
    "aspect_shows",
    "bar_blocks",
    "change_size",
    "row_figures",
    "row_held",
    "row_levels",
    "row_luck",
    "read_past_plan",
    "row_past_plan",
    "row_sentence",
    "campaign_verdict",
    "frontier_blocks",
    "marked_lead",
    "measure_blocks",
    "measured_figure",
    "next_steps",
    "pair_blocks",
    "pair_levels",
    "pair_luck",
    "pair_lucks",
    "pairs_words",
    "settle_blocks",
    "table_blocks",
]

#: What each reading is called on the page: better and worse against zero, by more than luck, and no worse against the
#: margin, within which the candidate may still be a little worse. A row shown worse and within the margin says both
#: (:func:`_shown_words`).
READING_WORDS: dict[str, str] = {
    "better": "shown better",
    "worse": "shown worse",
    "within_margin": NO_WORSE,
    "unclear": "unclear",
}

#: The name of every kind's matrix: one row per aspect, laid out as the kind's shape asks.
_SCORECARD_TABLE = "scorecard"

#: The matrix's title, for every kind.
_MATRIX_TITLE = "By aspect"

#: The floor status a change's reading implies on the pass rate. A cell is flagged with its floors' status where they
#: read otherwise: a floor reads every rate its clause names at its own level and points, the row the pass rate alone. A
#: row shown worse implies none: its drop is past zero, which says nothing of how many points it is past.
_IMPLIED_FLOOR: dict[str, str] = {"within_margin": "held", "better": "held", "unclear": "unclear"}


def _rate_level(forms: PageForms, level: float) -> Printed:
    """The pass rate's level as a change's or a choice's matrix draws it, in percent, in the page's one form for it,
    in a cell or in words alike."""
    return forms.drawn_level(TRIAL_PASS_NAME, level, kind="trial")


def _rate_held(forms: PageForms, level: float) -> float:
    """The number the pass rate's level, drawn in percent, is held at, for a decision that compares levels and prints
    none of them."""
    return forms.drawn_held(TRIAL_PASS_NAME, level, kind="trial")


def _rate_change(forms: PageForms, change: float) -> Printed:
    """The pass rate's change in points, in the page's one form for it."""
    return forms.change(TRIAL_PASS_NAME, change, kind="trial")


def change_size(row: AspectReading, forms: PageForms) -> str:
    """How far a row's change is from none, in points as its cell prints it, unsigned: ``10 points``."""
    size = _rate_change(forms, row.change).digits.lstrip("+-\N{MINUS SIGN}")
    return f"{size} {'point' if size == '1' else 'points'}"


def _level_text(forms: PageForms, level: float) -> str:
    """An interval's level, held as a share, as the page states it: in percent to the precision that tells two levels
    apart."""
    return forms.confidence_share(level).text


def _told_apart(forms: PageForms, level: float) -> float:
    """An interval's level, held as a share, to the precision its text tells two levels apart at: two levels read
    alike, or one reads as the nominal level, where these agree. A comparison prints nothing, so nothing is issued."""
    return forms.told_apart(level)


def _shown_interval(row: AspectReading) -> tuple[tuple[float, float] | None, float | None]:
    """The interval a row's reading was read on, and its level: the margin's (:func:`_margin_level`) for no worse than
    the margin, else the one it is called better or worse on, which leaves out zero exactly where it is."""
    if row.reading == "within_margin":
        return row.within_interval, _margin_level(row)
    return row.interval, row.confidence


def _margin_level(row: AspectReading) -> float:
    """The level a row is read against its margin at: the one it states, or 95% on a row frozen before that claim paid for
    its looks."""
    return INTERVAL_LEVEL if row.within_level is None else row.within_level


def _against_zero(row: AspectReading) -> bool:
    """Whether nothing but zero is a row's line: a question asks its aspect and declares no margin (a superiority
    question)."""
    return row.margin is None and row.confirmatory


def _shown_words(row: AspectReading) -> str:
    """What a row's reading is called, saying of one shown worse that it is shown within the margin too, where it is:
    ``shown worse, within the margin``."""
    said = READING_WORDS[row.reading]
    return f"{said}, {WITHIN_MARGIN}" if row.reading == "worse" and row.within_margin else said


def row_luck(row: AspectReading, bundle: AnalysisContextBundle, control: str | None) -> ChangeLuck | None:
    """The luck of a row's change, as its aspect's own page and a written report read it
    (:func:`~threetears.evals.analysis.report.keys.luck.pass_rate_change`), saying the arm is within the margin where
    the row does.

    :param row: The row.
    :param bundle: Its aspect's evidence.
    :param control: The control's variant key.
    :return: The luck; None where the evidence holds none, or the row is under the case floor, which states no change.
    """
    if control is None or min(row.control_cases, row.arm_cases) < SMALL_N_BAND_FLOOR:
        return None
    luck = pass_rate_change(bundle, control, row.arm)
    return None if luck is None else replace(luck, within=row.within_margin and row.reading != "better")


def row_held(row: AspectReading, bundle: AnalysisContextBundle, control: str | None) -> Withheld | None:
    """How the page says that nothing is claimed of a row, and why; None for a row that is judged.

    :param row: The row.
    :param bundle: Its aspect's evidence.
    :param control: The control's variant key.
    :return: The words (:func:`~threetears.evals.analysis.report.luck_words.not_judged`).
    """
    return None if control is None else not_judged(pass_rate_withheld(bundle, control, row.arm))


def row_past_plan(row: AspectReading, bundle: AnalysisContextBundle, control: str | None) -> tuple[int, int] | None:
    """The read this is and the reads planned, for a row nothing is claimed of because the plan is spent; None for any other.

    :param row: The row.
    :param bundle: Its aspect's evidence.
    :param control: The control's variant key.
    :return: The two counts.
    """
    looks = bundle.reading_scope.looks
    # prose-canary: allow — why a luck figure is withheld is a token code decides, never prose
    spent = control is not None and pass_rate_withheld(bundle, control, row.arm) == "spent"
    return looks.past_plan if spent and looks is not None else None


def read_past_plan(bundle: AnalysisContextBundle | None) -> tuple[int, int] | None:
    """The read this is and the reads planned, where an aspect's plan is spent, so that nothing it is decided on is judged;
    None for any other.

    :param bundle: The aspect's evidence; None where it is not at hand.
    :return: The two counts.
    """
    looks = None if bundle is None else bundle.reading_scope.looks
    return None if looks is None else looks.past_plan


#: What the page's lead says to do next where a plan is spent, once.
ASK_AGAIN = "Ask the question again in a new campaign."

#: Where the cases a next step counts are run when this campaign can no longer read them. A size is for a campaign whose one
#: look may spend the whole 1 in 20: with no plan its first look has half of that, and the same cases show the gap less often.
_NEW_CAMPAIGN = "in a new campaign that plans one look"


def arms_withheld(bundle: AnalysisContextBundle, first: str, second: str) -> str | None:
    """Why nothing is claimed of two versions on an aspect whatever is read of them: its plan is spent, one came late, or
    one's run has not finished; else why their pass rate is not judged.

    :param bundle: The aspect's evidence.
    :param first: The control's variant key, or with none the first version's.
    :param second: The other's.
    :return: The reason, whose words are :func:`~threetears.evals.analysis.report.luck_words.not_judged`'s; None where they
        are judged.
    """
    return "spent" if read_past_plan(bundle) else pass_rate_withheld(bundle, first, second)


def next_steps(
    rows: Sequence[tuple[AspectReading, ChangeLuck | None, AnalysisContextBundle, str]],
    *,
    family_size: int,
    forms: PageForms,
) -> list[str]:
    """What the page's lead says to do about its rows left open, after all of them: the cases that would show one open
    against its margin inside it, or a likely gap with no margin, four times in five, in this campaign or in a new one,
    with the price. The To settle table has the rest, and says where no number of cases would do.

    :param rows: The rows the lead states, each with its luck, its aspect's evidence, and what the page calls the aspect
        after ``on``, opening on its space (`` on tone``); empty on a page of one aspect.
    :param family_size: The rows the campaign is decided on.
    :param forms: The page's forms.
    :return: The sentences.
    """
    said: dict[str, list[str]] = {}

    def sized(arm: str, shown: str, cases: int, cost: float | None, *, anew: bool, least: bool, if_so: str) -> None:
        priced = "" if cost is None else f" ({forms.money_in(cost).text})"
        takes = (
            f"To show {arm} {shown} {'takes at least' if least else 'four times in five takes about'} "
            f"{forms.count(cases).text} cases {_NEW_CAMPAIGN if anew else 'in all'}"
        )
        because = ": every case read alike here." if least else f", {if_so}."
        said.setdefault(arm, []).append(f"{takes}{priced}{because}")

    for row, luck, bundle, on in rows:
        if row.margin is None:
            if luck is None or luck.over is None or luck.band != "likely" or luck.undecided:
                continue
            rerun: GapRerun | None = gap_rerun(row, bundle, rows=family_size)
            if rerun is not None:
                way = f"{'better' if row.change > 0 else 'worse'}{on}"
                sized(
                    row.arm_label,
                    way,
                    rerun.cases,
                    rerun.cost_usd,
                    anew=rerun.new_campaign,
                    least=False,
                    if_so="if it differs as it did here",
                )
            continue
        projection = reading_projection(row, bundle) if margin_open(row) else None
        if projection is None:
            continue
        need, margin = projection.if_observed, forms.declared(row.margin).text
        points = f"{margin} {'point' if margin == '1' else 'points'}"
        if need.kind == "more":
            shown = f"at most {points} worse"
            cost, anew = projection.cost(need), projection.new_campaign
            # Two words shorter than a gap's, which leaves room for the points and the aspect in one plain sentence.
            sized(row.arm_label, shown, need.cases, cost, anew=anew, least=need.least, if_so="if it differs as here")
    return [line for lines in said.values() for line in lines]


def _rows_held(readings: CampaignReadings, reports: Mapping[str, Report]) -> Mapping[tuple[str, str], Withheld | None]:
    """Whether each row is judged (:func:`row_held`), by its aspect and arm, read once per scorecard."""
    return MappingProxyType(
        {
            (row.aspect, row.arm): row_held(row, reports[row.aspect].bundle, readings.control)
            for row in readings.readings
        }
    )


def _row_lucks(
    readings: CampaignReadings, reports: Mapping[str, Report]
) -> Mapping[tuple[str, str], ChangeLuck | None]:
    """Each row's luck (:func:`row_luck`), by its aspect and arm, read once per scorecard."""
    return MappingProxyType(
        {
            (row.aspect, row.arm): row_luck(row, reports[row.aspect].bundle, readings.control)
            for row in readings.readings
        }
    )


def _row_words(row: AspectReading) -> str:
    """What a row shows, in a table cell's words (:func:`_shown_words`), unmarked as a lead; under
    a superiority question (asked with no margin) an unclear row whose interval was read on enough cases reads
    ``undecided`` (:data:`~threetears.evals.analysis.style.UNDECIDED_TERM`), as a contrast neither side of zero does.
    One with no interval, or under the case floor, stays ``unclear``, and its reason says why. A sentence says the row
    with :func:`row_sentence`.

    :param row: The row.
    :return: The words.
    """
    return UNDECIDED_TERM if _undecided(row) else _shown_words(row)


#: What a row shown neither better nor worse nor within its margin adds to what its luck says.
MARGIN_UNCLEAR = "unclear against the margin"


def _cell_words(row: AspectReading, luck: ChangeLuck | None, held: Withheld | None) -> str:
    """What a row comes to beside its change, with the figure, as no column of the matrix holds it: by its luck where it
    holds one (``likely worse, not shown, luck 8%``), then what it is against its margin; one nothing is claimed of,
    that it is not judged and why (``held``); else what it shows, an undecided row saying it holds no luck figure."""
    if held is not None:
        return held.short
    if luck is None:
        enough = min(row.control_cases, row.arm_cases) >= SMALL_N_BAND_FLOOR
        return f"{_row_words(row)}, {NO_LUCK}" if row.reading == "unclear" and enough else _row_words(row)
    said = luck.beside(replace(luck, within=False).said, in_brackets=True)
    if row.reading != "unclear":
        # It is decided, so its own word leads.
        return luck.beside(_shown_words(row), in_brackets=True)
    return f"{said}; {MARGIN_UNCLEAR}" if row.margin is not None else said


def row_figures(
    row: AspectReading,
    control: str,
    *,
    forms: PageForms,
    words: RateWords = PASS_WORDS,
    luck: ChangeLuck | None = None,
    bundle: AnalysisContextBundle | None = None,
    control_key: str | None = None,
) -> str:
    """The figures a row's reading rests on, as sentences the lead says after its decision, each arm the subject and
    each figure as the matrix's fold prints it: what each arm passed of its trials, then what the interval the row was
    read on allows the arm to be against the control, in points. A sentence carries at most three figures
    (:data:`~threetears.evals.analysis.style.MAX_NUMERALS`). The interval's level is the fold's.

    :param row: The row.
    :param control: The control, as the page names it.
    :param forms: The page's forms.
    :param words: How the row's rate is worded: what each arm did with the trials it counts.
    :param luck: The row's luck, whose likely range is what the change could be, and the interval stated where no margin is
        declared; None where it holds none.
    :param bundle: The aspect's evidence: a count over an arm's graded trials names them so where some were not
        graded, and the lead says how many in a sentence after these
        (:func:`~threetears.evals.analysis.report.verdict.ungraded_sentences`).
    :param control_key: The control's variant key in it.
    :return: The sentences.
    """
    unit = "trials" if row.control_trials != row.control_cases or row.arm_trials != row.arm_cases else "cases"
    verb = words.verb
    control_lost = control_key is not None and bool(_ungraded(bundle, control_key))
    arm_lost = bool(_ungraded(bundle, row.arm))
    if row.control_trials == row.arm_trials:
        said = [
            f"Of {row.control_trials} {'graded ' if control_lost or arm_lost else ''}{unit} each, {control} {verb} "
            f"{row.control_passed} and {row.arm_label} {row.arm_passed}."
        ]
    else:
        said = [
            f"Of {row.control_trials} {'graded ' if control_lost else ''}{unit}, {control} {verb} {row.control_passed}.",
            f"Of {row.arm_trials}{' graded' if arm_lost else ''}, {row.arm_label} {verb} {row.arm_passed}.",
        ]
    likely = luck.range if luck is not None else None
    interval = (likely if row.margin is None else None) or _shown_interval(row)[0]
    if interval is not None:
        # Both ends at one precision, as the interval's cell prints them: a point's one decimal, more where an end that
        # is not zero would read as one: a set reads at one precision. Each end is sized by its distance from zero.
        sized = forms.sizes(TRIAL_PASS_NAME, interval[0], interval[1], kind="trial")
        size = {abs(interval[0]): sized.low_text, abs(interval[1]): sized.high_text}
        said.append(
            interval_words(
                row.arm_label,
                interval[0],
                interval[1],
                amount=lambda value: size[abs(value)],
                unit=" points",
                # Under a margin a row may be read on the margin's own interval, which is not how big its change could be.
                named="The likely range" if row.margin is None or interval == likely else "The interval",
            )
        )
    if luck is not None and row.reading == "within_margin" and not luck.opposed and row.change:
        said.insert(0, luck.inside_margin)
    return " ".join(said)


def row_levels(
    row: AspectReading, bundle: AnalysisContextBundle, control: str | None, forms: PageForms
) -> tuple[str, str]:
    """The control's rate and the arm's, as the matrix prints them: the level the row's change is read from, and that plus
    the change, so no change stands without the control's.

    :param row: The row.
    :param bundle: Its aspect's evidence.
    :param control: The control's variant key.
    :param forms: The page's forms.
    :return: The two, the control's first.
    """
    base, _ = _baseline(row, None if control is None else aspect_pass_rate(bundle, control, row.arm))
    return _rate_level(forms, base).text, _rate_level(forms, base + row.change).text


def _undecided(row: AspectReading) -> bool:
    """Whether a row reads as a contrast neither side of zero does: unclear under a superiority question, its interval
    read on enough cases, or no case on it come out differently (``AspectReading.alike``)."""
    read = row.interval is not None or row.alike
    enough = min(row.control_cases, row.arm_cases) >= SMALL_N_BAND_FLOOR
    return row.reading == "unclear" and _against_zero(row) and read and enough


def reads_undecided(readings: CampaignReadings, aspect: str) -> bool:
    """Whether what the page says of an aspect's rows or pairs leaves any arms undecided, so its words say so (:func:`row_sentence`, :func:`pairs_words`): a row read against zero whose interval reaches
    either side of it, or a pair neither of whose arms is ahead. Decided from the readings, never from the words.

    :param readings: What code read off the campaign.
    :param aspect: The aspect's label.
    :return: Whether some arms on it are undecided.
    """
    return any(_undecided(row) for row in readings.on_aspect(aspect)) or any(
        pair.ahead is None for pair in readings.pairs if pair.aspect == aspect
    )


def row_sentence(
    row: AspectReading,
    control: str,
    *,
    luck: ChangeLuck | None = None,
    size: str | None = None,
    held: Withheld | None = None,
    margin: str = "",
    spent: tuple[int, int] | None = None,
) -> str:
    """What a row shows as a sentence says it, unmarked as a lead: ``v2 shown better``, or, where the page's lead gives its
    size, ``v2 is 10 points higher than v1, shown better``, one shape whatever the row comes to; for a row the evidence
    leaves undecided and no luck speaks for, ``the evidence leaves v2 and v1 undecided``
    (:func:`~threetears.evals.analysis.style.left_undecided`).

    :param row: The row.
    :param control: The control, as the page names it.
    :param luck: The row's luck, which says a row left unclear; None where it holds none.
    :param size: The change's size in the page's form (``10 points``), said before what the row comes to where the
        page's lead states it, the figure and the margin left to the lead's next words; None where the reader has the figure beside the words.
    :param held: That nothing is claimed of the row, and why (:func:`row_held`); None where it is judged.
    :param margin: The row's margin in points, in the page's form, said with the reading it decides where the page's lead
        states the size; empty where the row has none.
    :param spent: The read this is and the reads planned, where the page's lead says of a row held past its plan which it is
        (:func:`row_past_plan`).
    :return: The clause, with no closing stop.
    """
    way = f"{size} {'higher' if row.change > 0 else 'lower'} than" if row.change else "level with"
    stands = f"{row.arm_label} is {way} {control}," if size is not None else row.arm_label
    if held is not None:
        said = held.aside if spent is None else f"{held.head}: this is read {spent[0]} of a plan of {spent[1]}"
        return f"{stands} {said}"
    if luck is not None and row.reading == "unclear":
        if size is not None:
            # The size has said which way it runs.
            return f"{stands} {luck.few_apart or (f'but that {LUCK_TAGS["chance"]}' if luck.runs else luck.said)}"
        said = luck.clause(row.arm_label, control)
        return said if row.margin is None else f"{said}; {MARGIN_UNCLEAR}"
    if _undecided(row):
        return left_undecided([row.arm_label], control)
    if (
        size is not None
        and margin
        and (row.reading == "within_margin" or (row.reading == "worse" and row.within_margin))
    ):
        return f"{stands} {accepted_words(margin, worse=row.reading == 'worse', ahead=row.change > 0)}"
    said = f"{stands} {_shown_words(row)}"
    interval, _ = _shown_interval(row)
    if size is None and row.reading == "within_margin" and interval is not None and interval[1] < 0:
        # The reading in its own term first; that its whole interval lies below the control is the detail after it.
        return f"{said}, though below {control}"
    return said


def _reading_words(row: AspectReading, words: str, luck: ChangeLuck | None = None) -> str:
    """What a row shows (``words``), a lead marked as one (:func:`marked_lead`)."""
    return f"{words}{marked_lead(row, luck)}"


def marked_lead(row: AspectReading, luck: ChangeLuck | None) -> str:
    """The words that mark a row as a lead after what it shows: ``, a lead``, or none where a question asks its aspect, or
    its luck says it is one, or that its comparison is decided on it.

    :param row: The row.
    :param luck: Its luck; None where it holds none.
    :return: The words, or empty.
    """
    settled = luck is not None and (not luck.lead or (luck.band == "lead" and not luck.undecided))
    return "" if row.confirmatory or settled else f", {LEAD}"


def _decides_instead(bundle: AnalysisContextBundle | None, luck: ChangeLuck | None) -> str | None:
    """What an aspect's question is decided on where a row's pass rate is a lead beside it, in a few words
    (:func:`~threetears.evals.analysis.report.words.decided_instead`); None where the row is no lead, or no reading is
    named."""
    return decided_instead(bundle) if bundle is not None and luck is not None and luck.band == "lead" else None


def _ungraded(bundle: AnalysisContextBundle | None, arm: str, *, measured: int | None = None) -> str:
    """The words for an arm's trials nothing graded on an aspect, which every count over its graded trials carries
    beside it (:func:`~threetears.evals.analysis.report.verdict.not_graded_words`, off its one
    :class:`~threetears.evals.analysis.bundle.trials.PassCount`); empty where every one was graded, or the arm's cells
    are kept apart, so it has no one count.

    :param bundle: The aspect's evidence.
    :param arm: The arm's variant key.
    :param measured: For a rate other than the pass rate, how many trials carry it: a trial lost to one grader can
        carry another's reading, so no more than the trials without it are said not graded.
    :return: The words, or empty.
    """
    board = next((board for board in bundle.scoreboard if board.variant_key == arm), None) if bundle else None
    if bundle is None or board is None or unread_arms(bundle.cells, arm):
        return ""
    count = pass_count(bundle, board)
    return not_graded_words(count, count.ungraded if measured is None else min(count.ungraded, count.ran - measured))


def _counted(bundle: AnalysisContextBundle | None, arm: str, passed: int, trials: int, cases: int) -> str:
    """An arm's passes as a table states them: of its trials, which are named as trials where they are not its cases,
    so a count over repeats never reads as one over cases; where nothing graded some, of its graded ones, with those
    beside it (:func:`_ungraded`: ``7 of 7 graded, 3 not graded``)."""
    ungraded = _ungraded(bundle, arm)
    count = f"{passed} of {trials}{' graded' if ungraded else ''}{'' if trials == cases else ' trials'}"
    return f"{count}, {ungraded}" if ungraded else count


def _rate_count(passed: int, trials: int, cases: int, *, ungraded: str = "") -> str:
    """The count a matrix's rate is computed over, beside it: ``40 of 40 trials, 20 cases``, or ``20 of 20 cases``
    where each case ran once. Where ``ungraded`` words trials nothing graded, the count names its population as the
    graded ones (``7 of 7 graded, 3 not graded``, ``40 of 40 graded trials, 20 cases, 6 trials not graded``)."""
    if not ungraded:
        return f"{passed} of {trials} cases" if trials == cases else f"{passed} of {trials} trials, {cases} cases"
    if trials == cases:
        return f"{passed} of {trials} graded, {ungraded}"
    return f"{passed} of {trials} graded trials, {cases} cases, {ungraded}"


def _marks(*marks: str | None) -> str | None:
    """A cell's marks, joined, or None for none."""
    return "; ".join(mark for mark in marks if mark) or None


def _cases(counts: Sequence[int]) -> CellValue:
    """The cases a matrix row was read over: one count, or the fewest to the most where its cells read different
    counts."""
    held = sorted(set(counts))
    if not held:
        return None
    return held[0] if len(held) == 1 else interval_beside(str(held[0]), str(held[-1]))


def _declared_cell(forms: PageForms, value: float) -> TableCell:
    """A declared figure as a table's cell holds it (a margin under a head naming its unit): as declared."""
    return TableCell(value=value, value_text=forms.declared(value).text)


def _arm_column(key: str) -> str:
    """The column an arm's cells sit in, by its variant key: never a column's own key (``aspect``, ``cases``)."""
    return f"arm:{key}"


def _with_equal_weight_row(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    reports: Mapping[str, Report],
    columns: Sequence[TableColumn],
    arms: Mapping[str, tuple[str, str]],
    levels: Mapping[str, tuple[float, str | None]] | None = None,
    *,
    forms: PageForms,
    likely: bool = False,
) -> list[dict[str, TableCell]]:
    """The row across every aspect, each aspect weighed alike, with each arm's cell
    (:func:`~threetears.evals.analysis.report.campaign.aggregate.equal_weight_figures`) in that arm's column; no row
    where no cell is given. ``arms`` is each arm's column and the unit it holds, by variant key. A figure states its
    unit, which must be its column's; it is placed without it where the column's header names it (``alpha (%)``),
    else with it at the unit's one decimal, a change signed, each held as the page's forms hold the matrix's own cells.
    A withheld figure (no value) carries none.

    A change's ``levels`` are each arm's level across the aspects on its change's own basis, by variant key, with any
    words its cell adds: the equal-weight mean of the levels printed above it (:func:`_across_levels`). The row's
    change is the equal-weight mean of the aspects' changes, so the control's figure is that mean of its cells, said
    so once on its cell, and each candidate's change is printed after its own (``23.4% · +1.9 pts``); the arithmetic
    then closes within rounding. The control's interval is the aggregate's, on its pooled rate, so the cell draws
    none beside a figure on another basis.

    Where the matrix draws likely ranges (``likely``), a change here says its own in words and draws none: it holds no
    luck, and drawn under theirs it would read as a change the campaign is decided on.

    :raises ValueError: A cell names an arm the matrix has no column for, holds words, or states a unit other than its
        column's: the matrix would drop it or print it under the wrong unit.
    """
    across = aggregate.equal_weight_figures(campaign, readings, reports)
    if not across:
        return []
    if stray := sorted(set(across) - set(arms)):
        raise ValueError(
            f"the {aggregate.EQUAL_WEIGHT_ROW!r} row names arm(s) {', '.join(stray)}, and the scorecard has a column "
            f"only for {', '.join(sorted(arms)) or 'none'}"
        )
    row = {column.key: TableCell(value=None) for column in columns}
    row["aspect"] = TableCell(value=aggregate.EQUAL_WEIGHT_ROW)
    bare = bare_columns(columns)
    held = levels or {}
    for key, (figure, stated) in across.items():
        column, unit = arms[key]
        if figure.value is not None and stated != unit:
            raise ValueError(
                f"the {aggregate.EQUAL_WEIGHT_ROW!r} cell for arm {key} states {stated!r}, and its column holds {unit!r}"
            )
        row[column] = forms.of_measure(
            _equal_weight_cell(figure, unit, held.get(key, (None, None)), forms, bare=column in bare),
            measure=TRIAL_PASS_NAME,
            kind="trial",
        )
        cell = row[column]
        if likely and unit == POINTS and cell.low_text is not None and cell.high_text is not None:
            ends = f"{LIKELY_RANGE} {interval_beside(cell.low_text, cell.high_text)}"
            said = cell.model_copy(
                update={
                    "flag": _marks(cell.flag, ends),
                    **dict.fromkeys(("low", "high", "low_text", "high_text")),
                    "zero_line": False,
                }
            )
            # The copy is recorded under the pass rate again, as every cell of the row is.
            row[column] = forms.of_measure(said, measure=TRIAL_PASS_NAME, kind="trial")
    return [row]


def _equal_weight_cell(
    figure: AggregateFigure,
    unit: str,
    level: tuple[float | None, str | None],
    forms: PageForms,
    *,
    bare: bool,
) -> TableCell:
    """One arm's cell in the row across every aspect, each text decided once, where it prints: a withheld figure a dash
    marked as withheld; under a head that names its unit, the figure bare beside its interval's glyph; else the figure
    with its unit at the column's precision, a candidate's change after its level across the aspects
    (``23.4% · +1.9 pts``), and a control with its level across the aspects that level in place of its own figure,
    with no interval, which the aggregate gives on its pooled rate."""
    if figure.value is None or figure.interval is None:
        return TableCell(value=None, flag=aggregate.WITHHELD)
    shown, said = level
    change = unit == POINTS
    if shown is not None and not change and not bare:
        # The control's level on its changes' basis, said so, in place of the pooled figure.
        stated = _rate_level(forms, shown)
        return TableCell(value=stated.held, unit=unit, value_text=stated.text, flag=said)
    printed = _across(forms, figure.value, unit)
    low, high = figure.interval
    low_text, high_text = forms.interval(
        TRIAL_PASS_NAME, low, high, kind="trial", change=change, drawn=True
    ).ends_beside
    if bare:
        return TableCell(
            value=printed.held,
            value_text=printed.digits,
            low=low,
            high=high,
            low_text=low_text,
            high_text=high_text,
            zero_line=change,
        )
    lands = _rate_level(forms, shown) if shown is not None else None
    return TableCell(
        value=printed.held,
        unit=unit,
        # Where the change lands, then the change, each in the pass rate's one form.
        level=None if lands is None else lands.held,
        level_text=None if lands is None else lands.text,
        value_text=printed.text if lands is None else forms.lands_at(lands, printed),
        # Nothing is decided on it, though its interval may leave out zero.
        flag=None if lands is None else _marks(said, LEAD if change else None),
        low=low,
        high=high,
        low_text=low_text,
        high_text=high_text,
        zero_line=change,
    )


def _across(forms: PageForms, value: float, unit: str) -> Printed:
    """An equal-weight figure in its column's unit, as the matrix's own cells are held: a change in points, else a pass
    rate in percent."""
    return _rate_change(forms, value) if unit == POINTS else _rate_level(forms, value)


def _no_equal_weight_row(
    campaign: EvalCampaign, readings: CampaignReadings, reports: Mapping[str, Report], why: str
) -> None:
    """Refuse a figure across every aspect where no matrix is laid out to hold it, rather than drop it.

    :raises ValueError: :func:`~threetears.evals.analysis.report.campaign.aggregate.equal_weight_figures` gives a figure.
    """
    if across := aggregate.equal_weight_figures(campaign, readings, reports):
        raise ValueError(
            f"the {aggregate.EQUAL_WEIGHT_ROW!r} row names arm(s) {', '.join(sorted(across))}, and the scorecard lays "
            f"out no matrix to hold it: {why}"
        )


# =============================================================================
# A change: the matrix, its rows folded, the lines under it, and what would settle each unclear reading
# =============================================================================


def table_blocks(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    reports: Mapping[str, Report],
    *,
    names: AspectNames,
    forms: PageForms,
) -> list[ReportBlock]:
    """A change's scorecard: the matrix of aspects × candidates, the same readings row by row in a fold, and the lines
    under them that change how a cell reads.

    :param campaign: The campaign, a change.
    :param readings: What code read off it.
    :param reports: Each aspect's own page, by its label.
    :param names: What the page calls each aspect.
    :param forms: The page's forms.
    :return: The matrix, its folded rows and its lines; one line where no control was named.
    :raises ValueError: An equal-weight cell cannot be placed: its arm has no column, its unit is not its column's, or
        no matrix is laid out.
    """
    if readings.control is None:
        _no_equal_weight_row(campaign, readings, reports, "no control was named")
        return [
            DisclosureBlock(
                section="scorecard",
                source="comparisons",
                text="Each arm is read on its own figures: a change is read against a named control.",
            )
        ]
    blocks: list[ReportBlock] = []
    rates = _PassRates(reports, readings.control)
    lucks, held = _row_lucks(readings, reports), _rows_held(readings, reports)
    if readings.readings:
        blocks += [
            _change_matrix(campaign, readings, reports, names, readings.control, rates, forms, lucks, held),
            _change_rows(
                readings,
                names,
                forms,
                lucks,
                held,
                reports,
                readings.control,
            ),
        ]
    else:
        _no_equal_weight_row(campaign, readings, reports, "no candidate was compared on any aspect")
    # How the intervals were read is one paragraph, a sentence each: the level, the error rate, the rows no worse. It is
    # a method, so it is the page's methods, not its scorecard.
    read = [
        *(
            _level_lines(
                [*_rows_read(readings, lucks), *_ranged_lead(blocks), *_aspects_read(reports, forms)],
                readings,
                forms,
                _unkept(readings, reports),
                names,
                reports,
            )
            if readings.readings
            else filter(None, [range_levels(_aspects_read(reports, forms))])
        ),
        *_within_lines(readings, names, forms),
    ]
    if read:
        blocks.append(DisclosureBlock(section="methods", source="comparisons", text=" ".join(read)))
    notes = [
        _rig_line(names(row.aspect), f"{row.arm_label}'s change against {readings.control_label}", row.rig)
        for row in readings.readings
        if row.rig is not None
    ]
    notes += _unclaimed_lines(
        [
            (row.aspect, (readings.control, row.arm), (readings.control_label, row.arm_label))
            for row in readings.readings
        ],
        names,
        reports,
    )
    notes += _unread_lines(campaign, readings, names, reports)
    # What a cost floor read held rests on, once for the page.
    if (rests := cost_held_note(readings.floors)) is not None:
        notes.append(f"{forms.said(rests)}.")
    blocks += [DisclosureBlock(section="scorecard", source="comparisons", text=note) for note in notes if note]
    return blocks


def _unclaimed_lines(
    compared: Iterable[tuple[str, tuple[str, str], tuple[str, str]]],
    names: AspectNames,
    reports: Mapping[str, Report],
) -> list[str]:
    """Why nothing is claimed of a comparison whose figures the scorecard shows: a run it reads has not finished, or it came
    after the campaign's first comparison could be read. One line for each two arms and reason, naming their aspects.

    :param compared: Each comparison's aspect, and its two arms by key and as the page names them.
    :param names: The aspects, as the page names them.
    :param reports: Each aspect's report.
    :return: They.
    """
    why: dict[tuple[tuple[str, str], str], list[str]] = {}
    for aspect, (first, second), labels in compared:
        versions = reports[aspect].bundle.versions_counted if aspect in reports else None
        if versions is None:
            continue
        waits_on = versions.waits_on(first, second)
        if {first, second} & set(versions.late):
            why.setdefault((labels, LATE_COMPARISON), []).append(names(aspect))
        elif any(waits_on):
            why.setdefault((labels, unfinished_said(*labels, waits_on=waits_on)), []).append(names(aspect))
    return [
        f"{second} against {first} on {_listed(aspects)}: {said}." for ((first, second), said), aspects in why.items()
    ]


class _PassRates:
    """Each row's overall pass rate against the control
    (:func:`~threetears.evals.analysis.floors.aspect_pass_rate`), read once per scorecard: the matrix's
    baselines and the lines reconciling a contrast both read it."""

    def __init__(self, reports: Mapping[str, Report], control: str) -> None:
        self._reports = reports
        self._control = control
        # One entry per (aspect, arm) row: tens, so a frozen map rebuilt whole on a new one.
        self._read: Mapping[tuple[str, str], RateReading | None] = MappingProxyType({})

    def of(self, row: AspectReading) -> RateReading | None:
        """The row's pass rate, read off its aspect's evidence the first time it is asked for."""
        key = (row.aspect, row.arm)
        if key not in self._read:
            self._read = MappingProxyType(
                {**self._read, key: aspect_pass_rate(self._reports[row.aspect].bundle, self._control, row.arm)}
            )
        return self._read[key]


def _change_matrix(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    reports: Mapping[str, Report],
    names: AspectNames,
    control: str,
    rates: _PassRates,
    forms: PageForms,
    lucks: Mapping[tuple[str, str], ChangeLuck | None],
    held: Mapping[tuple[str, str], Withheld | None],
) -> TableBlock:
    """One row per aspect any candidate was compared on, one column per candidate, the control's pass rate beside the
    aspect; then the row across every aspect, where one is given. Each column's head names its arm and the measure, a
    candidate's what its change is against (``v2 · pass rate vs v1``, three words, a head's most), and each cell states
    its unit, so a change never reads as a bare number. The line under the matrix says what each glyph's mark is (:func:`_glyph_key`)."""
    labels = readings.arm_labels()
    named = readings.control_label
    candidates = list(dict.fromkeys(row.arm for row in readings.readings))
    words = rate_words(reports[row.aspect].bundle for row in readings.readings if row.aspect in reports)
    columns = [
        TableColumn(key="aspect", header="Aspect", term="aspect"),
        TableColumn(key="cases", header="Cases", term="cases"),
        TableColumn(key=_arm_column(control), header=f"▸ {named} · {words.measure}", term="control"),
        *(
            TableColumn(key=_arm_column(arm), header=f"{labels[arm]} · {words.measure} vs {named}", term="change")
            for arm in candidates
        ),
    ]
    rows: list[dict[str, TableCell]] = []
    likely = _draws_likely(readings, lucks)
    # Each candidate's baseline on each aspect, and whether some aspect's candidates read different cases.
    stated: dict[str, list[float]] = {}
    split = False
    for aspect in campaign.aspects:
        on = {row.arm: row for row in readings.on_aspect(aspect.label)}
        if not on:
            continue
        bundle = reports[aspect.label].bundle
        silent = answered_nothing(bundle)
        # A change against an arm that answered nothing is no change: it has no baseline, and none of its cells' levels
        # joins the row across every aspect, whose figure the aggregate withholds for it.
        baselines = {arm: _baseline(row, rates.of(row)) for arm, row in on.items() if not {arm, control} & silent}
        shown = (
            _graded_nothing_cell()
            if control in silent
            else _control_cell(list(on.values()), bundle, control, baselines, forms)
        )
        # Where the candidates' changes read different cases, the control's cell is its trials passed, and every
        # candidate names the baseline its own change is read from.
        uneven = len({(_rate_held(forms, level), cases) for level, cases in baselines.values()}) > 1
        split = split or uneven
        for arm, (level, _) in baselines.items():
            stated.setdefault(arm, []).append(level)
        cells = {
            "aspect": names.cell(aspect.label),
            "cases": forms.count_cell(_cases([min(row.control_cases, row.arm_cases) for row in on.values()])),
            _arm_column(control): shown,
        }
        for arm in candidates:
            row = on.get(arm)
            cells[_arm_column(arm)] = (
                TableCell(value=None)
                if row is None
                else _graded_nothing_cell(compared=True)
                if {arm, control} & silent
                else _change_cell(
                    row,
                    campaign,
                    readings,
                    baselines[arm][0],
                    forms,
                    lucks[row.aspect, arm],
                    held[row.aspect, arm],
                    reports[row.aspect].bundle,
                    stated=uneven,
                    likely=likely,
                )
            )
        rows.append(cells)
    arms = {control: (_arm_column(control), PERCENT), **{key: (_arm_column(key), POINTS) for key in candidates}}
    rows += _with_equal_weight_row(
        campaign,
        readings,
        reports,
        columns,
        arms,
        _across_levels(control, named, rows, stated, split=split, forms=forms),
        forms=forms,
        likely=likely,
    )
    return TableBlock(
        section="scorecard",
        name=_SCORECARD_TABLE,
        shared_scale=True,
        title=_MATRIX_TITLE,
        columns=columns,
        rows=rows,
        order="aspect by aspect, each candidate's change against the control",
        total_rows=len(rows),
        glyph_key=_glyph_key(
            readings,
            [labels[arm] for arm in candidates],
            lucks,
        ),
    )


def _across_levels(
    control: str,
    named: str,
    rows: Sequence[Mapping[str, TableCell]],
    stated: Mapping[str, Sequence[float]],
    *,
    split: bool,
    forms: PageForms,
) -> dict[str, tuple[float, str | None]]:
    """Each arm's level across the aspects for the row under a change's matrix, on its change's own basis: the
    equal-weight mean of the levels its column prints above (the control's, each its changes' baseline; a
    candidate's, each its own level), with the words its cell adds. An arm lacking a level on some aspect has none
    here, as the aggregate withholds its change across them there. Where some aspect's candidates read different
    cases (``split``), the control's cell there is its trials passed, so each candidate names the equal-weight mean of
    its own baselines (``stated``), as its cells above name each.

    :param control: The control's variant key.
    :param named: The control as the page names it.
    :param rows: The matrix's rows, one per aspect.
    :param stated: Each candidate's baseline on each aspect it was read on, by variant key.
    :param split: Whether some aspect's candidates read different cases.
    :param forms: The page's forms.
    :return: Each arm's level and its cell's words (None for none), by variant key.
    """

    def mean(key: str, read: Callable[[TableCell], float | None]) -> float | None:
        figures = [read(row[_arm_column(key)]) for row in rows]
        held = [figure for figure in figures if figure is not None]
        return math.fsum(held) / len(held) if held and len(held) == len(figures) else None

    levels: dict[str, tuple[float, str | None]] = {}
    if (base := mean(control, lambda cell: float(cell.value) if cell.is_number else None)) is not None:  # type: ignore[arg-type]
        levels[control] = (base, _ACROSS_BASIS)
    for key, baselines in stated.items():
        if key == control or (level := mean(key, lambda cell: cell.level)) is None:
            continue
        own = f"from {named}'s {_rate_level(forms, math.fsum(baselines) / len(baselines)).text}" if split else None
        levels[key] = (level, own)
    return levels


#: The basis the row under a change's matrix reads its levels on, said once on the control's cell.
_ACROSS_BASIS = "mean of the aspects above, each weighted equally"


#: The measure a change's matrix reads, which every one of its column heads names: the scorecard's own, whatever
#: measure the question asks, which the lead names.
_MEASURE = PASS_RATE.lower()


def _on_margin(readings: CampaignReadings) -> bool:
    """Whether a row reads a margin, which its own interval alone is read against, so what is drawn is no likely range."""
    return any(row.margin is not None for row in readings.readings)


def _draws_likely(readings: CampaignReadings, lucks: Mapping[tuple[str, str], ChangeLuck | None]) -> bool:
    """Whether a change's matrix draws the likely ranges its rows' luck is read by, as a written page's change chart does:
    wherever a row holds one and no row reads a margin. A row with none then draws no line, since two kinds of line in one
    table would read as one."""
    return not _on_margin(readings) and any(luck is not None and luck.range is not None for luck in lucks.values())


def _rows_read(
    readings: CampaignReadings, lucks: Mapping[tuple[str, str], ChangeLuck | None]
) -> list[tuple[RangeKind, int | None, float]]:
    """How each row's ranges are read (:func:`~threetears.evals.analysis.report.luck_words.range_levels`): its likely range,
    and the interval it is called on where that is another. One no worse than the margin is :func:`_within_lines`'s."""
    read: list[tuple[RangeKind, int | None, float]] = []
    for row in readings.readings:
        luck, (interval, level) = lucks[row.aspect, row.arm], _shown_interval(row)
        if luck is not None and luck.range is not None:
            read.append((luck.kind, luck.adjusted, luck.range_level))
        if row.reading == "within_margin" or level is None or (luck is not None and luck.range == interval):
            continue
        if luck is not None:
            read.append(("called", None, level) if luck.range is not None else (luck.kind, luck.adjusted, level))
        elif row.p_holm is None:
            read.append(("lead", None, level))
        else:
            read.append(("decided" if readings.family_size > 1 else "alone", readings.family_size, level))
    return read


def _aspects_read(reports: Mapping[str, Report], forms: PageForms) -> list[tuple[RangeKind, int | None, float]]:
    """How the ranges in every aspect's fold are read, which this page's methods say once for them all."""
    return [one for report in reports.values() for one in ranges_read(report.bundle, forms=forms)]


def _ranged_lead(blocks: Sequence[ReportBlock]) -> list[tuple[RangeKind, int | None, float]]:
    """How the likely range a matrix says on the row across every aspect is read, on which nothing is decided; nothing where
    it says none."""
    ranged = any(
        # prose-canary: allow — a matrix cell's flag is the line this module wrote there, not anything a model wrote
        cell.flag is not None and LIKELY_RANGE in cell.flag
        for block in blocks
        if isinstance(block, TableBlock) and block.name == _SCORECARD_TABLE
        for row in block.rows
        if row["aspect"].value == aggregate.EQUAL_WEIGHT_ROW
        for cell in row.values()
    )
    return [("lead", None, INTERVAL_LEVEL)] if ranged else []


def _glyph_key(
    readings: CampaignReadings,
    candidates: Sequence[str],
    lucks: Mapping[tuple[str, str], ChangeLuck | None],
) -> str:
    """What each glyph of a change's matrix draws, which the line under it opens with: whose change, from which
    control (the tick), with its likely range, or its interval where some row draws the one it is read against its margin on
    (:func:`_shown_interval`), what the band is where a margin is declared, and which way is better (a pass rate's gain is to
    the right). The level each is read at is the Methods paragraph's (:func:`_level_lines`)."""
    whose = f"{candidates[0]}'s" if len(candidates) == 1 else "a candidate's"
    band, drawn = "", LIKELY_RANGE
    if _on_margin(readings):
        band = " the band is the margin;"
        held = [(_shown_interval(row)[0], lucks[row.aspect, row.arm]) for row in readings.readings]
        if any(shown is not None and (luck is None or luck.range != shown) for shown, luck in held):
            drawn = "interval"
    return (
        f"Each mark is {whose} change from {readings.control_label} (the tick) with its {drawn};{band} right is better."
    )


def _baseline(row: AspectReading, rate: RateReading | None) -> tuple[float, int | None]:
    """The control's level a row's change is read from, in percent, and the cases it is a mean over: the mean of the
    control's per-case shares the change reads (the change is the candidate's mean less this one), so the candidate's
    level, this plus the change, closes with it on the page. Where no per-case shares were read the change is on the
    trial counts, and so is its baseline, over no cases named. ``rate`` is the row's
    (:func:`~threetears.evals.analysis.floors.aspect_pass_rate`)."""
    if rate is not None and rate.samples is not None and rate.samples[0]:
        shares = rate.samples[0]
        return 100 * math.fsum(shares) / len(shares), len(shares)
    return (100 * row.control_passed / row.control_trials if row.control_trials else 0.0), None


def _control_cell(
    rows: Sequence[AspectReading],
    bundle: AnalysisContextBundle,
    control: str,
    baselines: Mapping[str, tuple[float, int | None]],
    forms: PageForms,
) -> TableCell:
    """The control's pass rate on an aspect at one decimal, and what it is over: the level every candidate's change on
    it is read from (``baselines``), which is its trials passed (``18 of 20 cases``) where the two agree, else the mean
    of the cases the changes read (``mean of 380 cases``), its trial count left to the fold. Where the candidates'
    changes read different cases, it is its trials passed, and each candidate's cell names its own baseline. Marked
    where it cannot move (:func:`~threetears.evals.analysis.floors.control_cannot_show`, the rule the writer's
    view flags too)."""
    row = rows[0]
    if not row.control_trials:
        return TableCell(value=None)
    pooled = 100 * row.control_passed / row.control_trials
    bounds = control_cannot_show(
        bundle,
        control,
        [read.arm for read in rows],
        # Under a superiority question a drop is read against zero, so a control passing nothing cannot show one.
        margin=0.0 if _against_zero(row) else row.margin,
        passed=row.control_passed,
        trials=row.control_trials,
    )
    marks = [f"cannot show a {bound}" for bound in bounds]
    ungraded = _ungraded(bundle, control)
    count = _rate_count(row.control_passed, row.control_trials, row.control_cases, ungraded=ungraded)
    # The baselines are compared at the precision they read at; only the level the cell prints is issued.
    level = pooled
    held = {(_rate_held(forms, figure), cases): figure for figure, cases in baselines.values()}
    if len(held) == 1:
        (((shown, cases), level),) = held.items()
        if cases is not None and shown != _rate_held(forms, pooled):
            count = f"mean of {cases} cases"
    printed = _rate_level(forms, level)
    cell = TableCell(value=printed.held, unit=printed.unit, value_text=printed.text, flag=_marks(count, *marks))
    # A figure of the pass rate, which the page's column rules record the cell under.
    return forms.of_measure(cell, measure=TRIAL_PASS_NAME, kind="trial")


def _change_cell(
    row: AspectReading,
    campaign: EvalCampaign,
    readings: CampaignReadings,
    baseline: float,
    forms: PageForms,
    luck: ChangeLuck | None,
    held: Withheld | None,
    bundle: AnalysisContextBundle,
    *,
    stated: bool,
    likely: bool,
) -> TableCell:
    """A candidate's change on one aspect: the level it reads at, then its change from the control's, signed and in
    points at one decimal (``23.0% · +2.5 pts``); the interval its reading was read on, drawn against the margin where
    two or more cases bound it; the reading, and its floors' status where they read otherwise. Where the aspect's
    candidates read different baselines (``stated``), the control's cell is its trials passed, so the cell names its
    own (``from v1's 86.7%``), and its level less that is its change. No figure where an arm has no graded trial there."""
    marks = [_reading_words(row, _cell_words(row, luck, held), luck)]
    if (decides := _decides_instead(bundle, luck)) is not None:
        marks.append(decides)
    strict, _ = _shown_interval(row)
    interval = (luck.range if luck is not None else None) if likely else strict
    if likely and luck is None and held is None and strict is not None:
        # No luck figure, so the engine's own range is said where the others' likely ranges are drawn.
        ends = forms.interval(TRIAL_PASS_NAME, *strict, kind="trial", change=True).text
        marks = [_reading_words(row, f"{_row_words(row)} ({ends}), luck {LUCK_UNKNOWN}")]
    if (status := _floor_state(row, campaign, readings)) is not None and status != _IMPLIED_FLOOR.get(row.reading):
        marks.append(f"floor {status}")
    if stated:
        marks.append(f"from {readings.control_label}'s {_rate_level(forms, baseline).text}")
    if not min(row.control_cases, row.arm_cases):
        return TableCell(value=None, flag="; ".join(marks))
    figure = _rate_change(forms, row.change)
    level = _rate_level(forms, baseline + row.change)
    change = TableCell(
        value=figure.held,
        unit=figure.unit,
        level=level.held,
        level_text=level.text,
        # Where the change lands, then the change, each in the pass rate's one form.
        value_text=forms.lands_at(level, figure),
        flag="; ".join(marks),
    )
    if interval is not None and min(row.control_cases, row.arm_cases) >= 2:
        # The glyph's ends read as the fold's interval column prints them, beside the figure that carries the unit.
        low_text, high_text = forms.interval(TRIAL_PASS_NAME, *interval, kind="trial", change=True).ends_beside
        change = change.model_copy(
            update={
                "low": interval[0],
                "high": interval[1],
                "low_text": low_text,
                "high_text": high_text,
                "margin": row.margin,
                "zero_line": True,
            }
        )
    # A figure of the pass rate, which the page's column rules record the cell under.
    return forms.of_measure(change, measure=TRIAL_PASS_NAME, kind="trial")


def _floor_state(row: AspectReading, campaign: EvalCampaign, readings: CampaignReadings) -> str | None:
    """Where the rate floors on a row's aspect stand for its candidate, read together as each is read: broken where
    one is, held where every one is, unclear otherwise; None where no rate floor is declared there. A cost floor reads
    no pass rate, so it never marks a change."""
    statuses = [
        status.status
        for status in readings.floors
        if status.aspect == row.aspect
        and status.arm == row.arm
        and (floor := floor_of(campaign.floors, status.floor)) is not None
        and isinstance(floor.clause, RateDrop)
    ]
    if not statuses:
        return None
    if "broken" in statuses:
        return "broken"
    return "held" if all(status == "held" for status in statuses) else "unclear"


def _change_rows(
    readings: CampaignReadings,
    names: AspectNames,
    forms: PageForms,
    lucks: Mapping[tuple[str, str], ChangeLuck | None],
    held: Mapping[tuple[str, str], Withheld | None],
    reports: Mapping[str, Report],
    control: str,
) -> TableBlock:
    """The matrix's readings one row per aspect × candidate, folded: the cases, each arm's passes (or trials answered,
    where nothing graded can fail one) with those nothing graded beside them, the change and the interval it was read
    on, the margin and the reading. ``control`` is the control's variant key."""
    words = rate_words(reports[row.aspect].bundle for row in readings.readings if row.aspect in reports)
    lucky = any(luck is not None for luck in lucks.values())
    # Where a campaign's own figure calls every row, the range drawn is the interval called on: one column holds both.
    apart = any(
        luck is not None and luck.range is not None and luck.range != _shown_interval(row)[0]
        for row in readings.readings
        for luck in [lucks[row.aspect, row.arm]]
    )
    ranged = likely_range_head(
        [luck.adjusted for luck in lucks.values() if luck is not None and luck.range is not None]
    )
    by_luck = [
        TableColumn(key="luck", header=LUCK_HEADER, term="luck"),
        TableColumn(key="so", header=SO_HEADER, term="verdict"),
        *([TableColumn(key="range", header=ranged, term="likely range")] if apart else []),
    ]
    # An interval no luck is read by is still a range the change could be in, unless a margin is what it is read against.
    strict = apart or (not lucky and _on_margin(readings))
    called = (
        CALLED_INTERVAL
        if strict
        else ranged
        if lucky
        else likely_range_head(
            [
                None if row.p_holm is None else readings.family_size
                for row in readings.readings
                if row.interval is not None
            ]
        )
    )
    columns = [
        TableColumn(key="aspect", header="Aspect", term="aspect"),
        TableColumn(key="arm", header="Arm"),
        TableColumn(key="cases", header="Cases", term="cases"),
        TableColumn(key="control", header=f"▸ {readings.control_label}", term="control"),
        TableColumn(key="passed", header=f"Arm {words.verb}", term=words.term),
        TableColumn(key="change", header="Change", term="change"),
        *(by_luck if lucky else []),
        TableColumn(key="interval", header=called, term="interval" if strict else "likely range"),
        TableColumn(key="margin", header="Margin (pts)", term="margin"),
        TableColumn(key="reading", header=CALLED_HEADER if lucky else "Reading"),
    ]

    def points(interval: tuple[float, float] | None) -> TableCell | None:
        if interval is None:
            return None
        ends = forms.interval(TRIAL_PASS_NAME, interval[0], interval[1], kind="trial", change=True).text
        return forms.of_measure(TableCell(value=ends), measure=TRIAL_PASS_NAME, kind="trial")

    rows = []
    for row in readings.readings:
        interval, _ = _shown_interval(row)
        luck, unjudged = lucks[row.aspect, row.arm], held[row.aspect, row.arm]
        bundle = reports[row.aspect].bundle if row.aspect in reports else None
        change = _rate_change(forms, row.change)
        rows.append(
            table_row(
                {
                    "aspect": names.cell(row.aspect),
                    "arm": row.arm_label,
                    "cases": forms.count_cell(min(row.control_cases, row.arm_cases)),
                    "control": _counted(bundle, control, row.control_passed, row.control_trials, row.control_cases),
                    "passed": _counted(bundle, row.arm, row.arm_passed, row.arm_trials, row.arm_cases),
                    # Signed and in points, as the matrix cell reads it.
                    "change": forms.of_measure(
                        TableCell(value=change.held, unit=change.unit, value_text=change.text),
                        measure=TRIAL_PASS_NAME,
                        kind="trial",
                    )
                    if min(row.control_cases, row.arm_cases)
                    else None,
                    **(
                        {
                            **({"range": points(luck.range if luck is not None else None)} if apart else {}),
                            "luck": luck.figure if luck is not None else LUCK_UNKNOWN,
                            "so": luck.said if luck is not None else unjudged.short if unjudged else _row_words(row),
                        }
                        if lucky
                        else {}
                    ),
                    "interval": points(interval),
                    "margin": None if row.margin is None else _declared_cell(forms, row.margin),
                    "reading": _reading_words(
                        row,
                        (unjudged.head if lucky else unjudged.short)
                        if unjudged is not None
                        else CALLED_WORDS["not_separated"]
                        if lucky
                        and row.margin is None
                        and (_undecided(row) or (luck is not None and not luck.lead and row.reading == "unclear"))
                        else _row_words(row),
                        None if luck is None or luck.lead else luck,
                    ),
                }
            )
        )
    return TableBlock(
        section="scorecard",
        name="aspects",
        title="By aspect, arm by arm",
        columns=columns,
        rows=rows,
        order="aspect by aspect, each arm against the control",
        total_rows=len(rows),
        details=True,
    )


def _rig_line(aspect: str, what: str, rig: str) -> str:
    """Which test setup a row's change and interval were read under, where the arms ran under several."""
    return (
        f"On {aspect}, {what} and its interval are read under test setup {short_digest(rig)}, the first both ran "
        "under; the pass counts are over every setup."
    )


def _level_lines(
    read: Sequence[tuple[RangeKind, int | None, float]],
    readings: CampaignReadings,
    forms: PageForms,
    unkept: Sequence[_Unkept],
    names: AspectNames,
    reports: Mapping[str, Report],
) -> list[str]:
    """How the page's ranges are read and how often anything is called wrongly: the level of each kind of range (``read``),
    which this paragraph alone states, and why it is above a plain interval's where no other comparison is the reason; then
    the error rate. The level of a row no worse than the margin is :func:`_within_lines`'s. One
    sentence each, every one a whole template. Where the looks taken are not shown to hold that rate on some aspect
    (``unkept``, :func:`_unkept`), no rate is stated: the level is, with its condition (:func:`_plan_lines`). Nor is one
    where what is compared was chosen after some aspect's results; where comparisons joined after the first read, it is
    the higher rate that comes to, and why (``VersionsCounted.called_at_most``)."""
    size = readings.family_size
    lines = [said] if (said := range_levels(read)) else []
    above = [level for kind, _, level in read if kind == "alone"]
    if above and _told_apart(forms, max(above)) > _told_apart(forms, INTERVAL_LEVEL):
        lines.append(
            f"The {_level_text(forms, max(above))} is above {_level_text(forms, INTERVAL_LEVEL)} because a look may spend "
            f"only its part of the {_level_text(forms, readings.alpha)} chance of a false call."
        )
    if unkept:
        guarantee = joint_guarantee(readings.alpha, size)
        level = (
            _level_text(forms, 1 - readings.alpha)
            if guarantee is None
            else FAMILY_LEVEL_TEMPLATE.format(joint=_level_text(forms, guarantee[0]), size=guarantee[1])
        )
        lines += _plan_lines(level, unkept, names)
    elif size:
        lines.append(_rate_promised(readings, reports, forms, "shown better or worse"))
    return lines


def _rate_promised(readings: CampaignReadings, reports: Mapping[str, Report], forms: PageForms, called: str) -> str:
    """How often luck alone would have the campaign call anything (``called``), over every comparison it is decided on: its
    alpha, or, where comparisons joined after the first read, the higher rate that comes to, and why
    (``VersionsCounted.called_at_most``). None is known where what is compared was chosen after the results."""
    bundles = [report.bundle for report in reports.values()]
    if any(chosen_after_results(bundle.reading_scope.late_criteria) for bundle in bundles):
        return rate_unknown("chosen")
    more = next(
        (held.called_at_most for one in bundles if (held := one.versions_counted) and held.called_at_most), None
    )
    return (
        f"If the versions behave alike on every case, the chance that anything is wrongly {called} is at "
        f"most {_level_text(forms, more or readings.alpha)}.{f' {COUNTED_SINCE}' if more else ''}"
    )


class _Unkept(NamedTuple):
    """An aspect on which the campaign's calls are not shown to hold their level over its looks.

    :ivar aspect: The aspect.
    :ivar plan: Why.
    :ivar readings: What the page calls the readings behind it: those read by a test not shown to keep the level, or, past
        the plan or with looks uncounted, every one the aspect is decided on.
    """

    aspect: str
    plan: UnkeptPlan
    readings: tuple[str, ...]


def _unkept(readings: CampaignReadings, reports: Mapping[str, Report]) -> list[_Unkept]:
    """Each aspect on which the campaign's calls are not shown to hold their level over its looks, as page one says of it
    (:func:`~threetears.evals.analysis.promise.promise_unshown`), with the readings behind it, a cost's or a time's among
    them. The campaign is decided on every aspect together, so one aspect not shown is its level not shown."""
    found = []
    for aspect in readings.aspects:
        if aspect not in reports:
            continue
        bundle = reports[aspect].bundle
        if (plan := promise_unshown(bundle)) is None:
            continue
        noun = rate_words([bundle]).noun
        called = [
            (
                noun if one.reading == "trial" or one.whole_pass else _reading_named(bundle, one),
                one.basis,
            )
            for family in bundle.multiple_comparisons.families
            for one in family.comparisons
            if one.held_back != "late" and one.basis is not None and one.basis != "identical"
        ]
        # Pairs of arms with no control are in no family; each is a pass rate's.
        behind = dict.fromkeys(name for name, test in called if test in plan.tests)
        found.append(_Unkept(aspect, plan, tuple(behind) or (noun,)))
    return found


def _reading_named(bundle: AnalysisContextBundle, comparison: FamilyComparison) -> str:
    """What the page calls the reading a comparison is of."""
    if comparison.reading == "judged":
        return judged_name(comparison.name, bundle.judged_label(comparison.name))
    return measure_name_of(bundle, comparison.name)


def _plan_lines(
    level: str,
    unkept: Sequence[_Unkept],
    names: AspectNames,
) -> list[str]:
    """The plan's ``level`` with its condition (``plan_condition``), one per reason and count, naming the readings behind
    it as each aspect's page names them."""
    grouped: dict[tuple[str, int | None, bool], tuple[UnkeptPlan, list[str]]] = {}
    for aspect, plan, behind in unkept:
        grouped.setdefault((plan.why, plan.taken, plan.at_least), (plan, []))[1].extend(
            f"{reading} on {names(aspect)}" for reading in behind
        )
    return [plan_condition(level, plan, named) for plan, named in grouped.values()]


def _within_lines(readings: CampaignReadings, names: AspectNames, forms: PageForms) -> list[str]:
    """Where a row reads no worse than the margin, or is shown worse and within it, the level that was read at and why it
    needs no correction over the rows; where
    such a row's interval sits above zero, that it is still no gain shown, naming each such row."""
    inside = [row for row in readings.readings if row.within_margin and row.reading in ("within_margin", "worse")]
    if not inside:
        return []
    within = [row for row in inside if row.reading == "within_margin"]
    levels = dict.fromkeys(_level_text(forms, _margin_level(row)) for row in inside)
    lines = [
        f"A row no worse than the margin reads {_listed(list(levels))}, uncorrected: an arm is no worse only where "
        "it holds on every asked aspect at once."
    ]
    clearing = [
        f"{row.arm_label} on {names(row.aspect)}"
        for row in within
        if row.within_interval is not None and row.within_interval[0] > 0
    ]
    if clearing:
        lines.append(
            f"Where such an interval sits above zero, as for {_listed(clearing)}, that is not a gain shown: a gain "
            "is read on the corrected interval, which reaches zero."
        )
    return lines


def _listed(items: Sequence[str]) -> str:
    """Items in a sentence: ``a``, ``a and b``, ``a, b and c``."""
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def _unread_lines(
    campaign: EvalCampaign, readings: CampaignReadings, names: AspectNames, reports: Mapping[str, Report]
) -> list[str]:
    """An aspect where only one side ran, read arm by arm, and one where nothing graded can fail a trial, which has no
    pass rate to read."""
    lines: list[str] = []
    unchecked = set()
    for line, label in zip(
        _no_pass_rate_lines(campaign, reports, names), _unchecked_aspects(campaign, reports), strict=True
    ):
        lines.append(line)
        unchecked.add(label)
    for aspect in campaign.aspects:
        if aspect.label in unchecked:
            continue
        rows = readings.on_aspect(aspect.label)
        held_here = [held for held in readings.answer_splits if held.aspect == aspect.label]
        split = [held.arm_label for held in held_here if held.coordinate == "served_model"]
        defined = [held.arm_label for held in held_here if held.coordinate == "measure_definition"]
        if split:
            # Both sides ran: what withholds the rows is an arm read per answering model, which the warning names.
            lines.append(
                f"{names(aspect.label)} is not compared: {_listed(split)}'s results there were answered by more than "
                "one model, or by one no response named, so they are read per model and no row is read for the arm."
            )
        elif defined:
            # Both sides ran: what withholds the rows is a host measure's definition, which the warning names.
            lines.append(
                f"{names(aspect.label)} is not compared: {_listed(defined)}'s runs there were not read under one "
                "recorded definition of each host measure shared with the control, so no row is read for the arm."
            )
        elif not rows:
            lines.append(f"{names(aspect.label)} holds the runs of one side only, so its figures are read arm by arm.")
    return lines


def _unchecked_aspects(campaign: EvalCampaign, reports: Mapping[str, Report]) -> list[str]:
    """The aspects nothing graded can fail a trial on
    (:func:`~threetears.evals.analysis.bundle.trials.holds_a_check`), by label, in the campaign's order."""
    return [
        aspect.label
        for aspect in campaign.aspects
        if aspect.label in reports and not holds_a_check(reports[aspect.label].bundle)
    ]


def _no_pass_rate_lines(campaign: EvalCampaign, reports: Mapping[str, Report], names: AspectNames) -> list[str]:
    """A line for each aspect with no pass rate to read, since nothing graded can fail a trial there: a pass rate would
    count every answered trial as passed, so no row or pair reads one; where an arm failed to answer some trial, the
    rate read is the share of trials each arm answered, and the line says that is what it compares."""
    return [
        f"{names(label)} has no pass rate: no grader there says pass or fail, so "
        + (
            "what its row compares is how often each arm answered."
            if reads_answered(reports[label].bundle)
            else "its readings are read on their own."
        )
        for label in _unchecked_aspects(campaign, reports)
    ]


@dataclass(frozen=True)
class _Sizing:
    """One unclear reading to settle: the aspect, the arm, what settling it shows, the rate that decides the count
    (None where none can be named), why it is unclear, the projection (None where nothing can be projected), and
    whether it is a floor's."""

    aspect: str
    arm: str
    shows: str
    decided_by: str | None
    why: str
    projection: SampleProjection | None
    floor: bool = False


def settle_blocks(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    reports: Mapping[str, Report],
    *,
    names: AspectNames,
    forms: PageForms,
) -> list[ReportBlock]:
    """One table of what would settle each unclear reading of a change, aspect by aspect and arm by arm: a row left
    unclear against its margin, read on the pass rate alone; and each rate floor left unclear, read on every rate its
    clause names, joining each rate's count side by side as the aspect's own floor table does. Each count is the total
    independent cases, not cases to add, at which four runs in five would show it, if the arms do not differ and if
    they differ as observed, sized by the one rule every size of a pass rate is
    (:func:`~threetears.evals.analysis.floors.project_rate`), so it is the count the settle keys state for the same
    reading. So the two counts on one arm and
    aspect differ only where the floor reads other rates than the pass rate alone (every rate, or a check it names) or
    reads them against other points than the margin; where a floor's count is the row's own (the pass rate decides
    it, at the margin's points, to the same counts), the two are one row, saying both. The floor's row names the
    rate deciding its as-observed count; its no-difference count may be another rate's. A row on an aspect with no
    margin has nothing to show it within, and a settled reading nothing left to show, so neither is a row here.

    :param campaign: The campaign, a change.
    :param readings: What code read off it.
    :param reports: Each aspect's own page, by its label, whose evidence a floor's count is read from.
    :param names: What the page calls each aspect.
    :param forms: The page's forms.
    :return: The table and its note; nothing where no reading is to settle.
    """
    sizings = [sizing for row in readings.readings for sizing in _sizings(row, campaign, readings, reports, forms)]
    # A floor on an aspect no row reads (nothing graded there can fail a trial, and every arm answered) is sized on
    # its own: the aspect has no rate, but the floor reads rates of its own, a cost or a check it names.
    rowed = {(row.aspect, row.arm) for row in readings.readings}
    unrowed = list(dict.fromkeys((status.aspect, status.arm, status.arm_label) for status in readings.floors))
    sizings += [
        sizing
        for aspect, arm, label in unrowed
        if (aspect, arm) not in rowed and aspect in reports
        for sizing in _floor_sizings(aspect, arm, label, None, campaign, readings, reports[aspect].bundle, forms)
    ]
    if not sizings:
        return []
    words = rate_words(reports[sizing.aspect].bundle for sizing in sizings if sizing.aspect in reports)
    # The arm and both counts lead, so a frame as narrow as a host's (688 px) shows them without scrolling; the
    # aspect, what settling shows and why it is unclear follow, the last in words that wrap.
    columns = [
        TableColumn(key="arm", header="Arm"),
        TableColumn(key="none", header="If no difference"),
        TableColumn(key="observed", header="If as observed"),
        TableColumn(key="aspect", header="Aspect", term="aspect"),
        TableColumn(key="shows", header="To show"),
        TableColumn(key="decided_by", header="Decided by", term="reading"),
        TableColumn(key="why", header="Why unclear"),
    ]
    rows = [
        table_row(
            {
                "aspect": names.cell(sizing.aspect),
                "arm": sizing.arm,
                "shows": sizing.shows,
                "decided_by": sizing.decided_by,
                "why": sizing.why or None,
                "none": None
                if sizing.projection is None
                else projected_cell(sizing.projection, sizing.projection.if_none, forms=forms),
                "observed": None
                if sizing.projection is None
                else projected_cell(sizing.projection, sizing.projection.if_observed, forms=forms),
            }
        )
        for sizing in sizings
    ]
    return [
        TableBlock(
            section="scorecard",
            name="to_settle",
            title="To settle",
            columns=columns,
            rows=rows,
            order=f"as the matrix, each arm's reading on {words.noun} before its floors",
            total_rows=len(rows),
        ),
        DisclosureBlock(section="scorecard", source="comparisons", text=_settle_note(sizings, names, words)),
    ]


def _sizings(
    row: AspectReading,
    campaign: EvalCampaign,
    readings: CampaignReadings,
    reports: Mapping[str, Report],
    forms: PageForms,
) -> list[_Sizing]:
    """What would settle a row open against its margin, then each rate floor on its aspect left unclear for
    its arm, each counted as the aspect's own page counts it."""
    found: list[_Sizing] = []
    own: _Sizing | None = None
    bundle = reports[row.aspect].bundle
    if row.margin is not None and (row.reading == "unclear" or margin_open(row)):
        # The reason read again with its figures as numbers, so it reads in this page's forms as the floors' rows
        # below do; the frozen text the readings carry is the fingerprint's, not the page's.
        why = forms.said(reading_reason(row, bundle, control_label=readings.control_label))
        own = _Sizing(
            aspect=row.aspect,
            arm=row.arm_label,
            shows=f"no worse than the {forms.declared(row.margin).text}-point margin",
            decided_by=rate_words([bundle]).heading,
            why=reason_words(why) or "",
            projection=reading_projection(row, bundle),
        )
        found.append(own)
    return _floor_sizings(row.aspect, row.arm, row.arm_label, row, campaign, readings, bundle, forms, found=found)


def _floor_sizings(
    aspect: str,
    arm: str,
    arm_label: str,
    row: AspectReading | None,
    campaign: EvalCampaign,
    readings: CampaignReadings,
    bundle: AnalysisContextBundle,
    forms: PageForms,
    *,
    found: list[_Sizing] | None = None,
) -> list[_Sizing]:
    """What would settle each rate floor on ``aspect`` left unclear for ``arm``, after ``found`` (the row's own
    sizing, where the arm has a row there): a floor whose count is the row's own joins its row, as one quantity is one
    row; on an aspect with no row (``row`` None), each floor is sized alone."""
    found = list(found or [])
    own = found[0] if found and not found[0].floor else None
    control = readings.control
    if control is None:
        return found
    figures = floor_readings(bundle, control, arm, check_names=bundle.named_checks())
    per_case = case_cost_usd(bundle, (control, arm))
    for status in readings.floors:
        floor = floor_of(campaign.floors, status.floor)
        if status.aspect != aspect or status.arm != arm or status.status != "unclear" or floor is None:
            continue
        clause = floor.clause
        if not isinstance(clause, RateDrop):
            continue
        verdict = read_floor(floor, figures, control=readings.control_label, candidate=arm_label)
        # One source for the count and the rate deciding it: where any unclear rate cannot be projected, neither is.
        rates = rate_projections(verdict, per_case_usd=per_case)
        deciding = None if rates is None else _deciding_rate(rates)
        projection = None if rates is None else reduce(SampleProjection.joined, (one for _, one in rates))
        if (
            own is not None
            and row is not None
            and row.margin is not None
            and deciding is not None
            and deciding.rate.measure is None
            and clause.max_points == row.margin
            and own.projection is not None
            and projection == replace(own.projection, new_campaign=False)
        ):
            # The floor's count is the row's own: the pass rate, at the margin's points, over the same cases. One
            # quantity is one row, saying both what it shows and that the floor holds.
            found[found.index(own)] = replace(
                own,
                shows=(
                    f"no worse than the {forms.declared(row.margin).text}-point margin, and the "
                    f"{forms.declared(clause.max_points).text}-point floor holds"
                ),
            )
            own = None
            continue
        found.append(
            _Sizing(
                aspect=aspect,
                arm=arm_label,
                shows=f"the {forms.declared(clause.max_points).text}-point floor holds",
                decided_by=None if deciding is None else _rate_words(deciding, rate_words([bundle])),
                why=reason_words(forms.said(verdict.reason if deciding is None else deciding.reason)) or "",
                projection=projection,
                floor=True,
            )
        )
    return found


def _deciding_rate(rates: Sequence[tuple[RateVerdict, SampleProjection]]) -> RateVerdict:
    """Of a floor's unclear rates and their projections (:func:`~threetears.evals.analysis.floors.
    rate_projections`), the one deciding the floor's as-observed count, the column a decision reads first: the one
    needing the most there, then with no difference, the first of equals."""
    best, chosen = rates[0]
    for rate, projection in rates[1:]:
        if _more(projection.if_observed, chosen.if_observed) or (
            projection.if_observed == chosen.if_observed and _more(projection.if_none, chosen.if_none)
        ):
            best, chosen = rate, projection
    return best


def _more(need: CasesNeeded, than: CasesNeeded) -> bool:
    """Whether ``need`` asks strictly more than ``than``, as two floors' needs are weighed (:meth:`CasesNeeded.most`,
    which keeps the first of equals)."""
    return need != than and than.most(need) == need


def _rate_words(rate: RateVerdict, words: RateWords = PASS_WORDS) -> str:
    """A rate a floor reads, as the sizing table names it: the aspect's rate of trials by ``words`` (``Pass rate``, or
    ``Answered`` where nothing graded can fail a trial), or the check's or dimension's own name."""
    return words.heading if rate.rate.measure is None else rate.rate.name


def _whose_cases(sizings: Sequence[_Sizing], names: AspectNames) -> str:
    """What each count under To settle is the cases of: a whole run of this campaign, or a new one where only that can read the
    margin (:attr:`~threetears.evals.analysis.floors.SampleProjection.new_campaign`), naming the aspects where some of the
    table's can still be read here."""
    counted = [one for one in sizings if one.projection is not None and one.projection.counts()]
    anew = [one for one in counted if one.projection is not None and one.projection.new_campaign]
    if anew and len(anew) == len(counted):
        return f"Each count is the cases a run needs {_NEW_CAMPAIGN}, since this one can no longer settle the margin."
    said = "Each count is the cases a run needs in all, not cases to add."
    if not anew:
        return said
    aspects = {one.aspect for one in sizings}
    on = f" on {_listed(list(dict.fromkeys(names(one.aspect) for one in anew)))}" if len(aspects) > 1 else ""
    return f"{said} A count against the margin{on} is one {_NEW_CAMPAIGN}, since this one can no longer settle it."


def _settle_note(sizings: Sequence[_Sizing], names: AspectNames, words: RateWords = PASS_WORDS) -> str:
    """The sentences under the sizing table, each said only where a row needs it: what a count is (:func:`_whose_cases`)
    and how often a run of it settles, what each side assumes, why a floor's count can exceed the pass rate's, what
    ``none would``, ``re-run the lost trials``, ``record the checks`` and ``a new comparison`` mean, and how rough a count
    is."""
    needs = [
        need
        for sizing in sizings
        if sizing.projection is not None
        for need in (sizing.projection.if_none, sizing.projection.if_observed)
    ]
    floors = any(sizing.floor for sizing in sizings)
    said = [
        f"{_whose_cases(sizings, names)} Four runs in five of that many rule out a drop past the margin or the floor's "
        "points.",
        "The no-difference count assumes the arms truly do not differ, and the as-observed count that they differ as "
        "this run saw.",
    ]
    if floors:
        said.append(
            f"A floor reads every rate its clause names, so its count can need more than {words.noun}'s: it is the "
            "count for the rate that needs most."
        )
    if any(need.least for need in needs):
        said.append(AT_LEAST)
    if any(need.kind == "never" for need in needs):
        said.append(
            'A "none would" means the observed drop is already past it, so only a change to the arm could show it '
            "within."
        )
    if any(need.kind == "lost" for need in needs):
        said.append('A "re-run the lost trials" means only the lost trials keep the interval open.')
    if any(need.kind == "unread" for need in needs):
        said.append(
            'A "record the checks" means only the trials not read on every check keep it open, those that failed before '
            "they could be read among them: more cases alike would leave it open too."
        )
    if any(need.kind == "disagree" for need in needs):
        said.append(
            'A "new comparison" means the earlier cases and the later ones show different changes, which adding more cannot '
            "settle."
        )
    said += [
        "A count is rough: it assumes new cases vary as these did and lose no trial, and it would not show an arm "
        "better.",
        "Repeats of a case narrow an interval far less than new cases.",
    ]
    return " ".join(said)


# =============================================================================
# Every kind: what each aspect's fold says, and the campaign's verdict line
# =============================================================================


def aspect_shows(
    readings: CampaignReadings,
    aspect: str,
    *,
    bundle: AnalysisContextBundle | None = None,
    line: VerdictLine | None = None,
) -> str:
    """What code read on one aspect, beside its fold's heading, by the campaign's kind: ``v2 shown worse``, ``alpha
    ahead of beta``, ``alpha misses a bar``, ``reply passed 40 of 40 trials on 20 cases``. Where every arm ties on the
    pass rate (:func:`~threetears.evals.analysis.report.verdict.arms_tie_on_pass_rate`) no tied row or pair is what it
    shows, as none is the lead: a choice, read on the pass rate alone, shows plainly that nothing separates its arms
    (``the evidence leaves C, R-ground and Bad undecided``); a change shows what the aspect's own verdict line decides,
    the campaign's lead on it (``Reply cites policy check: Bad shown worse than C``).

    :param readings: What code read off the campaign.
    :param aspect: The aspect's label.
    :param bundle: The aspect's evidence, which a measurement's pass count is read off
        (:func:`measured_figure`), and whether the arms tie on the pass rate; a measurement's words need it.
    :param line: The aspect's own verdict line, as its page and the campaign's lead read it (``aspect_verdict`` over
        its graders' order), which a change whose arms tie on the pass rate shows; None elsewhere.
    :return: The words.
    :raises ValueError: A measurement's words asked for with no ``bundle``, or a change whose arms tie on the pass rate
        asked for with no ``line``.
    """
    if (
        bundle is not None
        and not holds_a_check(bundle)
        and not readings.on_aspect(aspect)
        and not any(pair.aspect == aspect for pair in readings.pairs)
    ):
        # Nothing it grades can fail a trial and no row compares the arms' answering, so it has no rate to show, as its
        # own verdict line says: an arm that answered no case says that, one that failed to answer some how many it
        # answered, since no grader read an answer it did not give.
        labels = readings.arm_labels()
        said: list[str] = []
        for board in bundle.scoreboard:
            if unread_arms(bundle.cells, board.variant_key):
                # Split across cells, it has no one count to say, as its verdict line says.
                continue
            count = pass_count(bundle, board)
            label = labels.get(board.variant_key, board.variant_key)
            if count.none_answered:
                said.append(passed_clause(label, count))
            elif sum(board.failed.values()):
                said.append(passed_clause(label, count, verb="answered"))
        answered_some = any(not pass_count(bundle, board).none_answered for board in bundle.scoreboard)
        return "; ".join([*said, *(["no grader here says pass or fail"] if answered_some or not said else [])])
    if readings.kind == "choice":
        paired = [
            label for pair in readings.pairs if pair.aspect == aspect for label in (pair.first_label, pair.second_label)
        ]
        if bundle is not None and arms_tie_on_pass_rate(bundle) and paired and read_past_plan(bundle) is None:
            # Every arm passed the same count of the same trials, and a choice reads its arms on nothing else: no pair
            # can separate them, so the aspect says it of them all at once, each pair staying in its table as data.
            return all_alike(list(dict.fromkeys(paired)))
        return pairs_words(readings, aspect, bundle) or "not compared"
    if readings.kind == "measurement":
        missed = [status.arm_label for status in readings.missed_bars() if status.aspect == aspect]
        if missed:
            return f"{', '.join(dict.fromkeys(missed))} misses a bar"
        if bundle is None:
            raise ValueError(f"a measurement's words on {aspect!r} are its pass count, read off the aspect's bundle")
        # The arm's pass count, as the lead states it, so no fold opens on a bare word.
        figures = [
            figure
            for reading in readings.measures
            # ``passed``: the trials' own pass rate, as the readings key it.
            if reading.aspect == aspect and reading.measure == "passed"
            if (figure := measured_figure(reading, bundle)) is not None
        ]
        return "; ".join(figures) or "measured"
    rows = readings.on_aspect(aspect)
    if not rows:
        return "not compared"
    if bundle is not None and arms_tie_on_pass_rate(bundle):
        if line is None:
            raise ValueError(
                f"a change whose arms tie on the pass rate on {aspect!r} shows its verdict line's decisions"
            )
        # No tied row is what the aspect shows, as none is its lead: what its verdict line decides, as a clause.
        if line.decisions:
            return "; ".join(as_clause(decision) for decision in line.decisions)
    lucks = {row.arm: row_luck(row, bundle, readings.control) if bundle is not None else None for row in rows}
    held = {row.arm: row_held(row, bundle, readings.control) if bundle is not None else None for row in rows}
    instead = next((clause for row in rows if (clause := _decides_instead(bundle, lucks[row.arm])) is not None), None)
    return "; ".join([_rows_sentence(rows, readings.control_label, lucks, held), *([instead] if instead else [])])


def _rows_sentence(
    rows: Sequence[AspectReading],
    control: str,
    lucks: Mapping[str, ChangeLuck | None],
    held: Mapping[str, Withheld | None],
) -> str:
    """An aspect's rows as one sentence says them: the arms the evidence leaves undecided in one clause
    (``the evidence leaves v2, v3 or v4 against v1 undecided``, :func:`~threetears.evals.analysis.style.left_undecided`),
    a lead's apart from an asked reading's, where they hold no luck figure; then each row its luck says or the strict
    test decided (``v5 shown better``), the clauses apart by semicolons, never one undecided clause repeated per arm."""

    def left(row: AspectReading) -> bool:
        return _undecided(row) and lucks[row.arm] is None and held[row.arm] is None

    clauses: list[str] = []
    for confirmatory in (True, False):
        undecided = [row.arm_label for row in rows if left(row) and row.confirmatory is confirmatory]
        if undecided:
            lead = "" if confirmatory else ", a lead" if len(undecided) == 1 else ", each a lead"
            clauses.append(left_undecided(undecided, control) + lead)
    decided = [
        _reading_words(row, row_sentence(row, control, luck=lucks[row.arm], held=held[row.arm]), lucks[row.arm])
        for row in rows
        if not left(row)
    ]
    if decided:
        # A clause with a comma of its own would run into the next arm's.
        clauses.append(("; " if any(", " in clause for clause in decided) else ", ").join(decided))
    return "; ".join(clauses)


def campaign_verdict(
    readings: CampaignReadings,
    aspects: Sequence[str],
    names: AspectNames,
    *,
    bundles: Mapping[str, AnalysisContextBundle] | None = None,
    lines: Mapping[str, VerdictLine] | None = None,
) -> str:
    """The verdict line of a campaign of several aspects, as code writes it: what code read on each aspect, as the
    campaign's page says it beside that aspect's fold, in the campaign's order — ``billing: v2 shown worse; tone: v2
    shown better``. Never the writer's words.

    :param readings: What code read off the campaign.
    :param aspects: The campaign's aspects' labels, in its order.
    :param names: What the page calls each aspect.
    :param bundles: Each aspect's evidence, by its label, which a measurement's words need (:func:`aspect_shows`).
    :param lines: Each aspect's own verdict line, by its label, which a change whose arms tie on the pass rate shows
        (:func:`aspect_shows`); an aspect with none reads its rows.
    :return: The verdict line.
    :raises ValueError: A change whose arms tie on the pass rate has no line.
    """
    held = bundles or {}
    said = lines or {}
    return "; ".join(
        f"{names(aspect)}: {aspect_shows(readings, aspect, bundle=held.get(aspect), line=said.get(aspect))}"
        for aspect in aspects
    )


def pairs_words(readings: CampaignReadings, aspect: str, bundle: AnalysisContextBundle | None) -> str | None:
    """Every pair read on one aspect, as a fold's heading and the page's lead say them, each as a change is said, with its
    luck: ``alpha shown better than gamma (luck 0.9%); no clear difference between alpha and beta (luck 21%)``; None where no
    pair was read there. Where the plan is spent, that none is judged, said once.

    :param readings: What code read off the campaign.
    :param aspect: The aspect's label.
    :param bundle: The aspect's evidence, which says whether nothing is claimed of a pair, and which trials nobody read; None
        where it is not at hand.
    :return: The words, or None.
    """
    said = [_pair_words(pair, readings, bundle) for pair in readings.pairs if pair.aspect == aspect]
    if said and (spent := read_past_plan(bundle)) is not None:
        return f"no pair is judged, since this is read {spent[0]} of a plan of {spent[1]}"
    # A clause with a comma of its own would run into the next pair's.
    return ("; " if any(", " in clause for clause in said) else ", ").join(said) or None


def pair_luck(
    pair: PairReading, readings: CampaignReadings, bundle: AnalysisContextBundle | None = None
) -> ChangeLuck | None:
    """The luck of a pair's gap, read from its higher arm's side: the figure the campaign calls it by, among every pair it is
    decided on, or, for a pair it is not decided on, its own.

    :param pair: The pair.
    :param readings: What code read off the campaign.
    :param bundle: The aspect's evidence; None where it is not at hand.
    :return: The luck; None where the pair was not tested, nothing is claimed of it, or the trials not read on it keep it
        open, so no figure words it.
    """
    decided = pair.p_holm is not None
    luck = pair.p_holm if decided else pair.p
    if luck is None or _pair_held(pair, bundle) is not None or (bundle is not None and open_on_unread(pair, bundle)):
        return None
    return ChangeLuck(
        luck=luck,
        better=True,
        up=True,
        cases=min(pair.first_cases, pair.second_cases),
        over=readings.family_size if decided else None,
        called=pair.ahead is not None,
        adjusted=readings.family_size if decided else None,
        lead=not decided,
        level=pair.change == 0,
    )


def pair_lucks(readings: CampaignReadings, reports: Mapping[str, Report]) -> dict[str, list[ChangeLuck]]:
    """The luck of every pair that holds one (:func:`pair_luck`), by its aspect: what the line that explains luck is read off
    on a page whose arms are compared two by two.

    :param readings: What code read off the campaign.
    :param reports: Each aspect's own page, by its label.
    :return: The lucks; an aspect with none is left out.
    """
    held: dict[str, list[ChangeLuck]] = {}
    for pair in readings.pairs:
        bundle = reports[pair.aspect].bundle if pair.aspect in reports else None
        if (luck := pair_luck(pair, readings, bundle)) is not None:
            held.setdefault(pair.aspect, []).append(luck)
    return held


def _pair_sides(pair: PairReading) -> tuple[str, str]:
    """A pair's arms by name, the higher first."""
    return (pair.first_label, pair.second_label) if pair.change >= 0 else (pair.second_label, pair.first_label)


def _pair_held(pair: PairReading, bundle: AnalysisContextBundle | None) -> Withheld | None:
    """That nothing is claimed of a pair, and why, as :func:`row_held` says it of a row; None for one that is judged."""
    return None if bundle is None else not_judged(arms_withheld(bundle, pair.first, pair.second))


def pair_levels(
    pair: PairReading, bundle: AnalysisContextBundle, forms: PageForms
) -> tuple[tuple[str, str] | None, int | None]:
    """The rates of a pair's two arms that its change is read from, as :func:`row_levels` gives a row's: over the cases both
    ran, where one of them ran more, which the matrix's rates count too.

    :param pair: The pair.
    :param bundle: Its aspect's evidence.
    :param forms: The page's forms.
    :return: The first arm's rate and the second's, None where either ran no trial; and how many cases both ran, None where
        each arm's rate is over all of its own.
    """
    if not (pair.first_trials and pair.second_trials):
        return None, None
    # Read the first in key order as the control, as the campaign's pairs are.
    low, high = sorted((pair.first, pair.second))
    rate = aspect_pass_rate(bundle, low, high)
    shares = None if rate is None or rate.samples is None else dict(zip((low, high), rate.samples, strict=True))
    if rate is None or shares is None or not all(shares.values()):
        pooled = (
            _rate_level(forms, 100 * pair.first_passed / pair.first_trials).text,
            _rate_level(forms, 100 * pair.second_passed / pair.second_trials).text,
        )
        return pooled, None
    first, second = (
        _rate_level(forms, 100 * math.fsum(shares[key]) / len(shares[key])).text for key in (pair.first, pair.second)
    )
    both = len(shares[pair.first]) if rate.paired else None
    return (first, second), both if both is not None and both < max(pair.first_cases, pair.second_cases) else None


def _pair_words(pair: PairReading, readings: CampaignReadings, bundle: AnalysisContextBundle | None) -> str:
    """A pair as a sentence says it: ``alpha shown better than beta (luck 0.9%)``, ``the evidence leaves alpha and beta
    undecided``, ``alpha and beta not judged (added after the first results)``."""
    if (held := _pair_held(pair, bundle)) is not None:
        return f"{pair.first_label} and {pair.second_label} {held.aside}"
    if (luck := pair_luck(pair, readings, bundle)) is None:
        return left_undecided([pair.first_label], pair.second_label)
    return luck.beside(luck.clause(*_pair_sides(pair), figure=False))


# =============================================================================
# A choice: the matrix of arms, every pair folded, and the frontier
# =============================================================================

#: What a choice's notes say once: the one family, and that shown better is a reading.
CHOICE_NOTE = (
    "A pair is read both ways at once, so every pair on every aspect is one family, corrected together. An arm is "
    "shown better only where the gap is shown to be more than luck, which is a reading, not a pick."
)


def pair_blocks(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    reports: Mapping[str, Report],
    *,
    names: AspectNames,
    forms: PageForms,
) -> list[ReportBlock]:
    """A choice's scorecard: the matrix of aspects × arms, each cell the arm's pass rate and the arms it is shown better
    than; every pair folded under it, each arm's passes, the difference with its interval, how often luck alone would do
    this, and what it comes to; then the lines that change how a row reads.

    :param campaign: The campaign, a choice.
    :param readings: What code read off it.
    :param reports: Each aspect's own page, by its label.
    :param names: What the page calls each aspect.
    :param forms: The page's forms.
    :return: The matrix, the pairs and their lines.
    :raises ValueError: An equal-weight cell cannot be placed: its arm has no column, its unit is not its column's, or
        no matrix is laid out.
    """
    words = rate_words(reports[pair.aspect].bundle for pair in readings.pairs if pair.aspect in reports)
    columns = [
        TableColumn(key="aspect", header="Aspect", term="aspect"),
        TableColumn(key="first", header="First arm"),
        TableColumn(key="second", header="Second arm"),
        TableColumn(key="cases", header="Cases", term="cases"),
        TableColumn(key="first_passed", header=f"First {words.verb}", term=words.term),
        TableColumn(key="second_passed", header=f"Second {words.verb}", term=words.term),
        TableColumn(key="change", header="Change (pts)", term="change"),
        TableColumn(
            key="interval",
            header=likely_range_head(
                [None if pair.p_holm is None else readings.family_size for pair in readings.pairs if pair.interval]
            ),
            term="likely range",
        ),
        TableColumn(key="luck", header=LUCK_HEADER, term="luck"),
        TableColumn(key="ahead", header=SO_HEADER, term="verdict"),
    ]
    rows: list[dict[str, TableCell]] = []
    for pair in readings.pairs:
        change = _rate_change(forms, pair.change)
        bundle = reports[pair.aspect].bundle if pair.aspect in reports else None
        held = _pair_held(pair, bundle)
        luck = pair_luck(pair, readings, bundle)
        said = UNDECIDED if luck is None else luck.verdict(_pair_sides(pair)[0])
        cells = table_row(
            {
                "aspect": names.cell(pair.aspect),
                "first": pair.first_label,
                "second": pair.second_label,
                "cases": forms.count_cell(min(pair.first_cases, pair.second_cases)),
                "first_passed": _counted(bundle, pair.first, pair.first_passed, pair.first_trials, pair.first_cases),
                "second_passed": _counted(
                    bundle, pair.second, pair.second_passed, pair.second_trials, pair.second_cases
                ),
                "change": None,
                "interval": None
                if pair.interval is None
                else forms.interval(TRIAL_PASS_NAME, *pair.interval, kind="trial", change=True).text,
                "luck": LUCK_UNKNOWN if luck is None else luck.figure,
                "ahead": held.short if held is not None else said,
            }
        )
        # Signed, as every other change on the page reads: a pair is direction-free, so an unsigned 5.0 would read as a
        # magnitude. Bare under the column's ``(pts)``, its glyph's ends as the interval column prints them.
        if not min(pair.first_cases, pair.second_cases):
            cells["change"] = TableCell(value=None)
        elif pair.interval is None:
            cells["change"] = TableCell(value=change.held, value_text=change.digits)
        else:
            low_text, high_text = forms.interval(TRIAL_PASS_NAME, *pair.interval, kind="trial", change=True).ends_beside
            cells["change"] = TableCell(
                value=change.held,
                value_text=change.digits,
                low=pair.interval[0],
                high=pair.interval[1],
                low_text=low_text,
                high_text=high_text,
                zero_line=True,
            )
        rows.append(cells)
    blocks: list[ReportBlock] = []
    if readings.pairs:
        blocks.append(_choice_matrix(campaign, readings, reports, names, forms))
    else:
        _no_equal_weight_row(campaign, readings, reports, "no pair of arms was read on any aspect")
    unchecked = _no_pass_rate_lines(campaign, reports, names)
    if not readings.pairs and len(unchecked) == len(campaign.aspects):
        # No aspect has a pass rate to pair the arms on: each says so, and no table of pairs stands empty.
        return [*blocks, *(DisclosureBlock(section="scorecard", source="comparisons", text=line) for line in unchecked)]
    blocks.append(
        TableBlock(
            section="scorecard",
            name="pairs",
            title="By aspect, pair by pair",
            columns=columns,
            rows=rows,
            order="aspect by aspect, each pair of arms in the campaign's order",
            total_rows=len(rows),
            details=True,
        )
    )
    read: list[tuple[RangeKind, int | None, float]] = [
        ("decided" if readings.family_size > 1 else "alone", readings.family_size, pair.confidence)
        if pair.p_holm is not None
        else ("lead", None, pair.confidence)
        for pair in readings.pairs
        if pair.confidence is not None
    ]
    notes = [CHOICE_NOTE]
    unkept = _unkept(readings, reports)
    if (guarantee := joint_guarantee(readings.alpha, readings.family_size)) is not None:
        # What the pairs are called at together, whose own level is the Methods paragraph's. Where they are not shown to
        # hold it over the looks taken, it is stated with its condition.
        joint = FAMILY_LEVEL_TEMPLATE.format(joint=_level_text(forms, guarantee[0]), size=guarantee[1])
        if unkept:
            notes += _plan_lines(joint, unkept, names)
        elif pair_lucks(readings, reports):
            notes.append(f"Which arm is shown better is read at {joint}.")
    elif read:
        notes += _plan_lines(_level_text(forms, 1 - readings.alpha), unkept, names)
    if said := range_levels([*read, *_aspects_read(reports, forms)]):
        blocks.append(DisclosureBlock(section="methods", source="comparisons", text=said))
    if readings.family_size and not unkept:
        notes.append(_rate_promised(readings, reports, forms, "shown better"))
    notes += [
        _rig_line(names(pair.aspect), f"the difference between {pair.first_label} and {pair.second_label}", pair.rig)
        for pair in readings.pairs
        if pair.rig is not None
    ]
    notes += _unclaimed_lines(
        [(pair.aspect, (pair.first, pair.second), (pair.first_label, pair.second_label)) for pair in readings.pairs],
        names,
        reports,
    )
    notes += _unread_without_control_lines(campaign, reports)
    blocks += [DisclosureBlock(section="scorecard", source="comparisons", text=note) for note in notes if note]
    # Each aspect with no pass rate to pair the arms on says so, after what holds of the pairs read.
    blocks += [DisclosureBlock(section="scorecard", source="comparisons", text=line) for line in unchecked]
    return blocks


def _choice_matrix(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    reports: Mapping[str, Report],
    names: AspectNames,
    forms: PageForms,
) -> TableBlock:
    """One row per aspect any pair was read on, one column per arm: its pass rate over its usable trials, and the
    arms it is shown better than there; then the row across every aspect, where one is given."""
    labels = readings.arm_labels()
    arms = list(dict.fromkeys(key for pair in readings.pairs for key in (pair.first, pair.second)))
    # An exploratory campaign's reference leads, marked as the control is: the baseline its operator named, which
    # orders the columns and nothing else, since every pair is read alike.
    reference = campaign.reference.variant_key if campaign.reference is not None else None
    arms.sort(key=lambda arm: arm != reference)
    columns = [
        TableColumn(key="aspect", header="Aspect", term="aspect"),
        TableColumn(key="cases", header="Cases", term="cases"),
        *(
            TableColumn(key=_arm_column(arm), header=f"▸ {labels[arm]} (%)", term="reference")
            if arm == reference
            else TableColumn(key=_arm_column(arm), header=f"{labels[arm]} (%)")
            for arm in arms
        ),
    ]
    rows: list[dict[str, TableCell]] = []
    for aspect in campaign.aspects:
        pairs = [pair for pair in readings.pairs if pair.aspect == aspect.label]
        if not pairs:
            continue
        boards = {board.variant_key: board for board in reports[aspect.label].bundle.scoreboard}
        cells = {
            "aspect": names.cell(aspect.label),
            "cases": forms.count_cell(_cases([boards[arm].usable_cases for arm in arms if arm in boards])),
        }
        for arm in arms:
            board = boards.get(arm)
            if board is None or not board.usable:
                cells[_arm_column(arm)] = TableCell(value=None, flag=_ahead_marks(arm, pairs))
                continue
            count = _rate_count(
                board.passed,
                board.usable,
                board.usable_cases,
                ungraded=not_graded_words(pass_count(reports[aspect.label].bundle, board)),
            )
            # Bare under the column's ``(%)``.
            level = _rate_level(forms, 100 * board.passed / board.usable)
            cells[_arm_column(arm)] = TableCell(
                value=level.held, value_text=level.digits, flag=_marks(count, _ahead_marks(arm, pairs))
            )
        rows.append(cells)
    rows += _with_equal_weight_row(
        campaign, readings, reports, columns, {arm: (_arm_column(arm), PERCENT) for arm in arms}, forms=forms
    )
    return TableBlock(
        section="scorecard",
        name=_SCORECARD_TABLE,
        shared_scale=True,
        title=_MATRIX_TITLE,
        columns=columns,
        rows=rows,
        order="aspect by aspect, each arm's pass rate and the arms it is shown better than",
        total_rows=len(rows),
    )


def _ahead_marks(arm: str, pairs: Sequence[PairReading]) -> str | None:
    """The arms ``arm`` is shown better than among one aspect's pairs, whose luck the pairs' table has; None where it is
    shown better than none."""
    behind = [
        pair.second_label if pair.ahead == pair.first else pair.first_label for pair in pairs if pair.ahead == arm
    ]
    return f"shown better than {_listed(behind)}" if behind else None


def frontier_blocks(
    campaign: EvalCampaign, readings: CampaignReadings, reports: Mapping[str, Report], *, names: AspectNames
) -> list[ReportBlock]:
    """Where an aspect's frontier read which arm clears its bar cheapest, one line saying what it read: the arm shown
    cheaper than every other that cleared, the only arm that cleared with a cost, or the arms that cleared with none
    shown cheaper than the rest. A reading of the bundle's frontier, never a pick.

    :param campaign: The campaign, a choice.
    :param readings: What code read off it.
    :param reports: Each aspect's own page, by its label.
    :param names: What the page calls each aspect.
    :return: The lines, aspect by aspect.
    """
    labels = readings.arm_labels()
    lines: list[ReportBlock] = []
    for aspect in campaign.aspects:
        for subject in reports[aspect.label].bundle.frontier.subjects:
            verdict = subject.verdict
            if verdict is None:
                continue
            named = labels.get(verdict.variant_key, verdict.model)
            tied = [labels.get(tie.variant_key, tie.model) for tie in verdict.tied_with]
            lines.append(
                DisclosureBlock(
                    section="scorecard",
                    source="comparisons",
                    text=_frontier_words(names(aspect.label), named, tied, verdict.cost_decision),
                )
            )
    return lines


def _frontier_words(aspect: str, named: str, tied: Sequence[str], decision: str | None) -> str:
    """What one aspect's frontier verdict reads, by how its cost was decided."""
    if tied:
        arms = ", ".join([named, *tied[:-1]]) + f" and {tied[-1]}"
        why = (
            "too few priced cases to show any of them cheaper"
            if decision == "untested"
            else "none is shown cheaper than the rest"
        )
        return f"Arms shown to clear the bar on {aspect}: {arms}; {why}."
    if decision == "only_cleared":
        return f"Only arm shown to clear the bar on {aspect} at a known cost: {named}."
    if decision == "shown_cheapest":
        return f"Cheapest arm shown to clear the bar on {aspect}: {named}, shown cheaper than every other that cleared."
    return f"Arm shown to clear the bar on {aspect} at the lowest observed cost: {named}."


# =============================================================================
# A measurement: the matrix of measures, every measure folded
# =============================================================================


def measure_blocks(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    reports: Mapping[str, Report],
    *,
    names: AspectNames,
    forms: PageForms,
) -> list[ReportBlock]:
    """A measurement's scorecard: the matrix of aspects × measures for its arm, each value with its interval; every
    measure folded under it, the pass rate as its count, with a Setup column where an arm was measured under more
    than one test setup, each cell's apart.

    :param campaign: The campaign, a measurement.
    :param readings: What code read off it.
    :param reports: Each aspect's own page, by its label.
    :param names: What the page calls each aspect.
    :param forms: The page's forms.
    :return: The matrix, the measures and their lines.
    :raises ValueError: An equal-weight cell is given: a measurement's matrix has no arm columns to hold it.
    """
    rigs: dict[str, set[str]] = {}
    for reading in readings.measures:
        if reading.rig is not None:
            rigs.setdefault(reading.arm, set()).add(reading.rig)
    by_rig = any(len(held) > 1 for held in rigs.values())
    columns = [
        TableColumn(key="aspect", header="Aspect", term="aspect"),
        TableColumn(key="arm", header="Arm"),
        *([TableColumn(key="setup", header="Setup")] if by_rig else []),
        TableColumn(key="measure", header="Measure", term="reading"),
        TableColumn(key="value", header="Value"),
        TableColumn(key="interval", header="Interval", term="interval"),
        TableColumn(key="cases", header="Cases", term="cases"),
    ]
    rows = []
    rulers = money_rulers(readings, reports)
    rates = rate_measures(readings, reports, {})
    for reading in shown_measures(readings):
        ruler = rulers.get(reading.measure)
        rate = reading.measure in rates
        nothing = reading.arm in answered_nothing(reports[reading.aspect].bundle)
        values: dict[str, CellValue | TableCell] = {
            "aspect": names.cell(reading.aspect),
            "arm": reading.arm_label,
            "measure": _measure_words(reading, reports) + (_money_label(ruler) if ruler is not None else ""),
            "value": NOTHING_GRADED
            if nothing
            else _measured(reading, forms, rate=rate, bundle=reports[reading.aspect].bundle)
            if ruler is None
            else _money_cell(forms, reading.measure, reading.value, None),
            # A mean whose interval the engine withheld says why where the interval would stand (#1185).
            "interval": None
            if nothing
            else measure_interval_withheld(reading, reports[reading.aspect].bundle)
            if reading.interval is None
            else _measured_interval(forms, reading.measure, reading.interval)
            if ruler is None
            else _money_interval(forms, reading.measure, reading.interval),
            "cases": forms.count_cell(reading.cases),
        }
        if by_rig:
            values["setup"] = "every setup" if reading.rig is None else short_digest(reading.rig)
        row = table_row(values)
        # The value and its interval are figures of the row's measure, which the page's column rules record them under.
        for key in ("value", "interval"):
            row[key] = forms.of_measure(row[key], measure=reading.measure, kind="measure")
        rows.append(row)
    _no_equal_weight_row(campaign, readings, reports, "a measurement's matrix holds its one arm's measures")
    blocks: list[ReportBlock] = []
    if readings.measures:
        blocks.append(_measure_matrix(campaign, readings, reports, names, forms))
    blocks += [
        TableBlock(
            section="scorecard",
            name="measures",
            title="By aspect, measure by measure",
            columns=columns,
            rows=rows,
            order="aspect by aspect, each measure as its cells summarise it",
            total_rows=len(rows),
            details=True,
        ),
    ]
    notes = _unread_without_control_lines(campaign, reports)
    notes += _unread_until_candidate_lines(campaign, names)
    blocks += [DisclosureBlock(section="scorecard", source="comparisons", text=note) for note in notes]
    return blocks


def _measure_words(reading: MeasureReading, reports: Mapping[str, Report]) -> str:
    """A measure as the page names it on its aspect, and as every other surface names it
    (:func:`~threetears.evals.analysis.style.measure_name_of`): a goal check by its name on the aspect
    (declared, else what it tests), any other measure by its reader name; the pass rate as a name, capitalised as the
    others are (``Pass rate``), or where nothing graded can fail a trial, the share answered (``Answered``)."""
    if reading.measure == PASSED_READING:
        bundle = reports[reading.aspect].bundle
        if reads_answered(bundle):
            return ANSWERED_WORDS.heading
        name = reading_name(bundle, reading.measure)
        return label_case(name)
    return measure_name_of(reports[reading.aspect].bundle, reading.measure)


def _measure_header(key: str, readings: CampaignReadings, reports: Mapping[str, Report]) -> str:
    """A measure's name over a column spanning aspects: its name on every aspect reading it where they agree; where
    two aspects name one check apart, each name, in the campaign's order, which the glossary defines alike."""
    held = [reading for reading in readings.measures if reading.measure == key]
    return " / ".join(dict.fromkeys(_measure_words(reading, reports) for reading in held))


def _measure_matrix(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    reports: Mapping[str, Report],
    names: AspectNames,
    forms: PageForms,
) -> TableBlock:
    """One row per aspect (per aspect and arm, where more than one arm was measured), one column per measure: its value
    with its interval, a pass rate in percent. A measure read under several test setups on one aspect has a cell for
    each in the fold, and none here: the matrix holds one figure per cell."""
    arms = list(dict.fromkeys(reading.arm for reading in readings.measures))
    labels = {reading.arm: reading.arm_label for reading in readings.measures}
    shown = shown_measures(readings)
    measures: dict[str, MeasureReading] = {}
    for reading in shown:
        measures.setdefault(reading.measure, reading)
    rulers = money_rulers(readings, reports)
    surfaces: dict[str, DecisionSurface] = {}
    rates = rate_measures(readings, reports, surfaces)
    counts = _rate_counts(readings, reports, counted_rates(readings, reports, surfaces), surfaces)
    named = {key: _measure_header(key, readings, reports) for key in measures}
    # Two checks on different aspects can share a name (each aspect names its own): each column then says the aspects
    # it reads, so no two headers read alike.
    twice = {name for name in named.values() if list(named.values()).count(name) > 1}
    for key in measures:
        if named[key] in twice:
            on = dict.fromkeys(names(reading.aspect) for reading in readings.measures if reading.measure == key)
            named[key] = f"{named[key]}, {', '.join(on)}"
    columns = [
        TableColumn(key="aspect", header="Aspect", term="aspect"),
        *([TableColumn(key="arm", header="Arm")] if len(arms) > 1 else []),
        *(
            TableColumn(
                key=f"measure:{key}",
                header=f"{named[key]} ({PERCENT})"
                if key in rates
                else named[key] + _money_label(rulers[key])
                if key in rulers
                else named[key],
            )
            for key in measures
        ),
    ]
    rows: list[dict[str, TableCell]] = []
    for aspect in campaign.aspects:
        for arm in arms:
            held = [reading for reading in shown if reading.aspect == aspect.label and reading.arm == arm]
            if not held:
                continue
            cells = {"aspect": names.cell(aspect.label)}
            if len(arms) > 1:
                cells["arm"] = TableCell(value=labels[arm])
            for key in measures:
                found = [reading for reading in held if reading.measure == key]
                cells[f"measure:{key}"] = _measure_cell(
                    found, forms, rulers.get(key), counts=counts, bundle=reports[aspect.label].bundle
                )
            rows.append(cells)
    if len(arms) == 1:
        return _turned_matrix(
            campaign, rows, list(measures), reports, rulers, rates, shown, forms, title=f"{labels[arms[0]]} by aspect"
        )
    return TableBlock(
        section="scorecard",
        name=_SCORECARD_TABLE,
        shared_scale=True,
        title=_MATRIX_TITLE,
        columns=columns,
        rows=rows,
        order="aspect by aspect, each measure its value with its interval",
        total_rows=len(rows),
    )


def _turned_matrix(
    campaign: EvalCampaign,
    rows: Sequence[Mapping[str, TableCell]],
    measures: Sequence[str],
    reports: Mapping[str, Report],
    rulers: Mapping[str, MoneyRuler],
    rates: frozenset[str],
    shown: Sequence[MeasureReading],
    forms: PageForms,
    *,
    title: str,
) -> TableBlock:
    """One arm's matrix turned: a row per measure read on each aspect, its value, its interval and its cases in a
    column each, with no glyph. One arm has nothing to compare a glyph against, and a column per measure, each on its
    own scale, outgrows the frame. Each row names its measure as its own aspect does (:func:`_measure_words`), so no
    name has to span two aspects, and heads its row, so a check's name links its entry as a column's header does.
    ``rows`` are the matrix's rows by aspect, each measure's cell at its column's one precision; a rate states its
    percent on the figure, and an interval's ends read in the figure's form."""
    read = {(reading.aspect, reading.measure): reading for reading in shown}
    # A measure read under several test setups on an aspect has no one figure here, nor one count; the fold has each.
    setups = Counter((reading.aspect, reading.measure) for reading in shown)
    columns = [
        TableColumn(key="aspect", header="Aspect", term="aspect"),
        TableColumn(key="measure", header="Measure", term="reading"),
        TableColumn(key="value", header="Value"),
        TableColumn(key="interval", header="Interval", term="interval"),
        TableColumn(key="cases", header="Cases", term="cases"),
    ]
    turned: list[dict[str, TableCell]] = []
    for aspect, row in zip([aspect for aspect in campaign.aspects if _read_on(aspect.label, shown)], rows, strict=True):
        for key in measures:
            reading = read.get((aspect.label, key))
            if reading is None:
                continue
            cell = row[f"measure:{key}"]
            if key in rates and cell.is_number:
                # A rate states its percent on the figure here, where no head names it.
                cell = cell.model_copy(update={"unit": PERCENT, "value_text": forms.unit_on(cell.figure, PERCENT)})
            # A mean whose interval the engine withheld says why in the interval's column, not beside its value.
            withheld = measure_interval_withheld(reading, reports[aspect.label].bundle)
            if withheld is not None and cell.flag == withheld:
                cell = cell.model_copy(update={"flag": None})
            interval = (
                withheld
                if cell.low is None or reading.interval is None
                else forms.bracketed(key, reading.value, *reading.interval)[1].text
            )
            named = _measure_words(reading, reports) + (_money_label(rulers[key]) if key in rulers else "")
            turned.append(
                {
                    "aspect": row["aspect"],
                    "measure": TableCell(value=named),
                    # Both are figures of the row's measure, which the page's column rules record them under.
                    "value": forms.of_measure(
                        cell.model_copy(update={"low": None, "high": None}), measure=key, kind="measure"
                    ),
                    "interval": forms.of_measure(TableCell(value=interval), measure=key, kind="measure"),
                    "cases": forms.count_cell(reading.cases if setups[aspect.label, key] == 1 else None),
                }
            )
    return TableBlock(
        section="scorecard",
        name=_SCORECARD_TABLE,
        title=title,
        columns=columns,
        rows=turned,
        order="aspect by aspect, each measure its value, its interval and its cases",
        total_rows=len(turned),
    )


def _read_on(aspect: str, shown: Sequence[MeasureReading]) -> bool:
    """Whether any measure the scorecard shows was read on ``aspect``: the matrix has a row for it."""
    return any(reading.aspect == aspect for reading in shown)


def _graded_nothing_cell(*, compared: bool = False) -> TableCell:
    """A cell of an arm that answered nothing (:func:`~threetears.evals.analysis.report.verdict.answered_nothing`): its
    reading is :data:`~threetears.evals.analysis.report.verdict.NOTHING_GRADED`, never 0%, as the console and the
    aspect's page read it; a change against it (``compared``) is not tested, for that reason."""
    return TableCell(value="not tested (no answer was graded)" if compared else NOTHING_GRADED)


def _measure_cell(
    found: Sequence[MeasureReading],
    forms: PageForms,
    ruler: MoneyRuler | None = None,
    *,
    counts: Mapping[tuple[str, str, str], str] | None = None,
    bundle: AnalysisContextBundle | None = None,
) -> TableCell:
    """One measure on one aspect: its value with its interval, a rate (a pass rate, an accuracy) in percent, money in
    its measure's one form on its ruler (``ruler``, per 1,000 replies as its header says), any other measure at its
    column's one precision, the set's (``2.737`` beside ``0`` reads ``2.7``, ``99.2345`` beside ``100`` reads ``99``),
    so a figure reads here as the Full results and the line under the table read it; a dash where it was not read,
    and a marked dash where it was read under several test setups, whose figures the fold holds."""
    if not found:
        return TableCell(value=None)
    if bundle is not None and found[0].arm in answered_nothing(bundle):
        return _graded_nothing_cell()
    if len(found) > 1:
        return TableCell(value=None, flag="split by setup")
    (reading,) = found
    # A mean whose interval the engine withheld says why beside it, as its aspect's page does (#1185).
    withheld = None if bundle is None else measure_interval_withheld(reading, bundle)
    if ruler is not None:
        return _money_cell(forms, reading.measure, reading.value, reading.interval, flag=withheld)
    if reading.value is None:
        return TableCell(value=None)
    figure = forms.level(reading.measure, reading.value)
    count = (
        # The pass rate is over the graded trials; the trials nothing graded are counted beside it, from the one owner
        # the lead's count is said by, so the cell and the lead are one fact. Nothing beside a fully graded count.
        _rate_count(reading.passed, reading.trials, reading.cases, ungraded=_ungraded(bundle, reading.arm))
        if reading.passed is not None and reading.trials is not None
        else (counts or {}).get((reading.aspect, reading.arm, reading.measure))
    ) or withheld
    # Bare: a rate's head names its percent, and any other measure's head its name.
    if reading.interval is None:
        cell = TableCell(value=figure.held, value_text=figure.digits, flag=count)
    else:
        factor = forms.measure(reading.measure).factor
        low_text, high_text = forms.interval(reading.measure, *reading.interval).ends_beside
        cell = TableCell(
            value=figure.held,
            value_text=figure.digits,
            low=factor * reading.interval[0],
            high=factor * reading.interval[1],
            low_text=low_text,
            high_text=high_text,
            flag=count,
        )
    # A figure of its measure, which the page's column rules record the cell under.
    return forms.of_measure(cell, measure=reading.measure, kind="measure")


def measured_figure(reading: MeasureReading, bundle: AnalysisContextBundle) -> str | None:
    """One arm's pass count as a sentence states it (:func:`~threetears.evals.analysis.report.verdict.passed_clause`,
    the one-arm verdict line's own clause, as the aspect's page, its fold and the quick print say it): ``reply passed
    18 of 20 cases``, over every trial that ran with those nothing graded beside it; None for a reading that is no
    pass rate, or not read. The percent and its interval are the scorecard's, beside it, one step down: a sentence
    carries at most three figures (:data:`~threetears.evals.analysis.style.MAX_NUMERALS`).

    :param reading: The arm's reading.
    :param bundle: The aspect's evidence, whose census counts every trial the arm ran.
    :return: The figure, as a clause with no closing stop, or None.
    """
    if reading.value is None or reading.passed is None or reading.trials is None:
        return None
    if unread_arms(bundle.cells, reading.arm):
        # A split arm has no one count (its cells keep two models or definitions apart); it has no reading either.
        return None
    board = next((board for board in bundle.scoreboard if board.variant_key == reading.arm), None)
    if board is None:
        return None
    return passed_clause(reading.arm_label, pass_count(bundle, board), verb=rate_words([bundle]).verb)


def _rate_counts(
    readings: CampaignReadings,
    reports: Mapping[str, Report],
    rates: frozenset[str],
    surfaces: dict[str, DecisionSurface] | None = None,
) -> dict[tuple[str, str, str], str]:
    """The count each rate other than the pass rate is computed over (an accuracy's matches of its trials), by aspect,
    arm and measure, as the pass rate's beside it reads (``81 of 90 trials, 30 cases``), so a percent on the first
    screen carries its count (the review's A6); read off the arm's one cell on its aspect (:func:`~threetears.evals.analysis.report.campaign.measure_kinds.measure_summary`)."""
    held = {} if surfaces is None else surfaces
    counted: dict[tuple[str, str, str], str] = {}
    for reading in readings.measures:
        if reading.measure not in rates or reading.passed is not None:
            continue
        summary = measure_summary(reading, reports, held)
        share = None if summary is None else summary.rate if summary.rate is not None else summary.mean
        if summary is None or share is None or not summary.n:
            continue
        counted[reading.aspect, reading.arm, reading.measure] = _rate_count(
            round(share * summary.n),
            summary.n,
            summary.n_independent,
            ungraded=_ungraded(reports[reading.aspect].bundle, reading.arm, measured=summary.n),
        )
    return counted


def _money_label(ruler: MoneyRuler) -> str:
    """What a money measure's name adds for the count its figures are drawn per, as every page spells it after the
    name: ``, per 1,000 replies`` (:meth:`MoneyRuler.words`)."""
    return f", {ruler.words('replies')}"


def _money_cell(
    forms: PageForms,
    key: str,
    value: float | None,
    interval: tuple[float, float] | None,
    *,
    flag: str | None = None,
) -> TableCell:
    """A money figure on its measure's ruler, its interval where given drawn beside it; where the engine withheld its
    interval, the reason beside it (``flag``)."""
    if value is None:
        return TableCell(value=None)
    if interval is None:
        figure = forms.level(key, value)
        cell = TableCell(value=figure.held, unit=figure.unit, value_text=figure.text, flag=flag)
    else:
        figure, ends = forms.bracketed(key, value, *interval)
        factor = forms.measure(key).factor
        low_text, high_text = ends.ends_beside
        cell = TableCell(
            value=figure.held,
            unit=figure.unit,
            value_text=figure.text,
            low=factor * interval[0],
            high=factor * interval[1],
            low_text=low_text,
            high_text=high_text,
        )
    # A figure of its measure, which the page's column rules record the cell under.
    return forms.of_measure(cell, measure=key, kind="measure")


def _money_interval(forms: PageForms, key: str, interval: tuple[float, float] | None) -> str | None:
    """A money figure's interval as the fold's table states it, its ends on the figure's ruler."""
    if interval is None:
        return None
    return forms.interval(key, *interval).text


def _measured(
    reading: MeasureReading, forms: PageForms, *, rate: bool, bundle: AnalysisContextBundle
) -> CellValue | TableCell:
    """A measure's value as the fold's table states it: a pass rate as its count with the trials nothing graded beside
    it, any other rate in percent, any other value at its measure's one precision, as the matrix above states it
    (``0.10`` in both, never ``0.1`` here)."""
    if reading.passed is not None and reading.trials is not None:
        return _counted(bundle, reading.arm, reading.passed, reading.trials, reading.cases)
    if reading.value is None:
        return None
    figure = forms.level(reading.measure, reading.value)
    return figure.text if rate else TableCell(value=figure.held, value_text=figure.digits)


def _measured_interval(forms: PageForms, key: str, interval: tuple[float, float] | None) -> str | None:
    """A measure's interval as the fold's table states it: a rate's in percent, any other in the measure's units, each
    end as the fold states a value."""
    if interval is None:
        return None
    return forms.stated_interval(key, *interval).text


def _unread_until_candidate_lines(campaign: EvalCampaign, names: AspectNames) -> list[str]:
    """A change whose control alone has run reads as a measurement, so its margins and floors wait for a candidate;
    one line saying which, so they are not silently dropped."""
    control = campaign.control
    margined = [names(aspect.label) for aspect in campaign.aspects if aspect.margin is not None]
    if control is None or not (margined or campaign.floors):
        return []
    waiting = []
    if margined:
        waiting.append(f"the margin{'s' if len(margined) > 1 else ''} on {', '.join(margined)}")
    if campaign.floors:
        waiting.append(f"{len(campaign.floors)} floor{'s' if len(campaign.floors) > 1 else ''}")
    plural = len(waiting) > 1 or len(margined) > 1 or len(campaign.floors) > 1
    return [
        f"Only the control, {control.label}, has run, so {' and '.join(waiting)} {'are' if plural else 'is'} read "
        "once a candidate runs."
    ]


# =============================================================================
# Every kind: the bars
# =============================================================================

#: What each bar status is called on the page.
BAR_WORDS: dict[str, str] = {"met": "met", "missed": "missed", "unclear": "unclear"}


def bar_threshold(
    forms: PageForms, ruler: MeasureRuler, threshold: float, *, measure: str, kind: str = "measure"
) -> TableCell:
    """A bar's threshold as a cell, on its measure's ruler: as it was declared, never at the measure's places (rule
    4: ``92%``, never ``92.0%``), money in its ruler's form; held as a figure of its measure.

    :param forms: The page's forms.
    :param ruler: The measure's ruler on its aspect's page.
    :param threshold: The threshold, as stored.
    :param measure: The measure's key.
    :param kind: Its reading (``measure``, ``judged``).
    :return: The cell.
    """
    if is_money(ruler.unit):
        return forms.ruled_level_cell(ruler, threshold, measure=measure, kind=kind)
    scaled = threshold * ruler.factor
    cell = TableCell(value=scaled, unit=ruler.unit, value_text=forms.declared(scaled, ruler.unit).text)
    return forms.of_measure(cell, measure=measure, kind=kind)


def bar_blocks(
    readings: CampaignReadings, reports: Mapping[str, Report], *, names: AspectNames, forms: PageForms
) -> list[ReportBlock]:
    """Every arm against every absolute bar, aspect by aspect, for every kind, each measure by its reader's name;
    nothing where no bar is declared.

    :param readings: What code read off the campaign.
    :param reports: Each aspect's own page, by its label.
    :param names: What the page calls each aspect.
    :param forms: The page's forms.
    :return: The bars table, or nothing.
    """
    if not readings.bars:
        return []

    def named(aspect: str, measure: str) -> str:
        return measure_name_of(reports[aspect].bundle, measure)

    columns = [
        TableColumn(key="aspect", header="Aspect", term="aspect"),
        TableColumn(key="arm", header="Arm"),
        TableColumn(key="measure", header="Measure", term="reading"),
        TableColumn(key="bar", header="Bar", term="bar"),
        TableColumn(key="value", header="Value"),
        TableColumn(key="interval", header="Interval", term="interval"),
        TableColumn(key="status", header="Status"),
    ]
    rulers: dict[str, Rulers] = {}

    def kind(status: BarStatus) -> str:
        # The reading its aspect's page reads the bar on: a judged dimension's bar is ``judged``, its scale its own.
        readings = {
            verdict.name: verdict.reading
            for verdict in reports[status.aspect].verdicts
            if verdict.kind == "bar" and verdict.variant_key == status.arm
        }
        return readings.get(status.measure, "measure")

    def ruler(status: BarStatus) -> MeasureRuler:
        # On the ruler its aspect's page states the measure on, under the measure's own reading, at the places its set
        # reads at there (rules 1 and 2): a rate in percent, money in its form, never a raw share.
        if status.aspect not in rulers:
            bundle = reports[status.aspect].bundle
            rulers[status.aspect] = bundle_rulers(bundle)
        return rulers[status.aspect].of(status.measure, kind(status))

    rows = [
        table_row(
            {
                "aspect": names.cell(status.aspect),
                "arm": status.arm_label,
                # Named with the count its ruler states it per (``, per 1,000 replies``), as its aspect's page names it.
                "measure": ruler(status).scaled(named(status.aspect, status.measure)),
                # Each figure of the bar's measure, which the page records the cell under.
                "bar": forms.of_measure(
                    TableCell(
                        value=f"{'at most' if status.direction == 'lower_is_better' else 'at least'} "
                        f"{bar_threshold(forms, ruler(status), status.bar, measure=status.measure, kind=kind(status)).figure}"
                    ),
                    measure=status.measure,
                    kind=kind(status),
                ),
                "value": forms.ruled_level_cell(ruler(status), status.value, measure=status.measure, kind=kind(status)),
                "interval": None
                if status.interval is None
                else forms.of_measure(
                    TableCell(
                        value=forms.ruled_interval(
                            ruler(status), *status.interval, measure=status.measure, kind=kind(status)
                        ).text
                    ),
                    measure=status.measure,
                    kind=kind(status),
                ),
                "status": "; ".join(
                    said
                    for said in (
                        BAR_WORDS[status.status],
                        unread_trials_said(*bar_unread(status, reports[status.aspect].bundle)),
                    )
                    if said
                ),
            }
        )
        for status in readings.bars
    ]
    return [
        TableBlock(
            section="scorecard",
            name="bars",
            title="Bars",
            columns=columns,
            rows=rows,
            order="aspect by aspect, each bar, each arm",
            total_rows=len(rows),
        )
    ]


def _unread_without_control_lines(campaign: EvalCampaign, reports: Mapping[str, Report]) -> list[str]:
    """What an aspect stored that needs a control and was not read, as its declaration says it, once per aspect."""
    lines: list[str] = []
    for aspect in campaign.aspects:
        declared = reports[aspect.label].bundle.declared
        if declared is not None and declared.unread_without_control:
            lines.append(declared.unread_without_control)
    return lines
