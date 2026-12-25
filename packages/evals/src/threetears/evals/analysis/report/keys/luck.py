"""How likely luck is for one change: the one place a key, a chart and a table find the luck figure of the gap they
print, and what the gap comes to by it.

The figure sits on a contrast of an arm against the control (:attr:`~threetears.evals.analysis.report_input.Contrast.luck`):
the one the campaign calls it by where it is decided on it, and its own where it is a lead. A surface that draws the same two arms on the same measure and aspect some other way (a
reading's change, each arm less the control, two arms compared, one setting's effect) reads the figure of that contrast,
so one gap never carries a luck in one block and none in the next.

What a gap comes to is its direction, as strongly as its luck supports (:func:`~threetears.evals.analysis.report.
luck_words.luck_verdict`). The figure is the one the campaign's call is made by, so the two agree; a lead has a number and no
word (:func:`~threetears.evals.analysis.report.luck_words.lead_verdict`). Two facts are taken from the comparison itself:
that an arm is within its margin, and, where no luck figure is held, which way it was called.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME, AnalysisContextBundle, FamilyComparison
from threetears.evals.analysis.comparison_luck import comparison_luck, decided_family, luck_read
from threetears.evals.analysis.costs import cost_source
from threetears.evals.analysis.luck import LUCK_EDGE
from threetears.evals.analysis.report.keys.vocabulary import _control, on_lead_aspect
from threetears.evals.analysis.report.luck_words import (
    HALF_THE_TIME,
    LUCK_NOT_READ,
    LUCK_UNBOUNDED,
    MARGIN_AND_LUCK,
    UNDECIDED,
    UNDECIDED_NO_LUCK,
    WITHIN_MARGIN,
    LuckBand,
    inside_clause,
    inside_verdict,
    lead_clause,
    lead_verdict,
    luck_aside,
    luck_band,
    luck_beside,
    luck_clause,
    luck_said,
    luck_verdict,
    rules_nothing_out,
    too_few_cases,
)
from threetears.evals.analysis.report_input import Contrast, Reading, ReportInput, UnknownTrials
from threetears.evals.analysis.report_margins import aspect_board, higher_is_better, lead_aspect, on_aspect
from threetears.evals.analysis.separation import level_share
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from threetears.evals.analysis.style import unknown_passes_said

__all__ = [
    "ChangeLuck",
    "arms_contrast",
    "change_luck",
    "comparison_change",
    "luck_withheld",
    "contrast_levels",
    "contrast_luck",
    "contrast_said",
    "cost_contrast",
    "cost_multiple",
    "gap_contrast",
    "pass_rate_change",
    "printed_change",
    "read_against",
    "read_from",
    "reading_luck",
    "reading_said",
    "small_aspects",
]


@dataclass(frozen=True)
class ChangeLuck:
    """One change's luck, and which way the change runs.

    :ivar luck: How often two identical arms would differ by at least the change, 0 to 1, on at least one of ``over``
        comparisons where that is held.
    :ivar better: Whether the change is in the first arm's favour; None where the measure has no better direction.
    :ivar up: Whether the first arm reads higher.
    :ivar within: Whether the change was shown within the measure's margin, by the margin's own test.
    :ivar spend: Whether the measure is money spent, whose change is said as costing more or less.
    :ivar multiple: For money spent, the first arm's cost over the second's, where both are held.
    :ivar range: How big the change could be by the same reading, low then high, from the first arm's side, in the
        contrast's units (a reading's in points); None where the contrast holds none.
    :ivar cases: The paired cases it was read over, where the contrast counts them.
    :ivar unknown: The trials that were not read on it, counted from the first arm's side: the luck and the
        range hold with every one of them at either end of the scale. Where they could turn the change round
        (:attr:`opposed`), ``luck`` is 1 and is said as no figure.
    :ivar whole_pass: Whether the change is the pass rate's, whose trials are read on some checks and not on others.
    :ivar over: How many comparisons its luck is read among, where the campaign is decided on it; None where the luck is its
        own.
    :ivar lead: Whether the campaign is not decided on it, or a quick comparison's question is not asked of it, so it is
        called neither better nor worse.
    :ivar needs: The fewest cases that must come out differently on the two before any change can be shown among so many.
    :ivar apart: How many did.
    :ivar level: Whether the two read the same.
    :ivar range_level: The level ``range`` is read at, as a share.
    :ivar at_most: Whether its luck is a ceiling over every read it may have, and its range the interval it is called on: a
        quick comparison's, read by a bet.
    """

    luck: float
    better: bool | None
    up: bool
    within: bool = False
    spend: bool = False
    range: tuple[float, float] | None = None
    multiple: float | None = None
    cases: int | None = None
    unknown: UnknownTrials | None = None
    whole_pass: bool = False
    over: int | None = None
    lead: bool = False
    needs: int | None = None
    apart: int | None = None
    level: bool = False
    range_level: float = 1.0 - LUCK_EDGE
    at_most: bool = False

    @property
    def opposed(self) -> bool:
        """Whether the trials not read on it could turn the change round, so there is no luck to say."""
        return self.unknown is not None and self.unknown.opposed

    @property
    def silent(self) -> bool:
        """Whether there is no figure to print beside its words: none (:attr:`opposed`), or a ceiling so high that it rules
        nothing out (:func:`~threetears.evals.analysis.report.luck_words.rules_nothing_out`)."""
        return self.opposed or (self.at_most and rules_nothing_out(self.luck))

    @property
    def figure(self) -> str:
        """How often luck alone would do this, as a cell prints it (:func:`~threetears.evals.analysis.report.luck_words.
        luck_said`); a dash where there is no figure to print, saying so where it was not read."""
        if self.silent:
            return LUCK_NOT_READ if self.opposed else LUCK_UNBOUNDED
        return luck_said(self.luck, over=self.over)

    def beside(self, said: str) -> str:
        """A verdict with its figure after it (:func:`~threetears.evals.analysis.report.luck_words.luck_beside`); alone
        where there is none."""
        return said if self.silent else luck_beside(said, self.luck, over=self.over)

    @property
    def inside_margin(self) -> str:
        """What a sentence says of its luck where its margin's test shows it inside the margin, after that."""
        return MARGIN_AND_LUCK.format(aside="" if self.silent else f" ({luck_aside(self.luck, over=self.over)})")

    @property
    def band(self) -> LuckBand | Literal["lead"]:
        """How strongly a page sets its words: its luck's band, or that it is a lead."""
        return "lead" if self.lead and not self.too_few else luck_band(self.luck)

    @property
    def told(self) -> bool:
        """Whether a page says a direction of it: clear or likely, on what the campaign is decided on."""
        return self.band in ("clear", "likely")

    @property
    def coloured(self) -> bool:
        """Whether a page may colour its words: never a lead, a gap not shown, or one the campaign accepts."""
        return not self.lead and (self.over is None or (self.shown and not self.within))

    @property
    def shown(self) -> bool:
        """Whether the campaign is decided on it and it is more than luck: called better or worse."""
        return self.over is not None and not self.opposed and self.luck <= SIGNIFICANCE_ALPHA

    @property
    def too_few(self) -> bool:
        """Whether its cases are too few for a gap luck could easily give to say anything, one way or the other."""
        if self.cases is None or luck_band(self.luck) != "chance":
            return False
        return self.cases < self.needs if self.needs is not None else too_few_cases(self.cases)

    @property
    def undecided(self) -> bool:
        """Whether the trials not read on it keep it open: they could turn it round (:attr:`opposed`), or they take away
        what the others lean toward, luck doing as much at least half the time with them counted. Never said as no clear
        difference, which would put it down to the cases: they are the reason given. Short of that the change reads by
        its figure, with them beside it (:meth:`unknown_said`). Nor is one the campaign's margin decides undecided: its
        test holds with every one of them at either end."""
        return self.unknown is not None and self.luck >= HALF_THE_TIME and self._changed and not self._inside

    @property
    def _inside(self) -> bool:
        """Whether the campaign is decided on it and its margin's own test shows it inside, which is then what it comes to."""
        return self.within and self.over is not None

    @property
    def _worse_inside(self) -> bool:
        """Whether one its margin accepts is shown worse all the same."""
        return self._inside and self.shown and self.better is False

    @property
    def _changed(self) -> bool:
        """Whether the trials not read on it change what the change comes to: its band, or whether it leans either way.
        Where they could turn it round they do, however level the others read."""
        if self.opposed:
            return True
        if self.unknown is None or self.unknown.luck_without is None:
            return False
        without = float(self.unknown.luck_without)
        leaned, leans = without < HALF_THE_TIME, self.luck < HALF_THE_TIME
        return luck_band(without) != luck_band(self.luck) or leaned != leans

    def unknown_said(self, arm: str, control: str) -> str | None:
        """Why the change is said no more strongly, where trials not read on it are the reason
        (:func:`~threetears.evals.analysis.style.unknown_passes_said`).

        :param arm: The first arm, as the reader knows it.
        :param control: The second.
        :return: The sentence, with no closing stop; None where they change no word.
        """
        if self.unknown is None or not self._changed:
            return None
        held = self.unknown
        return unknown_passes_said(
            control,
            arm,
            unknown=(held.control, held.arm),
            ran=(held.control_ran, held.arm_ran),
            whole_pass=self.whole_pass,
        )

    @property
    def said(self) -> str:
        """What the change comes to, the arm left to the row or the sentence: ``likely worse``."""
        return self.verdict()

    def verdict(self, arm: str = "") -> str:
        """What the change comes to, naming the arm where one is given: ``1214 clearly worse``. Where the margin's own test
        shows it inside the margin that is what it comes to on a change the campaign is decided on, with whether it is shown
        worse all the same; on any other it is said beside its luck. Every cell and sentence that says a change by its luck reads it here, so one gap has one wording.

        :param arm: The arm, as the reader knows it; empty where the row or the sentence names it.
        :return: The words.
        """
        if self.undecided:
            return UNDECIDED
        if self.lead and not self.too_few:
            return lead_verdict(arm, level=self.level, multiple=self.multiple if self.spend else None)
        if self._inside:
            return inside_verdict(arm, worse=self._worse_inside, multiple=self.multiple if self.spend else None)
        words = luck_verdict(
            self.luck,
            arm,
            better=self.better,
            up=self.up,
            spend=self.spend,
            multiple=self.multiple,
            cases=None if self.within else self.cases,
            needs=None if self.within else self.needs,
            apart=self.apart,
            over=self.over,
        )
        return f"{words}, {WITHIN_MARGIN}" if self.within else words

    def clause(self, arm: str, control: str, *, why: bool = True) -> str:
        """What the change comes to, said of its two arms with the figure after it
        (:func:`~threetears.evals.analysis.report.luck_words.luck_clause`).

        :param arm: The first arm, as the reader knows it.
        :param control: The second.
        :param why: Whether to say which trials keep an undecided change open; False where the sentence does so itself.
        :return: The clause, with no closing stop.
        """
        if self.undecided:
            said = f"{UNDECIDED} between {arm} and {control}"
            return f"{said} ({self.unknown_said(arm, control)})" if why else said
        if self.lead and not self.too_few:
            return lead_clause(
                self.luck,
                arm,
                control,
                up=None if self.level else self.up,
                multiple=self.multiple if self.spend else None,
                figure=not self.silent,
            )
        if self._inside:
            said = inside_clause(arm, control, worse=self._worse_inside, multiple=self.multiple if self.spend else None)
            return said if self.opposed else f"{said} (luck alone would do this {self.figure})"
        return luck_clause(
            self.luck,
            arm,
            control,
            better=self.better,
            up=self.up,
            spend=self.spend,
            multiple=self.multiple,
            cases=None if self.within else self.cases,
            needs=None if self.within else self.needs,
            apart=self.apart,
            over=self.over,
            figure=not self.silent,
        )


#: The units a measure of money states its figures in.
_DOLLARS = frozenset({"usd", "usd_per_1k", "usd_per_1m", "dollars"})


def _is_spend(report_input: ReportInput, key: str, higher: bool | None) -> bool:
    """Whether a measure is money spent: its unit is dollars, and nothing says more of it is better (a saving)."""
    measure = report_input.measures.get(key)
    return measure is not None and measure.unit in _DOLLARS and higher is not True


def contrast_luck(report_input: ReportInput, contrast: Contrast) -> ChangeLuck | None:
    """A contrast's own luck, read for its delta.

    :param report_input: The report input.
    :param contrast: One of its contrasts, corrected or exploratory.
    :return: The luck; None where the contrast holds none, or states no delta.
    """
    return _read(report_input, contrast, float(contrast.delta)) if contrast.delta is not None else None


def _read(report_input: ReportInput, contrast: Contrast, change: float) -> ChangeLuck | None:
    """A change's luck off the contrast that holds it; None where the contrast holds none."""
    unknown = contrast.unknown_passes
    if (luck := _luck_held(contrast.luck, unknown)) is None:
        return None
    higher = higher_is_better(report_input, contrast.measure, kind=contrast.kind)
    ends = contrast.luck_range
    # The change is the contrast's read from the control's side.
    turned = change * float(contrast.delta or 0.0) < 0
    if ends is not None and turned:
        ends = (-float(ends[1]), -float(ends[0]))
    multiple = cost_multiple(report_input, contrast)
    if multiple is not None and turned:
        multiple = 1.0 / multiple
    return ChangeLuck(
        luck=luck,
        better=None if higher is None else (change > 0) == higher,
        up=change > 0,
        within=contrast.verdict == "equivalent" or contrast.within_margin,
        spend=_is_spend(report_input, contrast.measure, higher),
        multiple=multiple,
        range=None if ends is None else (float(ends[0]), float(ends[1])),
        cases=contrast.baseline_n_cases if contrast.baseline_n_cases is not None else contrast.n_cases,
        unknown=unknown.turned() if turned and unknown is not None else unknown,
        whole_pass=contrast.kind == "trial",
        over=contrast.luck_over,
        lead=contrast.lead,
        needs=contrast.needs_cases,
        apart=contrast.apart_on,
        level=change == 0,
        range_level=_range_level(
            contrast.luck_over is not None or contrast.luck_at_most,
            contrast.lead,
            level_share(contrast.own_level) or level_share(contrast.level),
        ),
        at_most=contrast.luck_at_most,
    )


def _range_level(called: bool, lead: bool, own: float | None) -> float:
    """The level a change's range is read at: its interval's where that is its range (one it is ``called`` on, or a quick
    comparison's), 95% on a campaign's lead, and elsewhere the one the words turn at."""
    if called and own is not None:
        return own
    return 1.0 - (SIGNIFICANCE_ALPHA if lead else LUCK_EDGE)


def _family_level(bundle: AnalysisContextBundle, comparison: FamilyComparison) -> float | None:
    return next(
        (one.interval_level for one in bundle.multiple_comparisons.families if comparison in one.comparisons), None
    )


def _luck_held(luck: float | None, unknown: UnknownTrials | None) -> float | None:
    """The luck a change's words are chosen by: its own, and 1 where the trials not read on it could turn it round, so no
    way it runs is said; None where there is none."""
    if unknown is not None and unknown.opposed:
        return 1.0
    return None if luck is None else float(luck)


def luck_withheld(bundle: AnalysisContextBundle, comparison: FamilyComparison) -> str | None:
    """Why a comparison's luck is withheld (``Contrast.luck_withheld``), by the reader :func:`comparison_change`
    reads: a page that prints no figure for it then says why, as it does not for arms never paired.

    :param bundle: The aspect's evidence.
    :param comparison: One of its comparisons against the control.
    :return: Why; None where it is not.
    """
    why: str | None = comparison_luck(bundle, comparison).get("luck_withheld")
    return why


def comparison_change(bundle: AnalysisContextBundle, comparison: FamilyComparison) -> ChangeLuck | None:
    """A comparison's luck read straight off the bundle that holds it, for a page built with no report input: the same
    figure, by the same reader (:func:`~threetears.evals.analysis.comparison_luck.comparison_luck`), that
    :func:`contrast_luck` gives the written page, and so the same words.

    :param bundle: The aspect's evidence.
    :param comparison: One of its comparisons against the control.
    :return: The luck; None where the comparison holds no value case by case, or the figure is withheld.
    """
    held = comparison_luck(bundle, comparison)
    unknown = _unknown(held)
    luck = _luck_held(held.get("luck"), unknown)
    if luck is None or comparison.delta is None:
        return None
    described = bundle.measure_catalog.get(comparison.name) if comparison.reading == "measure" else None
    spend = described is not None and described.unit in _DOLLARS and not comparison.higher_is_better
    base, own = _cost_levels(bundle, comparison) if spend else (None, None)
    return ChangeLuck(
        luck=luck,
        better=(comparison.delta > 0) == comparison.higher_is_better,
        up=comparison.delta > 0,
        within=comparison.verdict == "equivalent" or comparison.within_margin,
        spend=spend,
        multiple=own / base if spend and base is not None and own is not None and base > 0 and own > 0 else None,
        range=held.get("luck_range"),
        cases=held.get("baseline_n_cases"),
        unknown=unknown,
        whole_pass=comparison.reading == "trial",
        over=held.get("luck_over"),
        lead=held.get("lead", False),
        needs=held.get("needs_cases"),
        apart=held.get("apart_on"),
        level=comparison.delta == 0,
        range_level=_range_level(
            held.get("luck_over") is not None or held.get("luck_at_most", False),
            held.get("lead", False),
            comparison.interval_level or _family_level(bundle, comparison),
        ),
        at_most=held.get("luck_at_most", False),
    )


def _unknown(held: Mapping[str, Any]) -> UnknownTrials | None:
    """The unread trials that a luck read off a bundle allows for."""
    found = held.get("unknown_passes")
    return None if found is None else UnknownTrials.model_validate(found)


def _cost_levels(bundle: AnalysisContextBundle, comparison: FamilyComparison) -> tuple[float | None, float | None]:
    """What a cost's multiple is read from: each arm's own figure, as every table of the page states it, where the
    comparison read every case of both; else the two means over the cases both ran (:func:`contrast_levels`)."""
    sides = (comparison.control, comparison.contrast)
    if any(side.n_left_out for side in sides):
        return comparison.control.mean, comparison.contrast.mean
    own = {
        (cell.variant_key, cell.apparatus_class_id): summary.mean
        for cell in bundle.cell_measures
        for summary in cell.measures.measures
        if summary.name == comparison.name
    }
    base, arm = (own.get((side.variant_key, side.apparatus_class_id), side.mean) for side in sides)
    return base, arm


def pass_rate_withheld(bundle: AnalysisContextBundle, control: str, arm: str) -> str | None:
    """Why nothing is said of an arm's change on the aspect's pass rate by its luck (:func:`pass_rate_change`), as a contrast's
    ``luck_withheld`` says it.

    :param bundle: The aspect's evidence.
    :param control: The control's variant key, or with none the first arm's.
    :param arm: The arm's.
    :return: The reason; None where its luck is given, or was never measured.
    """
    versions = bundle.versions_counted
    if versions is not None and {control, arm} & set(versions.late):
        return "late"
    if versions is not None and any(versions.waits_on(control, arm)):
        return "unfinished"
    if decided_family(bundle) is None:
        carried = _carried_rate(bundle, control, arm)
        return luck_withheld(bundle, carried[0]) if carried else None
    called = _called_rate(bundle, control, arm)
    return luck_withheld(bundle, called[0]) if len(called) == 1 else None


def _called_rate(bundle: AnalysisContextBundle, control: str, arm: str) -> list[FamilyComparison]:
    """The comparisons that carry an arm's pass rate where the aspect is decided on it, one per rig."""
    decided = decided_family(bundle)
    return [
        one
        for one in (decided.comparisons if decided is not None else ())
        if (one.reading == "trial" or one.whole_pass)
        and (one.control.variant_key, one.contrast.variant_key) == (control, arm)
    ]


def _carried_rate(bundle: AnalysisContextBundle, control: str, arm: str) -> list[FamilyComparison]:
    """The rows of a quick comparison that carry an arm's pass rate where its bet reads them, or that can claim nothing."""
    return [
        one
        for family in bundle.multiple_comparisons.families
        for one in family.comparisons
        if (one.reading == "trial" or one.whole_pass)
        and (one.control.variant_key, one.contrast.variant_key) == (control, arm)
        and (one.bet_luck is not None or one.held_back is not None)
    ]


def pass_rate_change(bundle: AnalysisContextBundle, control: str, arm: str) -> ChangeLuck | None:
    """The luck of an arm's change on the aspect's pass rate, in points as a campaign's reading states it
    (:func:`reading_luck`'s, for a page with no report input).

    It is the figure the campaign calls the rate by, where the aspect is decided on it, off the comparison that carries it:
    the pass rate's own, or, where an eval is graded on one check, that check's, which is the rate case for case. Where the
    aspect is decided on something else the rate is a lead, and holds its own, read off the values the row's reading is
    computed from (``floor_contrasts``). A quick comparison's is its row's, where a bet reads it.

    :param bundle: The aspect's evidence.
    :param control: The control's variant key.
    :param arm: The arm's.
    :return: The luck; None where the arms were not paired, the figure is withheld, or two rigs each hold their own; and
        where a run of either has trials to come, the arm came late, or a quick comparison's row can claim nothing.
    """
    versions = bundle.versions_counted
    if versions is not None and (any(versions.waits_on(control, arm)) or arm in versions.late):
        return None
    decided = decided_family(bundle)
    called = _called_rate(bundle, control, arm)
    if called:
        found = comparison_change(bundle, called[0]) if len(called) == 1 else None
        return None if found is None else replace(found, range=_in_points(found.range), whole_pass=True)
    if decided is None and (carried := _carried_rate(bundle, control, arm)):
        # A quick comparison's own row, where its bet reads it: its figure, or none where it can claim nothing.
        found = comparison_change(bundle, carried[0])
        return None if found is None else replace(found, range=_in_points(found.range), whole_pass=True)
    held = [
        one
        for one in bundle.floor_contrasts
        if one.reading == "trial" and (one.control.variant_key, one.contrast.variant_key) == (control, arm)
    ]
    if len(held) != 1 or held[0].test != "paired":
        return None
    values = held[0].case_values
    edge = LUCK_EDGE if decided is None else SIGNIFICANCE_ALPHA
    read = luck_read(values, held[0].case_observations or held[0].case_trials, held[0].unknown_passes, edge=edge)
    unknown = _unknown(read)
    if (luck := _luck_held(read.get("luck"), unknown)) is None:
        return None
    before, after = (math.fsum(side) for side in values)
    return ChangeLuck(
        luck=luck,
        better=after > before,
        up=after > before,
        range=_in_points(read["luck_range"]),
        cases=read["baseline_n_cases"],
        unknown=unknown,
        whole_pass=True,
        lead=decided is not None,
        level=after == before,
        range_level=1.0 - edge,
    )


def _in_points(ends: tuple[float, float] | None) -> tuple[float, float] | None:
    return None if ends is None else (ends[0] * 100.0, ends[1] * 100.0)


def _own_figure(report_input: ReportInput, contrast: Contrast, arm: str) -> tuple[float, int | None] | None:
    """An arm's own figure on a contrast's measure and aspect, as every table of the page states it, and the cases it
    covers; None where the input holds none."""
    if contrast.kind == "trial":
        row = aspect_board(report_input, contrast.aspect).get(arm)
        return (
            (row.passed / row.usable, row.cases) if row is not None and row.usable and row.passed is not None else None
        )
    judged = contrast.kind == "judged" or contrast.measure not in report_input.measures
    table = (report_input.judged if judged else report_input.measures).get(contrast.measure)
    stat = on_aspect(report_input, table, contrast.aspect).get(arm) if table is not None else None
    return (float(stat.mean), stat.n_cases) if stat is not None and stat.mean is not None else None


def read_against(report_input: ReportInput, contrast: Contrast) -> str | None:
    """The arm a contrast's change is from, by id: the one it names, else the one every arm is read against."""
    if contrast.control is not None:
        return contrast.control
    base = report_input.base_arm
    return base.id if base is not None else None


def read_from(report_input: ReportInput, held: Iterable[Contrast], base: str) -> list[Contrast]:
    """The contrasts with one arm, each read as the other arm's change from it.

    :param report_input: The report input.
    :param held: Its contrasts to read.
    :param base: The arm the changes are from, by id.
    :return: Them, in the order given; one the input holds the other way round is turned (:meth:`Contrast.turned`).
    """
    return [
        contrast if read_against(report_input, contrast) == base else contrast.turned()
        for contrast in held
        if base in (read_against(report_input, contrast), contrast.arm if contrast.control is not None else None)
    ]


def small_aspects(report_input: ReportInput, base: str) -> set[str]:
    """The aspects read over too few cases to say anything against one arm
    (:func:`~threetears.evals.analysis.report.luck_words.too_few_cases`, on every comparison of theirs that holds a luck
    figure). A clear gap on one of them does not lift its aspect: among many measures of a few cases one always looks it.
    None where every aspect compared is that small, since the evidence is then all of one size.

    :param report_input: The report input.
    :param base: The arm the others are read against, by id.
    :return: The aspects, by id.
    """
    few: dict[str, bool] = {}
    for contrast in read_from(report_input, [*report_input.contrasts, *report_input.exploratory], base):
        read = contrast_luck(report_input, contrast) if contrast.aspect is not None else None
        if read is not None and contrast.aspect is not None:
            small = read.cases is not None and (read.cases < read.needs if read.needs else too_few_cases(read.cases))
            few[contrast.aspect] = few.get(contrast.aspect, True) and small
    return {aspect for aspect, small in few.items() if small} if not all(few.values()) else set()


def contrast_levels(report_input: ReportInput, contrast: Contrast) -> tuple[float, float] | None:
    """The two levels to print beside a contrast in place of the arms' own figures, where those would mislead.

    An arm has one figure on a measure and aspect, and the page states it everywhere. A contrast is read over the cases
    both arms ran, each counted once, so its change can differ from the two figures' difference by a few trials that
    returned nothing, which is no reason to print a second figure. It is one where an arm's figure covers cases the
    other never returned, which compares two sets of cases, and where the two figures differ the other way than the
    change does. There the levels are over the shared cases, and a surface that prints them says so.

    :param report_input: The report input.
    :param contrast: The contrast.
    :return: ``(the control's level, the arm's)`` over the shared cases, in the measure's units; None where the arms'
        own figures stand, or the levels are not held.
    """
    control = read_against(report_input, contrast)
    if control is None or contrast.baseline is None or contrast.delta is None:
        return None
    base, own = (_own_figure(report_input, contrast, arm) for arm in (control, contrast.arm))
    if base is None or own is None:
        return None
    shared = contrast.baseline_n_cases
    unshared = shared is not None and any(cases is not None and cases > shared for _, cases in (base, own))
    if not unshared and (own[0] - base[0]) * float(contrast.delta) >= 0:
        return None
    return float(contrast.baseline), float(contrast.baseline) + float(contrast.delta)


def cost_multiple(report_input: ReportInput, contrast: Contrast) -> float | None:
    """A contrast's arm's cost as a multiple of the control's, on its measure and aspect: the one owner of a cost's
    multiple, so a headline, a chart and a table say one gap in one size.

    It is the ratio of the two levels the page prints beside the contrast: the arms' own means, or, where those cover
    different cases, the two over the cases both ran (:func:`contrast_levels`). Read only for money spent: a ratio of
    two rates or two scores says nothing a reader can use.

    :param report_input: The report input.
    :param contrast: One of its contrasts, corrected or exploratory.
    :return: The multiple; None where the measure is not money spent, or either level is not held or not above zero.
    """
    if not _is_spend(report_input, contrast.measure, higher_is_better(report_input, contrast.measure)):
        return None
    levels = contrast_levels(report_input, contrast)
    if levels is None:
        control = read_against(report_input, contrast)
        own = [_own_figure(report_input, contrast, arm) for arm in (control, contrast.arm) if arm is not None]
        if len(own) != 2 or own[0] is None or own[1] is None:
            return None
        levels = own[0][0], own[1][0]
    base, spent = levels
    return spent / base if base > 0 and spent > 0 else None


def cost_contrast(report_input: ReportInput, first: str, second: str, *, aspect: str | None = None) -> Contrast | None:
    """The contrast of two arms on the measure the page reads its cost from (:func:`arms_contrast`), which says over
    which cases their costs compare.

    :param report_input: The report input.
    :param first: One arm.
    :param second: The other.
    :param aspect: The aspect, by id; None for the lead one.
    :return: The contrast; None where the input holds none, or the page's cost is read off no measure.
    """
    return arms_contrast(report_input, first, second, cost_source(report_input)[0], aspect=aspect)


def printed_change(report_input: ReportInput, contrast: Contrast) -> float | None:
    """The change a surface prints for a contrast: the difference of the two levels the page prints for its arms, so a
    reader who subtracts one from the other gets it. That is the contrast's own delta, over the cases both arms ran,
    wherever those levels are printed (:func:`contrast_levels`), and wherever the input holds no figure of an arm's own;
    else the difference of the arms' own figures, which can part from the delta by a few trials that returned nothing.
    So it is too where the contrast states no level of its own (an input frozen before it held one), whichever way the
    two figures differ: the page prints them alone, so no other gap is one a reader can find. Two equal figures are never
    printed as no change where the contrast's own delta is one: its luck and its verdict are of that delta.

    :param report_input: The report input.
    :param contrast: The contrast.
    :return: The change, in the measure's units; None where the contrast states no delta.
    """
    if contrast.delta is None:
        return None
    delta, control = float(contrast.delta), read_against(report_input, contrast)
    if control is None or contrast_levels(report_input, contrast) is not None:
        return delta
    base, own = (_own_figure(report_input, contrast, arm) for arm in (control, contrast.arm))
    if base is None or own is None:
        return delta
    apart = own[0] - base[0]
    if apart == 0:
        return delta
    return delta if abs(apart - delta) <= 1e-9 * max(abs(own[0]), abs(base[0])) else apart


def arms_contrast(
    report_input: ReportInput,
    first: str,
    second: str,
    measure: str,
    *,
    aspect: str | None = None,
    kind: str | None = None,
) -> Contrast | None:
    """The one contrast the input holds of two arms on a measure and aspect, whatever its standing, whichever of them it
    reads the other from: the control, or in a campaign with none its reference arm, or either of a pair.

    :param report_input: The report input.
    :param first: One arm.
    :param second: The other.
    :param measure: The measure or judged dimension, by key.
    :param aspect: The aspect it is read on; None or empty for the lead one, whose figures an arm's overall ones are.
    :param kind: The contrast's kind (``trial``, ``judged``, ``measure``) where the caller knows it.
    :return: The contrast; None where the input holds none, or several.
    """
    if first == second:
        return None
    # A contrast naming no aspect is read on the lead one, as an arm's overall figures are.
    read_on = aspect or lead_aspect(report_input)
    lead = read_on == lead_aspect(report_input)
    held = [
        contrast
        for contrast in report_input.every_contrast
        if contrast.measure == measure
        and {contrast.arm, read_against(report_input, contrast)} == {first, second}
        and kind in (None, contrast.kind)
        and (contrast.aspect == read_on or (lead and on_lead_aspect(report_input, contrast)))
    ]
    return held[0] if len(held) == 1 else None


def gap_contrast(
    report_input: ReportInput,
    first: str,
    second: str,
    measure: str,
    change: float,
    *,
    aspect: str | None = None,
    kind: str | None = None,
) -> Contrast | None:
    """The contrast of the gap a surface prints as the first arm's change from the second on a measure
    (:func:`arms_contrast`).

    A surface may print the difference of two means where the contrast's delta is a mean over its paired cases, so the
    two can differ in a digit: it is still that gap. It is not where the two run opposite ways, or where one of them is
    no change at all.

    :param report_input: The report input.
    :param first: The arm the change is of.
    :param second: The arm it is a change from.
    :param measure: The measure or judged dimension, by key.
    :param change: The first less the second, as the surface prints it, in any unit.
    :param aspect: The aspect it is read on; None or empty for the lead one, whose figures an arm's overall ones are.
    :param kind: The contrast's kind (``trial``, ``judged``, ``measure``) where the surface knows it.
    :return: The contrast; None where the input holds none of the gap.
    """
    contrast = arms_contrast(report_input, first, second, measure, aspect=aspect, kind=kind)
    if contrast is None or contrast.delta is None:
        return None
    delta = float(contrast.delta) * (1.0 if contrast.arm == first else -1.0)
    return contrast if delta * change > 0 or delta == change == 0 else None


def change_luck(
    report_input: ReportInput,
    first: str,
    second: str,
    measure: str,
    change: float,
    *,
    aspect: str | None = None,
    kind: str | None = None,
) -> ChangeLuck | None:
    """The luck of the first arm's change from the second on a measure, off the contrast of that gap
    (:func:`gap_contrast`, whose parameters these are).

    :return: The luck, read from the first arm's side; None where the input holds none.
    """
    contrast = gap_contrast(report_input, first, second, measure, change, aspect=aspect, kind=kind)
    return _read(report_input, contrast, change) if contrast is not None else None


def contrast_said(report_input: ReportInput, contrast: Contrast) -> str:
    """What a contrast came to, as a sentence or a cell says it of its arm: by its luck where it holds one; else as
    it was called, an undecided one saying that no luck figure is held.

    :param report_input: The report input.
    :param contrast: One of its contrasts, corrected or exploratory.
    :return: ``likely worse``, ``no clear difference``, ``undecided, no luck figure``; ``improved``, ``regressed``,
        ``equivalent`` or ``untested`` where it holds no luck.
    """
    luck = contrast_luck(report_input, contrast)
    if luck is not None:
        return luck.said
    return UNDECIDED_NO_LUCK if contrast.verdict == "not_separated" else contrast.verdict


def reading_luck(report_input: ReportInput, aspect: str, reading: Reading) -> ChangeLuck | None:
    """The luck of a reading's change, which is the pass rate's contrast on its aspect.

    :param report_input: The report input.
    :param aspect: The aspect the reading is on, by id.
    :param reading: One of its readings.
    :return: The luck, saying the arm is within the margin where the reading says so; None where the input holds none.
    """
    control = _control(report_input)
    if control is None:
        return None
    luck = change_luck(
        report_input, reading.arm, control.id, TRIAL_PASS_NAME, float(reading.change), aspect=aspect, kind="trial"
    )
    if luck is None:
        return None
    # A reading is in points, where its contrast is a share.
    return replace(luck, within=reading.within_margin and reading.reading != "better", range=_in_points(luck.range))


def reading_said(report_input: ReportInput, aspect: str, reading: Reading) -> str:
    """What a reading came to, as a sentence or a cell says it: by its luck where the input holds one, else the
    pipeline's reading.

    :param report_input: The report input.
    :param aspect: The aspect the reading is on, by id.
    :param reading: One of its readings.
    :return: ``likely worse``, or ``within_margin``.
    """
    luck = reading_luck(report_input, aspect, reading)
    return luck.said if luck is not None else reading.reading
