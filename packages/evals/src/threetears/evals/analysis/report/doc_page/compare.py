"""Page one's comparison table: each arm the call turns on against the control, aspect by aspect; in a campaign with no
control, against its reference arm, or the arm the document names (:func:`compared_with`).

The document names the arms and the measures (``ReportDoc.compare``); code reads every figure in it, so no value on the
table is a writer's. A row is one aspect, one arm and one measure: what the control scored, what the arm scored, how
often luck alone would give that gap, and what that comes to
(:mod:`~threetears.evals.analysis.report.luck_words`). Rows are grouped by measure, the first the document names
first, and a unit every value of a group shares is said once, beside the group's name.

**What a row never invents.** An arm, or the control, that did not run on the aspect says so and has no verdict. A gap
with no luck figure (the arms were not paired case by case) says the figure was not measured and gives what the engine's
own test came to, with its range; where it was withheld, a line under the table says why, once. A page that prints "no verdict" beside one the engine reached misleads. An aspect
the measure was not read on has no row and is named under the table. What a gap comes to is said by the one owner of those
words (:mod:`~threetears.evals.analysis.report.keys.luck`), so the table, a chart and the appendix never say one gap two
ways.

**How big, beside how sure.** A row holds its change's likely range (``ChangeLuck.range``), which the page draws
against no change and prints in words, so "no clear difference" is never read as "the same": a gap of eleven points
could still be there. A row with none says why. Money holds the two amounts, which the page draws as bars. How sure the
call is, all told, is counted from these same rows (:func:`~threetears.evals.analysis.report.doc_page.strip.how_sure`).

**A long table gathers its quiet rows.** Past :data:`_MANY_ROWS`, the aspects on which luck gives every measure's gap at
least half the time are named in one line rather than given a row each, so what differs, the entries and the caveats
stay near the first screen; the appendix holds every one.

**A row that compares nothing is a line under the table.** An aspect with too few cases to say anything, and a measure
every arm reads at 0% or 100% on one, would open the page on a gap of nothing: each is said once, small, wherever the
table still has a row without it.

**Under the table, at most** :data:`_LINES` **small lines**, the document's own line on the arms the table leaves out
among them: what the drawn line and luck are, with how far one version run twice read apart on the first measure, the
scale a reader weighs the gaps above by; then what "shown" promises, which every table that calls a gap says and no other
line crowds out; then what the arm the others are read against is, where the campaign says or
nothing corrects for the reader taking it for something else, with what a version called better would pass had the trials
only it lost failed, and what was too small to read or was not read; then what the arms left out came to. What a pass is and how many cases were tried how often heads the pass rate's own columns, and
is a line only where the table holds no pass rate. A line past the last goes to Method, whole (:attr:`~threetears.evals.analysis.report.doc_page.model.DocCompare.aside`): small print longer than the table it
explains is read by nobody. Each is said only where the input holds it.

Each value is the arm's own figure on the aspect, as every other table of the page states and spells it, so a reader never
meets two. Where those two would mislead beside the verdict (:func:`~threetears.evals.analysis.report.keys.luck.
contrast_levels`), the row states the levels over the cases both arms ran, and says so beside its aspect.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Literal, cast

from threetears.evals.analysis.aa_check import check_reading
from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME
from threetears.evals.analysis.luck import LUCK_EDGE
from threetears.evals.analysis.report.doc_page.model import DocCompare, DocCompareGroup, DocCompareRow, DocRange
from threetears.evals.analysis.report.doc_page.strip import SPENT, how_sure
from threetears.evals.analysis.report.doc_page.words import (
    ALL_ALIKE,
    ALL_ALIKE_ON,
    ALL_PASSED,
    ANY_COLOUR,
    BEST_OF,
    CASES_SAID,
    LINE_COLOURS,
    OTHERS_ALIKE,
    OTHERS_SAID,
    OVER_SHARED,
    OVER_SHARED_ARM,
    TOO_FEW_ON,
    ENGINE_VERDICTS,
    LEFT_OUT_ON,
    MISSED_GAP,
    MISSED_ON,
    MISSED_UNSHOWN,
    NO_RANGE,
    NOT_COMPARED,
    NOT_READ,
    NOT_READ_ON,
    ONE_VERSION,
    PASS_HEAD,
    PASS_RATE_NAME,
    RANGE_SAID,
    RANGE_TITLE,
    SCALE_ON,
    SCALE_SAID,
    SIZE_VARIES,
    STANDS_ALONE,
    STANDS_CASES,
    READ_TIMES,
    READ_TWICE,
    STANDS_LOOK,
    STANDS_ON,
    SURE_COST,
    STANDS_OVER,
    STRICT_REACH,
    TRIED_ONCE,
    TRIED_TIMES,
    TRIED_UP_TO,
    TRIES_SAID,
    TRIES_UNKNOWN,
    VERSIONS_ON,
)
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.luck import (
    ChangeLuck,
    contrast_levels,
    contrast_luck,
    luck_explained,
    printed_change,
    read_from,
)
from threetears.evals.analysis.report.keys.figure import Figure
from threetears.evals.analysis.report.keys.resolve import format_figure, held_figure
from threetears.evals.analysis.report.unit_once import interval_beside
from threetears.evals.analysis.report.luck_words import (
    HALF_THE_TIME,
    LEAD,
    LUCK_UNKNOWN,
    LUCK_WITHHELD,
    likely_range_head,
    luck_said,
    luck_share,
    not_judged,
    shown_means,
    too_few_cases,
)
from threetears.evals.analysis.report.parts.appendix_words import listed
from threetears.evals.analysis.report.parts.look import PageLook
from threetears.evals.analysis.report.parts.tables import pass_rate_cell
from threetears.evals.analysis.report.parts.words import NOT_RUN, SHARED_CASES, cases_counted
from threetears.evals.analysis.report.setting_words import arm_is_said, left_alone
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.report_input import Contrast, Precision, ReportInput
from threetears.evals.analysis.report_margins import aspect_board
from threetears.evals.analysis.significance import read_share
from threetears.evals.analysis.stats import paired_detectable_difference
from threetears.evals.analysis.style import lost_lead_said, unread_trials_said
from threetears.evals.kernel.report_doc import NAME_CHARS, PageCompare

__all__ = ["compare_table", "compared_measures", "compared_with"]

#: The rows past which a table gathers the ones luck alone would give at least half the time.
_MANY_ROWS = 8

#: The small lines under the table, the document's own among them.
_LINES = 3

#: A value's number, then the unit its spelling carries after it (``$16 per 1,000 replies``); a percent stays with its
#: number.
_UNIT_AFTER = re.compile(r"^(?P<number>\S+)(?P<unit> .+)$")


def compared_with(report_input: ReportInput, compare: PageCompare | None) -> str | None:
    """The arm the table reads the others against, by id: the control, which no document can set aside; else the arm the
    document names, else the campaign's reference arm.

    :param report_input: The report input.
    :param compare: What the document compares, where it does.
    :return: The arm; None where the campaign and the document name none.
    """
    base = report_input.base_arm
    if compare is not None and compare.against is not None and (base is None or base.role != "control"):
        return compare.against
    return base.id if base is not None else None


def compared_measures(report_input: ReportInput, base: str, arm: str | None = None) -> list[str]:
    """The measures and judged dimensions the input compares with one arm, each once: the corrected ones first.

    :param report_input: The report input.
    :param base: The arm they compare with (:func:`compared_with`).
    :param arm: The candidate they compare; None for any.
    :return: Their keys, which a document's ``compare.measures`` may name.
    """
    held = read_from(report_input, [*report_input.contrasts, *report_input.exploratory], base)
    return list(dict.fromkeys(contrast.measure for contrast in held if arm is None or contrast.arm == arm))


def _contrast(held: Sequence[Contrast], aspect: str | None, arm: str, measure: str) -> Contrast | None:
    """The one comparison of an arm on a measure on an aspect, a corrected one before an exploratory one."""
    return next(
        (
            contrast
            for contrast in held
            if (contrast.arm, contrast.measure) == (arm, measure) and contrast.aspect in (aspect, None)
        ),
        None,
    )


def _value(
    report_input: ReportInput, aspect: str | None, arm: str, measure: str, forms: PageForms, level: float | None
) -> str | None:
    """One arm's figure on one aspect as the page spells it; None where the input holds none.

    :param level: What the comparison read the arm at, where that is not its own mean
        (:func:`~threetears.evals.analysis.report.keys.luck.contrast_levels`).
    """
    if measure == TRIAL_PASS_NAME:
        if level is not None:
            return forms.level(TRIAL_PASS_NAME, level, kind="trial").text
        cell = pass_rate_cell(report_input, arm, aspect, forms=forms)
        return str(cell.value) if cell.value is not None else None
    figure = _mean(report_input, aspect, arm, measure)
    if figure is None:
        return None
    if level is not None:
        figure = dataclasses.replace(figure, value=level)
    # A cost that counts something reads per 1,000 of it, as every chart of the page draws it.
    per_thousand = figure.per and figure.scale in ("usd", "usd_per_1k")
    return format_figure(figure, ("usd_per_1k",) if per_thousand else (), forms=forms)


def _mean(report_input: ReportInput, aspect: str | None, arm: str, measure: str) -> Figure | None:
    """One arm's mean on a measure on one aspect, as the input holds it."""
    family = "judged" if measure in report_input.judged else "measure"
    where = f"aspects.{aspect}." if aspect is not None else ""
    return held_figure(f"{where}{family}.{measure}.{arm}.mean", report_input)


def _is_spend(report_input: ReportInput, measure: str) -> bool:
    """Whether a compared measure is money spent, whose rows draw two amounts and say how much more."""
    held = report_input.measures.get(measure)
    return held is not None and held.unit in SPENT and held.higher_is_better is not True


def _amounts(
    report_input: ReportInput,
    aspect: str | None,
    arms: tuple[str, str],
    measure: str,
    shared: tuple[float, float] | None,
) -> tuple[float, float] | None:
    """What the two arms spent, for the row to draw: the levels it prints. None where either is not held."""
    if shared is not None:
        return shared
    held = [_mean(report_input, aspect, arm, measure) for arm in arms]
    values = [one.value for one in held if one is not None and isinstance(one.value, (int, float))]
    return (float(values[0]), float(values[1])) if len(values) == 2 else None


def _kind(contrast: Contrast) -> Literal["trial", "measure", "judged"]:
    return cast(Literal["trial", "measure", "judged"], contrast.kind or "measure")


def _range(
    contrast: Contrast, read: ChangeLuck | None, change: float | None, said: str, forms: PageForms
) -> DocRange | None:
    """How big a row's change could be, by the reading its luck takes; None where the input holds none."""
    if read is None or read.range is None or change is None:
        return None
    low, high = read.range
    text = forms.interval(contrast.measure, low, high, kind=_kind(contrast), change=True).text
    return DocRange(
        low=low,
        high=high,
        change=change,
        text=text,
        adjusted=read.adjusted,
        title=RANGE_TITLE.format(change=said, range=text),
    )


#: The fewest paired cases a range is read over (:func:`~threetears.evals.analysis.luck.luck_range`).
_RANGE_CASES = 5


def _no_range(contrast: Contrast | None, read: ChangeLuck | None) -> str:
    """Why a compared row draws no range, in few words."""
    if contrast is None:
        return ""
    if read is None:
        return NO_RANGE[contrast.luck_withheld or "unpaired"]
    if read.level and read.apart == 0:
        return NO_RANGE["alike"]
    if read.needs is not None:
        return NO_RANGE["needs" if read.cases is not None and read.cases < read.needs else "unheld"]
    return NO_RANGE["few" if read.cases is not None and read.cases < _RANGE_CASES else "unheld"]


def _way(read: ChangeLuck) -> Literal["better", "worse", "higher", "lower"]:
    if read.better is None:
        return "higher" if read.up else "lower"
    return "better" if read.better else "worse"


def _by_the_engine(report_input: ReportInput, contrast: Contrast, arm: str, forms: PageForms) -> str:
    """What the engine's own test came to on a gap no luck figure is held for, with its range: ``1017 shown worse (-13
    to -2 pts)``, ``undecided (-7 to +3 pts)``; of a gap the campaign is not decided on, that it is a lead."""
    words = LEAD if contrast.lead else ENGINE_VERDICTS.get(contrast.verdict, ENGINE_VERDICTS["untested"])
    said = words.format(arm=arm).lstrip()
    if contrast.interval is None:
        return said
    low, high = contrast.interval
    ends = forms.interval(contrast.measure, float(low), float(high), kind=_kind(contrast), change=True)
    return f"{said} ({ends.text})"


def _ran(report_input: ReportInput, aspect: str | None, arm: str) -> bool:
    board = aspect_board(report_input, aspect)
    return not board or arm in board


def _shared_said(contrast: Contrast, forms: PageForms) -> str:
    """That a row's two values are over the cases both arms ran, with how many where the input counts them."""
    count = contrast.baseline_n_cases
    counted = forms.count(count).text if count is not None else ""
    return SHARED_CASES.format(cases=cases_counted(count, counted))


def _row(
    report_input: ReportInput,
    compared: Sequence[Contrast],
    aspect: tuple[str | None, str],
    arm: str,
    measure: str,
    look: PageLook,
    control: str,
    forms: PageForms,
    *,
    several: bool,
) -> DocCompareRow | None:
    place, place_name = aspect
    contrast = _contrast(compared, place, arm, measure)
    shared = contrast_levels(report_input, contrast) if contrast is not None else None
    values = {
        held: _value(report_input, place, held, measure, forms, level)
        for held, level in zip((control, arm), shared or (None, None), strict=True)
    }
    if all(value is None for value in values.values()):
        return None
    said = {
        held: value if value is not None else NOT_READ if _ran(report_input, place, held) else NOT_RUN
        for held, value in values.items()
    }
    name = look.arm(arm).name
    # Where each row names its own arm, its verdict does not name it again; nor does one repeat a long name its column has.
    said_arm = "" if several or len(name) > NAME_CHARS else name
    luck, so = "", NOT_COMPARED
    strength: Literal["shown", "likely", "chance", "lead", "none"] = "none"
    read, drawn, change, no_range = None, None, "", ""
    spend = _is_spend(report_input, measure)
    if None not in values.values():
        luck = LUCK_UNKNOWN
        read = contrast_luck(report_input, contrast) if contrast is not None else None
        if read is not None:
            luck, so, strength = read.figure, read.verdict(said_arm), read.band
        elif contrast is not None and (held := not_judged(contrast.luck_withheld)) is not None:
            so = held.head
        elif contrast is not None:
            so = _by_the_engine(report_input, contrast, said_arm, forms)
        if contrast is not None:
            size = printed_change(report_input, contrast)
            change = forms.change(measure, size, kind=_kind(contrast)).text if size is not None else ""
            drawn = _range(contrast, read, size, change, forms)
        no_range = _no_range(contrast, read) if drawn is None else ""
    return DocCompareRow(
        aspect=label_case(place_name),
        arm=name,
        over=_shared_said(contrast, forms) if shared is not None and contrast is not None else "",
        control_value=said[control],
        control_own=(_value(report_input, place, control, measure, forms, None) or "") if shared else said[control],
        value=said[arm],
        luck=luck,
        so=so,
        strength=strength,
        way=_way(read) if read is not None else "",
        within=read is not None and read.within,
        shown=read is not None and read.shown,
        change=change,
        range=drawn,
        no_range=no_range,
        amounts=_amounts(report_input, place, (control, arm), measure, shared) if spend else None,
        token=look.arm(arm).token,
        too_few=read is not None and read.too_few,
        quiet=read is not None and read.luck >= HALF_THE_TIME and not read.too_few and not read.undecided,
    )


def _unit_once(rows: Sequence[DocCompareRow]) -> tuple[list[DocCompareRow], str]:
    """The rows with the unit every value shares taken off each, and that unit; as they are where they share none."""
    values = [value for row in rows for value in (row.control_value, row.value) if value not in (NOT_RUN, NOT_READ)]
    matched = [_UNIT_AFTER.match(value) for value in values]
    units = {match["unit"] if match is not None else "" for match in matched}
    if len(units) != 1 or not (unit := units.pop()):
        return list(rows), ""
    return [
        row.model_copy(
            update={
                "control_value": row.control_value.removesuffix(unit),
                "control_own": row.control_own.removesuffix(unit),
                "value": row.value.removesuffix(unit),
                "change": row.change.removesuffix(unit),
                "range": _without(row.range, unit),
            }
        )
        for row in rows
    ], unit.strip()


def _without(drawn: DocRange | None, unit: str) -> DocRange | None:
    if drawn is None:
        return None
    # prose-canary: allow — DocRange.text is the range code printed from two figures, not a model's
    return drawn.model_copy(update={"text": drawn.text.removesuffix(unit)})


#: An aspect: its id, None for a table over every case, and its reader name.
type _Place = tuple[str | None, str]

#: Each row the table could hold, by measure, aspect and arm; None where the measure was not read there.
type _Rows = Mapping[tuple[str, _Place, str], DocCompareRow | None]


def _silent(read: _Rows, places: Sequence[_Place]) -> list[_Place]:
    """The aspects every row of which has too few cases to say anything: a line under the table says so once each, in
    place of rows that each say nothing. None where no other aspect would be left, since the table is then theirs."""
    silent = []
    for place in places:
        rows = [row for (_, on, _), row in read.items() if on == place and row is not None]
        if rows and all(row.too_few for row in rows):
            silent.append(place)
    held = {place for (_, place, _), row in read.items() if row is not None}
    return silent if held - set(silent) else []


def _at_one_end(
    compared: Sequence[Contrast], read: _Rows, places: Sequence[_Place], silent: Sequence[_Place]
) -> list[tuple[str, _Place]]:
    """The measures every arm reads at one end of (none or all of a share) on an aspect with too few cases to say
    anything: such rows compare nothing, and first on the page they would open it on nothing, so a line under the table
    says each. None where that would leave the table no row."""
    ended = []
    for measure, place in dict.fromkeys((measure, place) for measure, place, _ in read):
        rows = {key: row for key, row in read.items() if key[:2] == (measure, place) and row is not None}
        held = [_contrast(compared, place[0], arm, measure) for _, _, arm in rows]
        ends = {one.baseline if one is not None and not one.delta else None for one in held}
        shares = all(value.endswith("%") for row in rows.values() for value in (row.control_value, row.value))
        if place not in silent and len(ends) == 1 and ends <= {0.0, 1.0} and shares:
            if all(row.too_few for row in rows.values()):
                ended.append((measure, place))
    kept = [key for key, row in read.items() if row is not None and key[1] not in silent and key[:2] not in ended]
    return ended if kept else []


def _too_few_said(
    report_input: ReportInput,
    place: _Place,
    read: _Rows,
    look: PageLook,
    forms: PageForms,
    measure: str | None = None,
) -> str:
    """An aspect with too few cases, in a line: ``Career arc: only 5 cases, too few to tell (every version passed 0 of
    5).``, what passed said where every arm's count is one count; or, given a ``measure``, that measure alone on the
    aspect, with what every arm read (:func:`_at_one_end`)."""
    rows = [row for (key, on, _), row in read.items() if on == place and measure in (None, key) and row is not None]
    row = next((row for row in rows if row.too_few), rows[0])
    board = aspect_board(report_input, place[0])
    counts = {(row.passed, row.usable) for arm, row in board.items() if arm in look.arms}
    passed, usable = counts.pop() if len(counts) == 1 else (None, None)
    alike = ALL_ALIKE.format(value=row.value) if measure is not None else ""
    if measure in (None, TRIAL_PASS_NAME) and passed is not None and usable:
        alike = ALL_PASSED.format(passed=forms.count(passed).text, usable=forms.count(usable).text)
    aspect = label_case(place[1])
    if measure is not None:
        name = label_case(_reader_name(report_input, measure, look))
        aspect = ALL_ALIKE_ON.format(measure=name, aspect=aspect) if place[0] is not None else name
    return TOO_FEW_ON.format(aspect=aspect, said=row.so, passed=alike)


def _shared_notes(
    report_input: ReportInput,
    compared: Sequence[Contrast],
    read: dict[tuple[str, _Place, str], DocCompareRow | None],
    base: str,
    look: PageLook,
    forms: PageForms,
    *,
    several: bool,
) -> list[str]:
    """Where an arm's rows on an aspect all leave out one same case, that said once under the table, its rows' own aside
    taken off: a line each on one missing case would outweigh the figures. More missing cases stay on the rows, where
    they change what is compared."""
    asides: dict[tuple[str, int], list[str]] = {}
    for place, arm in dict.fromkeys((place, arm) for _, place, arm in read):
        rows = {key: row for key, row in read.items() if key[1:] == (place, arm) and row is not None}
        held = [_contrast(compared, place[0], arm, measure) for measure, _, _ in rows]
        counts = {
            one.baseline_n_cases if one is not None and row.over else None for one, row in zip(held, rows.values())
        }
        shared = counts.pop() if len(counts) == 1 else None
        board = aspect_board(report_input, place[0])
        most = max((row.cases or 0 for row in board.values()), default=0)
        if shared is None or most - shared != 1:
            continue
        asides.setdefault((arm, shared), []).append(place[1])
        read.update({key: row.model_copy(update={"over": ""}) for key, row in rows.items()})
    return [
        (OVER_SHARED_ARM if several else OVER_SHARED).format(
            places=listed(places),
            arm=look.arm(arm).name,
            base=base,
            cases=cases_counted(cases, forms.count(cases).text),
        )
        for (arm, cases), places in asides.items()
    ]


#: The most arms the line on the ones left out names; past it, it counts them.
_NAMED_OTHERS = 4


def _others_said(
    report_input: ReportInput,
    compared: Sequence[Contrast],
    places: Sequence[_Place],
    arms: Sequence[str],
    measure: str,
    base: str,
    look: PageLook,
    forms: PageForms,
) -> str:
    """What the arms the table leaves out came to on its first measure, those that came to one thing together: ``Pass
    rate of the others against C: S, no clear difference; K, likely worse, not shown.`` Counted, past a few of them."""
    came: dict[str, list[str]] = {}
    for arm in look.ordered(arms):
        said: dict[str, list[str]] = {}
        for place, name in places:
            contrast = _contrast(compared, place, arm, measure)
            read = contrast_luck(report_input, contrast) if contrast is not None else None
            if read is not None:
                said.setdefault(read.said, []).append(name)
        if said:
            one = next(iter(said)) if len(said) == 1 else ""
            words = one or listed([f"{verdict} on {listed(names)}" for verdict, names in said.items()])
            came.setdefault(words, []).append(look.arm(arm).name)
    if not came:
        return ""
    few = sum(len(names) for names in came.values()) <= _NAMED_OTHERS
    parts = [
        OTHERS_ALIKE.format(arms=listed(names) if few else forms.count_in_words(len(names)), said=words)
        for words, names in came.items()
    ]
    name = label_case(_reader_name(report_input, measure, look))
    return OTHERS_SAID.format(measure=name, base=base, others="; ".join(parts))


def _withheld_said(
    compared: Sequence[Contrast],
    places: Sequence[_Place],
    arms: Sequence[str],
    measures: Sequence[str],
    look: PageLook,
) -> list[str]:
    """A line for each reason a comparison the table makes is given no luck figure for: of the aspect, where that holds of
    every version the campaign compares there, else of the versions it holds of, by name, since the others were judged."""
    said = []
    for why, held in LUCK_WITHHELD.items():
        on: dict[str, list[str]] = {}
        for place, name in places:
            its = [one for one in compared if one.aspect == place and one.measure in measures]
            without = {one.arm for one in its if one.luck_withheld == why}
            if not without & set(arms):
                continue
            whole = all(one.luck_withheld == why for one in its)
            named = "" if whole else listed([look.arm(arm).name for arm in arms if arm in without])
            on.setdefault(named, []).append(label_case(name))
        if on:
            which = [
                VERSIONS_ON.format(arms=named, places=listed(on[named])) if named else listed(on[named]) for named in on
            ]
            said.append(held.long.format(which=listed(which)))
    return said


def _unknown_said(
    report_input: ReportInput,
    compared: Sequence[Contrast],
    places: Sequence[_Place],
    arms: Sequence[str],
    measures: Sequence[str],
    base: str,
    look: PageLook,
) -> list[str]:
    """Why a gap in the pass is said no more strongly, where trials whose pass is unknown are the reason, and the trials a
    gap leaves out, since its measure declares no range, each test once."""
    found: dict[str, list[str]] = {}
    for place, name in places:
        for arm in arms:
            for measure in measures:
                contrast = _contrast(compared, place, arm, measure)
                read = contrast_luck(report_input, contrast) if contrast is not None else None
                left_out = sum(contrast.unread_left_out or ()) if contrast is not None else 0
                failed = (contrast.failed_left_out or 0) if contrast is not None else 0
                # A measure with no range that leaves out failed trials counts them itself, once.
                held_open = read.unknown_said(look.arm(arm).name, base) if read is not None and not failed else None
                on = label_case(_reader_name(report_input, measure, look))
                for said in (held_open, unread_trials_said(0, left_out, failed, on=on)):
                    if said and said not in found.setdefault(name, []):
                        found[name].append(said)
    return [f"{label_case(name)}: {'; '.join(said)}." for name, said in found.items() if said]


def _lost_leads_said(
    report_input: ReportInput,
    compared: Sequence[Contrast],
    places: Sequence[_Place],
    arms: Sequence[str],
    base: str,
    look: PageLook,
    forms: PageForms,
) -> list[str]:
    """For each version the pass rate calls better, or within its margin, and that lost more of its trials to the test setup
    than the one it is read against, what its rate would be had they failed
    (:func:`~threetears.evals.analysis.style.lost_lead_said`): once for each version and aspect. None where the two rates print
    alike."""
    said: dict[tuple[str, str], str] = {}
    for place, name in places:
        board = aspect_board(report_input, place)
        for arm in arms:
            contrast = _contrast(compared, place, arm, TRIAL_PASS_NAME)
            read = contrast_luck(report_input, contrast) if contrast is not None else None
            if read is None or not (read.shown or read.within):
                continue
            ahead, behind = (base, arm) if read.shown and read.better is False else (arm, base)
            its, other = board.get(ahead), board.get(behind)
            if its is None or other is None or not (its.usable and its.ran and other.ran) or its.passed is None:
                continue
            (lost, fewer) = (sum(n for cause, n in row.lost.items() if cause != "pass_unread") for row in (its, other))
            if lost * other.ran <= fewer * its.ran:
                continue
            shares = (its.passed / its.usable, its.passed / (its.usable + lost))
            now, failed = (forms.level(TRIAL_PASS_NAME, share, kind="trial").text for share in shares)
            if now != failed:
                sentence = lost_lead_said(
                    look.arm(ahead).name,
                    look.arm(behind).name,
                    lost=((lost, its.ran), (fewer, other.ran)),
                    rates=(now, failed),
                )
                said.setdefault((ahead, name), sentence if len(places) == 1 else f"{label_case(name)}: {sentence}")
    return list(said.values())


def _shown_behind(
    report_input: ReportInput, compared: Sequence[Contrast], places: Sequence[_Place], arm: str, measure: str
) -> bool:
    """Whether an arm is shown worse on a test, and shown or likely better on none."""
    held = [_contrast(compared, place, arm, measure) for place, _ in places]
    read = [luck for one in held if one is not None and (luck := contrast_luck(report_input, one)) is not None]
    worse = any(one.better is False and one.shown for one in read)
    return worse and not any(one.better and one.told for one in read)


def _reader_name(report_input: ReportInput, measure: str, look: PageLook) -> str:
    if measure == TRIAL_PASS_NAME:
        return PASS_RATE_NAME
    return look.reader("judged" if measure in report_input.judged else "measure", measure)


def _stands_on(
    report_input: ReportInput,
    compared: Sequence[Contrast],
    places: Sequence[_Place],
    arm: str,
    measures: Sequence[str],
    look: PageLook,
    forms: PageForms,
    *,
    alone: bool,
) -> str:
    """What the call on one arm stands on: the figure of its surest row the campaign is decided on, named where the arm has
    several, how many comparisons it was read among, how many cases each was, and which read this is where that was not
    planned: ``Billing: luck alone would do this 0.4% of the time, over 3 comparisons. 20 cases, each run 6 times.`` What an
    arm costs is that row only where nothing else of it is shown. The cases are said where the arm is compared ``alone``:
    beside others they are said once for all, over the table. Empty where the campaign is decided on none of its rows."""
    read = [
        (luck, name, SURE_COST if _is_spend(report_input, measure) else _reader_name(report_input, measure, look))
        for place, name in places
        for measure in measures
        if (one := _contrast(compared, place, arm, measure)) is not None
        and (luck := contrast_luck(report_input, one)) is not None
        and luck.over is not None
        and not luck.undecided
    ]
    if not read:
        return ""
    surest, test, measured = min(read, key=lambda each: (not each[0].shown, each[2] == SURE_COST, each[0].luck))
    over = STANDS_OVER.format(count=forms.count(surest.over or 0).text) if (surest.over or 0) > 1 else ""
    tests, kinds = {name for _, name, _ in read}, {kind for _, _, kind in read}
    row = f"{measured} on {test}" if len(tests) > 1 and len(kinds) > 1 else test if len(tests) > 1 else measured
    template = STANDS_ON if len(tests) > 1 or len(kinds) > 1 else STANDS_ALONE
    # A figure at half the time or more is no footing: the words before it say that nothing is decided. Nor is one beside
    # "no worse than the margin", which the margin's own test shows whatever the gap's luck.
    parts = (
        []
        if surest.luck >= HALF_THE_TIME or (surest.within and not surest.shown)
        else [template.format(test=label_case(row), luck=luck_said(surest.luck, over=surest.over), over=over)]
    )
    arms = [arm, *(one for one in {contrast.control for contrast in compared} if one is not None)]
    depth = _depth(report_input, arms, [place for place, _ in places], forms)
    if alone and depth is not None:
        parts.append(STANDS_CASES.format(**depth))
    looks = max(
        (one.looks for one in report_input.aspects if one.looks is not None and one.looks.taken),
        key=lambda one: one.taken or 0,
        default=None,
    )
    if parts and looks is not None and looks.planned is None and (looks.taken or 0) > 1:
        read_at = READ_TWICE if looks.taken == 2 else READ_TIMES.format(count=forms.count(looks.taken or 0).text)
        parts.append(STANDS_LOOK.format(times=read_at))
    return " ".join(parts)


def _lead_lucks(
    report_input: ReportInput,
    compared: Sequence[Contrast],
    places: Sequence[_Place],
    arms: Sequence[str],
    measures: Sequence[str],
    look: PageLook,
) -> dict[tuple[str, str], str]:
    """How often luck alone would give an arm's gap on a measure the campaign is not decided on, the least to the most over
    its tests, by the arm's name and the measure; none where no test has a figure to print."""
    found = {}
    for arm in arms:
        for measure in measures:
            read = [
                luck.luck
                for place, _ in places
                if (one := _contrast(compared, place, arm, measure)) is not None
                and (luck := contrast_luck(report_input, one)) is not None
                and luck.lead
                and not luck.silent
            ]
            if read:
                low, high = luck_share(min(read)), luck_share(max(read))
                found[look.arm(arm).name, measure] = low if low == high else interval_beside(low, high)
    return found


def _quiet_everywhere(groups: Sequence[DocCompareGroup]) -> set[tuple[str, str]]:
    """The aspects and arms on which luck alone would give every measure's gap at least half the time: a page sets one
    row of them side by side, so an arm luck would seldom give one measure's gap of keeps its row on the others."""
    rows = [((row.aspect, row.arm), row.quiet) for group in groups for row in group.rows]
    return {key for key, _ in rows} - {key for key, quiet in rows if not quiet}


def _gathered(group: DocCompareGroup, gone: Collection[tuple[str, str]], *, several: bool) -> DocCompareGroup:
    """A measure's rows with the ones in ``gone`` named in one line."""
    quiet = [row for row in group.rows if (row.aspect, row.arm) in gone]
    if len(quiet) < 2:
        return group
    arms: dict[str, list[str]] = {}
    for row in quiet:
        arms.setdefault(row.aspect, []).append(row.arm)
    named = listed([f"{aspect} ({listed(those)})" if several else aspect for aspect, those in arms.items()])
    rows = [row for row in group.rows if (row.aspect, row.arm) not in gone]
    return group.model_copy(update={"rows": rows, "quiet": LEFT_OUT_ON.format(places=named)})


def _pass_head(report_input: ReportInput, arms: Sequence[str], aspects: Sequence[str | None], forms: PageForms) -> str:
    """What heads the pass rate's columns: what a pass is, where every aspect's rule says, and how many tries each rate is
    over, a range where they differ."""
    rules = [aspect.pass_rule for aspect in report_input.aspects if aspect.pass_rule is not None]
    stated = bool(rules) and all(rule.checks or rule.dimensions for rule in rules)
    head = PASS_HEAD["unstated" if not stated else "declared" if any(rule.declared for rule in rules) else "every"]
    boards = [aspect_board(report_input, aspect) for aspect in aspects]
    counts = [row.usable for board in boards for arm, row in board.items() if arm in arms and row.usable]
    depth = _depth(report_input, arms, aspects, forms)
    if depth is not None:
        return TRIES_SAID.format(head=head, **depth)
    return TRIES_UNKNOWN.format(head=head, count=_least_to_most(counts, forms)) if counts else head


def _least_to_most(counts: Sequence[int], forms: PageForms) -> str:
    low, high = min(counts), max(counts)
    least, most = forms.count(low).text, forms.count(high).text
    return least if low == high else interval_beside(least, most)


def _precision(report_input: ReportInput, aspect: str | None, arm: str, base: str) -> Precision | None:
    """What limits an arm's change in pass rate from the arm the table reads it against: the aspect's reading of it
    against the control, or, with no control, the aspect's reading of the two as a pair."""
    for held in report_input.aspects:
        if held.id == aspect:
            against_control = next((one.precision for one in held.readings if one.arm == arm), None)
            pair = next((one.precision for one in held.pairs if set(one.arms) == {arm, base}), None)
            return against_control or pair
    return None


def _paired_cases(report_input: ReportInput, aspect: str | None, arm: str, base: str) -> int | None:
    """The cases an arm's pass rate was paired over with the arm the table reads it against; None where it was not. A
    test holds them as a figure of its own; a comparison no test read, in a campaign with no control, holds its count."""
    tested = held_figure(f"settle.{TRIAL_PASS_NAME}.{aspect}.{arm}.{base}.cases", report_input)
    if tested is not None:
        return int(tested.value) if isinstance(tested.value, int | float) else None
    read = _contrast(read_from(report_input, report_input.exploratory, base), aspect, arm, TRIAL_PASS_NAME)
    return read.n_cases if read is not None and read.paired else None


def _missed_said(
    report_input: ReportInput, places: Sequence[_Place], arms: Sequence[str], base: str, forms: PageForms
) -> str:
    """How big a real gap in pass rate the page's own words can miss on this many cases, so that "no clear
    difference" is not read as "the same". It is the size of a plain paired test at the luck a gap is shown at among the
    comparisons the campaign is decided on, or, on a page of none, at the most luck a gap reads as
    likely at; so it says nothing of the
    test a margin or a floor is read by (:func:`_strict_reach_said`). A quick comparison's words read the bet that calls it,
    so its size is that bet's."""
    compared = read_from(report_input, [*report_input.contrasts, *report_input.exploratory], base)
    decides = [
        read
        for one in report_input.every_contrast
        if one.luck_over is not None and (read := contrast_luck(report_input, one)) is not None
    ]
    # Two versions the input compares only with a third are held to what every pair of the campaign's is.
    unread = min((1.0 - read.range_level for read in decides), default=LUCK_EDGE)

    def size(aspect: str | None, arm: str) -> float | None:
        held = _contrast(compared, aspect, arm, TRIAL_PASS_NAME)
        read = contrast_luck(report_input, held) if held is not None else None
        if read is not None and read.at_most:
            return _strict_size(report_input, aspect, arm, base)
        edge = 1.0 - read.range_level if read is not None else unread
        paired = _paired_cases(report_input, aspect, arm, base)
        precision = _precision(report_input, aspect, arm, base)
        spread = float(precision.case_spread or 0.0) if precision is not None else 0.0
        if paired is None or spread <= 0:
            return None
        # Over so few cases the row says so itself, and a size read off a normal's tail would promise too much.
        few = paired < read.needs if read is not None and read.needs is not None else too_few_cases(paired)
        return None if few else paired_detectable_difference(paired, spread, alpha=edge)

    called = decides or any(one.luck_at_most for one in compared)
    return _reach_said(MISSED_UNSHOWN if called else MISSED_GAP, places, arms, size, forms)


def _strict_size(report_input: ReportInput, aspect: str | None, arm: str, base: str) -> float | None:
    """The gap in pass rate the test a decision is read by would usually call on an arm's cases, in points."""
    figure = held_figure(f"settle.{TRIAL_PASS_NAME}.{aspect}.{arm}.{base}.detectable_gap_strict", report_input)
    return float(figure.value) if figure is not None and isinstance(figure.value, int | float) else None


def _strict_reach_said(
    report_input: ReportInput, places: Sequence[_Place], arms: Sequence[str], base: str, forms: PageForms
) -> str:
    """How big a gap in pass rate the test a margin is read by would usually call on this many cases, where the page's own
    words read another (:func:`_missed_said`)."""
    compared = read_from(report_input, [*report_input.contrasts, *report_input.exploratory], base)

    def size(aspect: str | None, arm: str) -> float | None:
        held = _contrast(compared, aspect, arm, TRIAL_PASS_NAME)
        return None if held is not None and held.luck_at_most else _strict_size(report_input, aspect, arm, base)

    return _reach_said(STRICT_REACH, places, arms, size, forms)


def _reach_said(
    said: str,
    places: Sequence[_Place],
    arms: Sequence[str],
    size: Callable[[str | None, str], float | None],
    forms: PageForms,
) -> str:
    """A size in points over the tests, the least to the most, each at its arm hardest to tell from the control. Empty
    where no test holds one."""
    gaps = {}
    for place in places:
        held = [points for arm in arms if (points := size(place[0], arm)) is not None]
        if held:
            gaps[place] = min(int(forms.whole_points(max(held)).digits), 100)
    if not gaps:
        return ""
    on = MISSED_ON.format(places=listed([label_case(name) for _, name in gaps])) if len(gaps) < len(places) else ""
    varies = SIZE_VARIES if len(set(gaps.values())) > 1 else ""
    return said.format(points=_least_to_most(list(gaps.values()), forms), on=on, varies=varies)


def _depth(
    report_input: ReportInput, arms: Sequence[str], aspects: Sequence[str | None], forms: PageForms
) -> dict[str, str] | None:
    """How many cases stand behind each figure and how often each was tried, a range where the arms or the aspects
    differ; None where the input does not count them for every aspect."""
    held = {aspect.id: aspect.depth or {} for aspect in report_input.aspects}
    ran = [{arm: depth for arm, depth in held.get(aspect or "", {}).items() if arm in arms} for aspect in aspects]
    if not ran or not all(ran):
        return None
    depths = [depth for by_arm in ran for depth in by_arm.values() if depth.cases and depth.repeats_per_case]
    if not depths:
        return None
    times = {int(end) for depth in depths for end in (depth.repeats_per_case[0], depth.repeats_per_case[-1])}
    tried = TRIED_ONCE if times == {1} else TRIED_TIMES if len(times) == 1 else TRIED_UP_TO
    tries = tried.format(count=forms.count(max(times)).text)
    return {"cases": _least_to_most([depth.cases for depth in depths], forms), "tries": tries}


def _promise_said(report_input: ReportInput, arms: Sequence[str], places: Sequence[_Place], forms: PageForms) -> str:
    """What "shown" promises over the cases the table's rows are read on
    (:func:`~threetears.evals.analysis.report.luck_words.shown_means`); empty where the input does not count them."""
    aspects = [place for place, _ in places]
    if _depth(report_input, arms, aspects, forms) is None:
        return ""
    held = {aspect.id: aspect.depth or {} for aspect in report_input.aspects}
    meta = report_input.meta
    return shown_means(
        float(meta.called_at_most) if meta.called_at_most is not None else None,
        fewest=min(
            one.cases for aspect in aspects for arm, one in held[aspect or ""].items() if arm in arms and one.cases
        ),
        unknown=meta.called_unknown,
        apart=meta.ran_apart,
    )


def _spread(sizes: Sequence[str]) -> str:
    """Sizes as the range they span, the unit they share said once: ``3 to 7 points``, ``$0.10 to $0.44 per 1,000``. A
    size is ranked by the number it prints."""
    parts = [_UNIT_AFTER.match(size) for size in sizes]
    units = {part["unit"] if part is not None else "" for part in parts}
    unit = units.pop() if len(units) == 1 else ""
    numbers = sorted({size.removesuffix(unit) for size in sizes}, key=lambda size: (_printed(size), size))
    amounts = numbers[0] if len(numbers) == 1 else interval_beside(numbers[0], numbers[-1])
    return amounts + ((" point" if amounts == "1" else " points") if unit == " pts" else unit)


def _printed(size: str) -> float:
    """The number a printed size opens on, its currency mark and separators left out."""
    number = re.search(r"\d+(?:\.\d+)?", size.replace(",", ""))
    return float(number.group()) if number is not None else 0.0


def _size(measure: str, delta: float, kind: Literal["trial", "measure", "judged"], forms: PageForms) -> str:
    """How far apart two copies read, with no sign: neither is the better one."""
    return forms.change(measure, delta, kind=kind).text.lstrip("+-\N{MINUS SIGN}")


def _run_twice(
    report_input: ReportInput, aspects: Sequence[str | None], arms: Sequence[str], reading: str
) -> list[tuple[str, float]]:
    """How far each aspect's check of the rig read one of the table's arms from itself, with that arm: one check an
    aspect, the first arm's in the table's order."""
    keys = {arm.id: arm.variant_key for arm in report_input.arms}
    checks = {held.id: held.aa for held in report_input.aspects}
    found = []
    for aspect in aspects:
        apart = [
            (arm, float(check.delta))
            for arm in arms
            for check in checks.get(aspect or "", [])
            if check.reading == reading and check.delta is not None and check.covers_arms == [keys[arm]]
        ]
        found += apart[:1]
    return found


def _scale_said(
    report_input: ReportInput,
    compared: Sequence[Contrast],
    aspects: Sequence[str | None],
    arms: Sequence[str],
    base: str,
    measure: str,
    look: PageLook,
    forms: PageForms,
    *,
    named: bool,
) -> str:
    """How far one version run twice read apart on a measure, as the range over its aspects: sizes alone, since two copies
    have no better side. It names the control where the checks show it was the one run twice (they speak for several candidates'
    contrasts at once, which only the control's copy does), and, in a campaign with no control, whose checks cover the arm
    run twice itself, that arm; empty where no such check is held."""
    on = SCALE_ON.format(measure=_reader_name(report_input, measure, look)) if named else ""
    if look.control is None:
        kinds = [_kind(contrast) for contrast in compared if contrast.measure == measure]
        kind = kinds[0] if kinds else "measure"
        apart = _run_twice(report_input, aspects, [base, *arms], check_reading(kind, measure))
        if apart:
            twice = look.arm(apart[0][0]).name if len({arm for arm, _ in apart}) == 1 else ONE_VERSION
            amounts = _spread([_size(measure, delta, kind, forms) for _, delta in apart])
            return SCALE_SAID.format(version=twice, amounts=amounts, on=on)
    held = []
    for aspect in aspects:
        contrasts = [_contrast(compared, aspect, arm, measure) for arm in arms]
        checks = [
            (one, one.aa) for one in contrasts if one is not None and one.aa is not None and one.aa.delta is not None
        ]
        held += checks[:1]
    if not held:
        return ""
    sizes = [_size(measure, float(check.delta or 0.0), _kind(contrast), forms) for contrast, check in held]
    control = look.control
    several = any(len(check.covers_arms) > 1 for _, check in held)
    twice = control.name if control is not None and several else ONE_VERSION
    return SCALE_SAID.format(version=twice, amounts=_spread(sizes), on=on)


def _base_said(report_input: ReportInput, base: str, look: PageLook) -> str:
    """What the arm the table reads the others against is, once: ``C is the reference: today's prompt.`` Only where the
    campaign describes it, or it is a reference set to something of its own: its column's place says what the others are
    read against, and that nothing changed for it tells a reader who does not know the settings nothing."""
    arm = next(arm for arm in report_input.arms if arm.id == base)
    if (arm.role == "control" and not arm.description) or left_alone(report_input, arm):
        return ""
    held = report_input.base_arm
    said = arm_is_said(report_input, arm) if held is not None and held.id == base else ""
    return f"{look.arm(base).name} is {said}." if said else ""


def compare_table(
    report_input: ReportInput, compare: PageCompare, look: PageLook, *, forms: PageForms, also: bool = False
) -> DocCompare | None:
    """Page one's comparison table (this module's account).

    :param report_input: The report input the document was written from.
    :param compare: What the document compares; an arm or a measure the input does not hold draws no row.
    :param look: The page's look.
    :param forms: The page's forms, which spell each value.
    :param also: Whether the document says a line of its own on the arms the table leaves out, which then takes one of
        the lines under it.
    :return: The table; None where nothing says which arm to read the others against, or nothing named has a figure on
        it.
    """
    base = compared_with(report_input, compare)
    if base is None or base not in look.arms:
        return None
    control = look.arm(base)
    compared = read_from(report_input, [*report_input.contrasts, *report_input.exploratory], base)
    arms = [arm for arm in compare.arms if arm in look.arms and arm != control.id]
    places: list[tuple[str | None, str]] = [
        (aspect.id, look.reader("aspect", aspect.id)) for aspect in report_input.aspects
    ] or [(None, "Every case")]
    arms_said = len(arms) > 1
    read = {
        (measure, place, arm): _row(
            report_input,
            compared,
            place,
            arm,
            measure,
            look,
            control.id,
            forms,
            several=arms_said,
        )
        for measure in compare.measures
        for place in places
        for arm in arms
    }
    # The aspects a row reads: one nothing was read on has no cases a call stands on.
    read_on = [place for place in places if any(row is not None and on == place for (_, on, _), row in read.items())]
    silent = _silent(read, places)
    ended = _at_one_end(compared, read, places, silent)
    few = [_too_few_said(report_input, place, read, look, forms) for place in places if place in silent]
    few += [_too_few_said(report_input, place, read, look, forms, measure) for measure, place in ended]
    fell: dict[tuple[str, str], list[DocCompareRow]] = {}
    for (measure, _, arm), row in read.items():
        if row is not None and (row.luck or row.no_range):
            fell.setdefault((look.arm(arm).name, measure), []).append(row)
    sure = how_sure(
        fell,
        {measure: _reader_name(report_input, measure, look) for measure in compare.measures},
        [measure for measure in compare.measures if _is_spend(report_input, measure)],
        controlled=look.control is not None,
        stands={
            look.arm(arm).name: _stands_on(
                report_input, compared, read_on, arm, compare.measures, look, forms, alone=not arms_said
            )
            for arm in arms
        },
        leads=_lead_lucks(report_input, compared, places, arms, compare.measures, look),
        forms=forms,
    )
    shared = _shared_notes(report_input, compared, read, control.name, look, forms, several=arms_said)
    groups: list[DocCompareGroup] = []
    unread: list[str] = []
    missed = strict = ""
    for measure in compare.measures:
        shown = [place for place in places if place not in silent and (measure, place) not in ended]
        held = [(place, arm, read[measure, place, arm]) for place in shown for arm in arms]
        rows, unit = _unit_once([row for _, _, row in held if row is not None])
        name = label_case(_reader_name(report_input, measure, look))
        if rows:
            titled, passes = f"{name}, {unit}" if unit else name, measure == TRIAL_PASS_NAME
            on = [place for place, _ in shown]
            head = _pass_head(report_input, [control.id, *arms], on, forms) if passes else titled
            spend = _is_spend(report_input, measure)
            groups.append(DocCompareGroup(measure=titled, head=head, spend=spend, passes=passes, rows=rows))
            if passes:
                missed = _missed_said(report_input, shown, arms, control.id, forms)
            # How far off the test that decides reaches is held against the control alone.
            if passes and look.control is not None and look.control.id == control.id:
                strict = _strict_reach_said(report_input, shown, arms, control.id, forms)
            if missing := list(dict.fromkeys(place for place, _, row in held if row is None)):
                named = listed([label_case(place_name) for _, place_name in missing])
                unread.append(NOT_READ_ON.format(measure=name, places=named))
    if not groups:
        return None
    # What the lines under the table say of its first measure is of the first one it still holds a row of.
    drawn = [
        measure
        for measure in compare.measures
        if any(place not in silent and (measure, place) not in ended for place in places)
    ]
    leads = []
    if TRIAL_PASS_NAME in compare.measures:
        leads = _lost_leads_said(report_input, compared, read_on, arms, control.id, look, forms)
    unread += _withheld_said(compared, places, arms, compare.measures, look)
    unread += _unknown_said(report_input, compared, places, arms, compare.measures, control.name, look)
    drawn_rows = [row for group in groups for row in group.rows]
    figured = any(row.strength != "none" for row in drawn_rows)
    # The lines on luck speak of what the rows show: with none of what decides here, of a figure's own luck alone.
    lucks = {
        label_case(place[1]): [
            luck
            for measure in drawn
            for arm in arms
            if place not in silent and (measure, place) not in ended and read[measure, place, arm] is not None
            if (one := _contrast(compared, place[0], arm, measure)) is not None
            if (luck := contrast_luck(report_input, one)) is not None
        ]
        for place in places
    }
    decided = any(luck.over is not None for held in lucks.values() for luck in held)
    # With none held on any aspect the campaign planned none, and this is the first.
    looks = [one.looks for one in report_input.aspects if one.looks is not None]
    explained = (
        luck_explained(
            lucks, rereads=not looks or any(read_share(one.planned, one.taken) < 1 for one in looks), leads=True
        )
        if figured
        else ""
    )
    first = drawn[0]
    shown = [place for place in places if place not in silent and (first, place) not in ended]
    aspects = [place for place, _ in shown]
    others = {contrast.arm for contrast in compared if contrast.arm != control.id}
    # A best is picked only among versions still in the running, and of two there is nothing to pick from.
    running = [arm for arm in others if not _shown_behind(report_input, compared, shown, arm, first)]
    tried = BEST_OF if figured and look.control is None and len(running) > 1 else ""
    left = ""
    if look.control is None:
        left = _others_said(report_input, compared, shown, sorted(others - set(arms)), first, control.name, look, forms)
    # A reader takes the points of a line that also says what a pass is for the pass rate's; any other measure is named.
    scale = _scale_said(report_input, compared, aspects, arms, base, first, look, forms, named=first != TRIAL_PASS_NAME)
    line = ""
    drawn_ranges = [row.range for group in groups if not group.spend for row in group.rows if row.range is not None]
    if drawn_ranges:
        colour = LINE_COLOURS.get(look.arm(arms[0]).token, ANY_COLOUR) if not arms_said else ANY_COLOUR
        head = likely_range_head([one.adjusted for one in drawn_ranges])
        line = RANGE_SAID.format(colour=colour, head=f"{head[0].lower()}{head[1:]}")
    # Page one says what its figures stand on: over the pass rate's columns, else in a line.
    depth = _depth(report_input, [control.id, *arms], aspects, forms)
    cases = CASES_SAID.format(**depth) if depth is not None and not any(group.passes for group in groups) else ""
    # Under what luck is, and above any line that may be folded: what "shown" promises is said on every page that shows.
    promise = _promise_said(report_input, [control.id, *arms], read_on, forms) if decided else ""
    notes = [
        " ".join(said for said in (line, explained, scale) if said),
        promise,
        " ".join(said for said in (_base_said(report_input, base, look), cases, *leads, *few, *unread) if said),
        " ".join(said for said in (*shared, left, tried) if said),
    ]
    lines = [note for note in notes if note]
    room = _LINES - also + bool(promise)
    if len({(row.aspect, row.arm) for group in groups for row in group.rows}) > _MANY_ROWS:
        gone = _quiet_everywhere(groups)
        groups = [_gathered(group, gone, several=arms_said) for group in groups]
    return DocCompare(
        control=control.name,
        arm=look.arm(arms[0]).name if len(arms) == 1 else "",
        several=arms_said,
        controlled=look.control is not None,
        token=control.token,
        groups=groups,
        luck=figured,
        sure=sure,
        missed=missed,
        notes=lines[:room],
        aside=" ".join(said for said in (*lines[room:], strict) if said),
    )
