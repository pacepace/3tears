"""How likely luck is for one change: the one place a key, a chart and a table find the luck figure of the gap they
print, and what the gap comes to by it.

The figure sits on a contrast of an arm against the control (:attr:`~threetears.evals.analysis.report_input.Contrast.luck`),
corrected or exploratory. A surface that draws the same two arms on the same measure and aspect some other way (a
reading's change, each arm less the control, two arms compared, one setting's effect) reads the figure of that contrast,
so one gap never carries a luck in one block and none in the next.

What a gap comes to is its direction, as strongly as its luck supports (:func:`~threetears.evals.analysis.report.
luck_words.luck_verdict`), never the strict test's verdict: at the case counts an eval runs that test rarely decides, and
its "undecided" beside a luck of 0.1% reads as a contradiction. Two facts the strict test alone can show are kept: that
an arm is within its margin, and, where no luck figure is held, which way it decided.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME
from threetears.evals.analysis.report.keys.vocabulary import _control, on_lead_aspect
from threetears.evals.analysis.report.luck_words import UNDECIDED_NO_LUCK, WITHIN_MARGIN, luck_verdict
from threetears.evals.analysis.report_input import Contrast, Reading, ReportInput
from threetears.evals.analysis.report_margins import lead_aspect

__all__ = [
    "ChangeLuck",
    "change_luck",
    "contrast_luck",
    "contrast_said",
    "gap_contrast",
    "higher_is_better",
    "reading_luck",
    "reading_said",
]


@dataclass(frozen=True)
class ChangeLuck:
    """One change's luck, and which way the change runs.

    :ivar luck: How often two identical arms would differ by at least the change, 0 to 1.
    :ivar better: Whether the change is in the first arm's favour; None where the measure has no better direction.
    :ivar up: Whether the first arm reads higher.
    :ivar within: Whether the strict test showed the change within the measure's margin.
    :ivar spend: Whether the measure is money spent, whose change is said as costing more or less.
    """

    luck: float
    better: bool | None
    up: bool
    within: bool = False
    spend: bool = False

    @property
    def said(self) -> str:
        """What the change comes to, the arm left to the row or the sentence: ``likely worse``."""
        words = self.verdict()
        return f"{words}, {WITHIN_MARGIN}" if self.within else words

    def verdict(self, arm: str = "") -> str:
        """What the change comes to by its luck alone, naming the arm where one is given: ``1214 clearly costs more``.
        Every cell and sentence that says a change by its luck reads it here, so one gap has one wording.

        :param arm: The arm, as the reader knows it; empty where the row or the sentence names it.
        :return: The words.
        """
        return luck_verdict(self.luck, arm, better=self.better, up=self.up, spend=self.spend)


#: The units a measure of money states its figures in.
_DOLLARS = frozenset({"usd", "usd_per_1k", "usd_per_1m", "dollars"})


def _is_spend(report_input: ReportInput, key: str, higher: bool | None) -> bool:
    """Whether a measure is money spent: its unit is dollars, and nothing says more of it is better (a saving)."""
    measure = report_input.measures.get(key)
    return measure is not None and measure.unit in _DOLLARS and higher is not True


def higher_is_better(report_input: ReportInput, key: str, *, kind: str | None = None) -> bool | None:
    """Which way a measure or judged dimension is better: the pass rate (a contrast of kind ``trial``) and a judged
    dimension up, a measure as it declares, else as the one direction its criteria give; None where nothing says.

    :param report_input: The report input.
    :param key: The measure or judged dimension, by key.
    :param kind: A contrast's kind, where the key is a contrast's; None otherwise.
    :return: True where higher is better, False where lower is, None where the input does not say.
    """
    if kind == "trial":
        return True
    measure = report_input.measures.get(key)
    if measure is not None and kind != "judged" and measure.higher_is_better is not None:
        return measure.higher_is_better
    if key in report_input.judged and (measure is None or kind == "judged"):
        return True
    directions = {criterion.direction for criterion in report_input.criteria if criterion.measure == key}
    return directions.pop() == "higher_is_better" if len(directions) == 1 else None


def contrast_luck(report_input: ReportInput, contrast: Contrast) -> ChangeLuck | None:
    """A contrast's own luck, read for its delta.

    :param report_input: The report input.
    :param contrast: One of its contrasts, corrected or exploratory.
    :return: The luck; None where the contrast holds none, or states no delta.
    """
    return _read(report_input, contrast, float(contrast.delta)) if contrast.delta is not None else None


def _read(report_input: ReportInput, contrast: Contrast, change: float) -> ChangeLuck | None:
    """A change's luck off the contrast that holds it; None where the contrast holds none."""
    if contrast.luck is None:
        return None
    higher = higher_is_better(report_input, contrast.measure, kind=contrast.kind)
    return ChangeLuck(
        luck=float(contrast.luck),
        better=None if higher is None else (change > 0) == higher,
        up=change > 0,
        within=contrast.verdict == "equivalent",
        spend=_is_spend(report_input, contrast.measure, higher),
    )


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
    """The contrast of the gap a surface prints as the first arm's change from the second on a measure: one of the two
    is the control and the input holds their contrast there, corrected or exploratory.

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
    control = _control(report_input)
    if control is None or first == second or control.id not in (first, second):
        return None
    candidate, turned = (first, 1.0) if second == control.id else (second, -1.0)
    # A contrast naming no aspect is read on the lead one, as an arm's overall figures are.
    read_on = aspect or lead_aspect(report_input)
    lead = read_on == lead_aspect(report_input)
    held = [
        contrast
        for contrast in (*report_input.contrasts, *report_input.exploratory)
        if (contrast.arm, contrast.measure) == (candidate, measure)
        and kind in (None, contrast.kind)
        and contrast.control in (None, control.id)
        and (contrast.aspect == read_on or (lead and on_lead_aspect(report_input, contrast)))
    ]
    if len(held) != 1 or held[0].delta is None:
        return None
    delta = float(held[0].delta) * turned
    return held[0] if delta * change > 0 or delta == change == 0 else None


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
    """What a contrast came to, as a sentence or a cell says it of its arm: by its luck where it holds one; else as the
    strict test read it, an undecided one saying that no luck figure is held.

    :param report_input: The report input.
    :param contrast: One of its contrasts, corrected or exploratory.
    :return: ``likely worse``, ``no sign of a difference``, ``undecided, no luck figure``; ``improved``, ``regressed``,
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
    return replace(luck, within=reading.reading == "within_margin") if luck is not None else None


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
