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

**A long table gathers its quiet rows.** Past :data:`_MANY_ROWS`, the gaps luck gives at least half the time are named in
one line per measure rather than given a row each, so what differs, the entries and the caveats stay near the first
screen; the appendix holds every one.

**Under the table, a small line each**: how to read luck; then how far one version run twice read apart on the first
measure, the scale a reader weighs the gaps above by, with how many trials each pass rate is over and what one has to do
to pass; then what was not read. Each is said only where the input holds it.

Each value is the arm's own figure on the aspect, as every other table of the page states and spells it, so a reader never
meets two. Where those two would mislead beside the verdict (:func:`~threetears.evals.analysis.report.keys.luck.
contrast_levels`), the row states the levels over the cases both arms ran, and says so beside its aspect.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Sequence
from typing import Literal, cast

from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME
from threetears.evals.analysis.report.doc_page.model import DocCompare, DocCompareGroup, DocCompareRow
from threetears.evals.analysis.report.doc_page.words import (
    BEST_OF,
    ENGINE_VERDICTS,
    LUCK_WITHHELD_ON,
    NO_SIGN_ON,
    NOT_COMPARED,
    NOT_READ,
    NOT_READ_ON,
    ONE_VERSION,
    PASS_RATE_NAME,
    PASS_SAID,
    SCALE_ON,
    SCALE_SAID,
    TRIALS_SAID,
)
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.luck import contrast_levels, contrast_luck, read_from
from threetears.evals.analysis.report.keys.resolve import format_figure, held_figure
from threetears.evals.analysis.report.unit_once import interval_beside
from threetears.evals.analysis.report.luck_words import (
    HOW_TO_READ_LUCK,
    LUCK_UNKNOWN,
    luck_band,
    luck_said,
)
from threetears.evals.analysis.report.parts.appendix_words import listed
from threetears.evals.analysis.report.parts.look import PageLook
from threetears.evals.analysis.report.parts.tables import pass_rate_cell
from threetears.evals.analysis.report.parts.words import NOT_RUN, SHARED_CASES
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.report_input import Contrast, ReportInput
from threetears.evals.analysis.report_margins import aspect_board
from threetears.evals.kernel.report_doc import NAME_CHARS, PageCompare

__all__ = ["compare_table", "compared_measures", "compared_with"]

#: The rows past which a table gathers the ones that show no sign of a difference.
_MANY_ROWS = 8

#: From here up luck gives a gap at least as often as not (:func:`~threetears.evals.analysis.report.luck_words.
#: luck_verdict`'s "no sign of a difference").
_NO_SIGN_FROM = 0.5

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
    family = "judged" if measure in report_input.judged else "measure"
    where = f"aspects.{aspect}." if aspect is not None else ""
    figure = held_figure(f"{where}{family}.{measure}.{arm}.mean", report_input)
    if figure is not None and level is not None:
        figure = dataclasses.replace(figure, value=level)
    return format_figure(figure, forms=forms) if figure is not None else None


def _by_the_engine(report_input: ReportInput, contrast: Contrast, arm: str, forms: PageForms) -> str:
    """What the engine's own test came to on a gap no luck figure is held for, with its range: ``1017 worse (-13 to -2
    pts)``, ``undecided (-7 to +3 pts)``."""
    kind = cast(Literal["trial", "measure", "judged"], contrast.kind or "measure")
    words = ENGINE_VERDICTS.get(contrast.verdict, ENGINE_VERDICTS["untested"])
    said = words.format(arm=arm).lstrip()
    if contrast.interval is None:
        return said
    low, high = contrast.interval
    return f"{said} ({forms.interval(contrast.measure, float(low), float(high), kind=kind, change=True).text})"


def _ran(report_input: ReportInput, aspect: str | None, arm: str) -> bool:
    board = aspect_board(report_input, aspect)
    return not board or arm in board


def _shared_said(contrast: Contrast, forms: PageForms) -> str:
    """That a row's two values are over the cases both arms ran, with how many where the input counts them."""
    count = contrast.baseline_n_cases
    return " ".join(SHARED_CASES.format(cases=forms.count(count).text if count is not None else "").split())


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
    strength: Literal["clear", "likely", "chance", "none"] = "none"
    read = None
    if None not in values.values():
        luck = LUCK_UNKNOWN
        read = contrast_luck(report_input, contrast) if contrast is not None else None
        if read is not None and read.multiple is not None and shared is not None and shared[0] > 0:
            read = dataclasses.replace(read, multiple=shared[1] / shared[0])
        if read is not None:
            luck, so, strength = luck_said(read.luck), read.verdict(said_arm), luck_band(read.luck)
        elif contrast is not None:
            so = _by_the_engine(report_input, contrast, said_arm, forms)
    return DocCompareRow(
        aspect=label_case(place_name),
        arm=name,
        over=_shared_said(contrast, forms) if shared is not None and contrast is not None else "",
        control_value=said[control],
        value=said[arm],
        luck=luck,
        so=so,
        strength=strength,
        quiet=read is not None and read.luck >= _NO_SIGN_FROM and not read.too_few,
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
            update={"control_value": row.control_value.removesuffix(unit), "value": row.value.removesuffix(unit)}
        )
        for row in rows
    ], unit.strip()


def _each(places: Sequence[tuple[str | None, str]], arms: Sequence[str]) -> list[str]:
    """The aspect of each row a measure could have, in the order :func:`compare_table` reads them."""
    return [name for _, name in places for _ in arms]


def _reader_name(report_input: ReportInput, measure: str, look: PageLook) -> str:
    if measure == TRIAL_PASS_NAME:
        return PASS_RATE_NAME
    return look.reader("judged" if measure in report_input.judged else "measure", measure)


def _gathered(group: DocCompareGroup, *, several: bool) -> DocCompareGroup:
    """A measure's rows with the ones showing no sign of a difference named in one line."""
    quiet = [row for row in group.rows if row.quiet]
    if len(quiet) < 2:
        return group
    arms: dict[str, list[str]] = {}
    for row in quiet:
        arms.setdefault(row.aspect, []).append(row.arm)
    named = listed([f"{aspect} ({listed(those)})" if several else aspect for aspect, those in arms.items()])
    rows = [row for row in group.rows if not row.quiet]
    return group.model_copy(update={"rows": rows, "quiet": NO_SIGN_ON.format(places=named)})


def _pass_said(report_input: ReportInput, arms: Sequence[str], forms: PageForms) -> str:
    """What a trial has to do to pass, and how many each version ran: the pass rule in a sentence, and the counts the
    rates are over, a range where they differ."""
    rules = [aspect.pass_rule for aspect in report_input.aspects if aspect.pass_rule is not None]
    ruled = bool(rules) and all(rule.checks or rule.dimensions for rule in rules)
    boards = [aspect_board(report_input, aspect.id) for aspect in report_input.aspects] or [report_input.scoreboard]
    counts = [row.usable for board in boards for arm, row in board.items() if arm in arms and row.usable]
    if not counts:
        return PASS_SAID if ruled else ""
    low, high = min(counts), max(counts)
    least, most = forms.count(low).text, forms.count(high).text
    count = least if low == high else interval_beside(least, most)
    return TRIALS_SAID["ruled" if ruled else "counted"].format(count=count)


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


def _scale_said(
    report_input: ReportInput,
    compared: Sequence[Contrast],
    aspects: Sequence[str | None],
    arms: Sequence[str],
    measure: str,
    look: PageLook,
    forms: PageForms,
    *,
    named: bool,
) -> str:
    """How far one version run twice read apart on a measure, as the range over its aspects: sizes alone, since two copies
    have no better side. It names the control where the checks show it was the one run twice (they speak for several candidates'
    contrasts at once, which only the control's copy does); empty where no such check is held."""
    held = []
    for aspect in aspects:
        contrasts = [_contrast(compared, aspect, arm, measure) for arm in arms]
        checks = [
            (one, one.aa) for one in contrasts if one is not None and one.aa is not None and one.aa.delta is not None
        ]
        held += checks[:1]
    if not held:
        return ""
    sizes = []
    for contrast, check in held:
        kind = cast(Literal["trial", "measure", "judged"], contrast.kind or "measure")
        change = forms.change(measure, float(check.delta or 0.0), kind=kind)
        sizes.append(change.text.lstrip("+-\N{MINUS SIGN}"))
    control = look.control
    several = any(len(check.covers_arms) > 1 for _, check in held)
    twice = control.name if control is not None and several else ONE_VERSION
    on = SCALE_ON.format(measure=_reader_name(report_input, measure, look)) if named else ""
    return SCALE_SAID.format(version=twice, amounts=_spread(sizes), on=on)


def compare_table(
    report_input: ReportInput, compare: PageCompare, look: PageLook, *, forms: PageForms
) -> DocCompare | None:
    """Page one's comparison table (this module's account).

    :param report_input: The report input the document was written from.
    :param compare: What the document compares; an arm or a measure the input does not hold draws no row.
    :param look: The page's look.
    :param forms: The page's forms, which spell each value.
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
    groups: list[DocCompareGroup] = []
    unread: list[str] = []
    for measure in compare.measures:
        read = [
            _row(report_input, compared, place, arm, measure, look, control.id, forms, several=len(arms) > 1)
            for place in places
            for arm in arms
        ]
        rows, unit = _unit_once([row for row in read if row is not None])
        name = label_case(_reader_name(report_input, measure, look))
        if rows:
            groups.append(DocCompareGroup(measure=f"{name}, {unit}" if unit else name, rows=rows))
            absent = [place for place, row in zip(_each(places, arms), read, strict=True) if row is None]
            if missing := list(dict.fromkeys(absent)):
                unread.append(NOT_READ_ON.format(measure=name, places=listed([label_case(place) for place in missing])))
    if not groups:
        return None
    withheld = [
        label_case(name)
        for (place, name), arm in ((place, arm) for place in places for arm in arms)
        if any(
            contrast is not None and contrast.luck_withheld is not None
            for contrast in (_contrast(compared, place, arm, measure) for measure in compare.measures)
        )
    ]
    if withheld:
        unread.append(LUCK_WITHHELD_ON.format(places=listed(list(dict.fromkeys(withheld)))))
    figured = any(row.strength != "none" for group in groups for row in group.rows)
    first, aspects = compare.measures[0], [place for place, _ in places]
    # A reader takes the points of a line that also says what a pass is for the pass rate's; any other measure is named.
    scale = _scale_said(report_input, compared, aspects, arms, first, look, forms, named=first != TRIAL_PASS_NAME)
    passed = _pass_said(report_input, [control.id, *arms], forms) if TRIAL_PASS_NAME in compare.measures else ""
    notes = [HOW_TO_READ_LUCK if figured else "", " ".join(said for said in (scale, passed) if said)]
    others = {contrast.arm for contrast in compared}
    if figured and look.control is None and len(others) > 1:
        notes.append(BEST_OF.format(others=forms.count(len(others)).text))
    if sum(len(group.rows) for group in groups) > _MANY_ROWS:
        groups = [_gathered(group, several=len(arms) > 1) for group in groups]
    return DocCompare(
        control=control.name,
        arm=look.arm(arms[0]).name if len(arms) == 1 else "",
        several=len(arms) > 1,
        groups=groups,
        luck=figured,
        notes=[note for note in (*notes, *unread) if note],
    )
