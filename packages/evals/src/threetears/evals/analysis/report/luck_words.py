"""How a report says how likely luck is: the bands, the short tag, the figure in words, and the one line that explains them.

The figure is :func:`~threetears.evals.analysis.luck.luck_p`: how often two identical arms would differ by at least
what was observed. It is said as that and nothing more: "luck alone would do this 6% of the time", never "a 6% chance
this is a coincidence", which is a different claim the figure does not measure. Every page, table, chart note and
figure-key filter reads its words here, so one luck never reads as two bands.

The owner's three bands (2026-12-22): under 1% is clear, 1% to 10% is likely, over 10% could easily be chance. Past 10%
every gap comes to one phrase, "no clear difference", with its figure beside it and no direction (2026-12-24): "maybe
worse" was said of a gap two identical versions would show 46% of the time. It is never "the same": this run shows no
clear difference, which is not evidence that there is none.
"""

from __future__ import annotations

from typing import Final, Literal

from threetears.evals.analysis.luck import LUCK_EDGE
from threetears.evals.analysis.report.number_forms.fixed import FixedForms

__all__ = [
    "HALF_THE_TIME",
    "HOW_TO_READ_LUCK",
    "LIKELY_RANGE",
    "LUCK_HEADER",
    "LUCK_NOT_READ",
    "LUCK_TAGS",
    "LUCK_UNKNOWN",
    "LUCK_WITHHELD",
    "LUCK_WITHHELD_BY",
    "NO_CLEAR_DIFFERENCE",
    "NO_LUCK",
    "SO_HEADER",
    "CALLED_AND_LUCK",
    "STRICT_AND_LUCK",
    "UNDECIDED",
    "UNDECIDED_NO_LUCK",
    "WITHIN_MARGIN",
    "LuckBand",
    "likely_luck",
    "likely_range_level",
    "luck_band",
    "luck_beside",
    "luck_clause",
    "luck_said",
    "luck_share",
    "luck_spent",
    "luck_verdict",
    "too_few_cases",
]

LuckBand = Literal["clear", "likely", "chance"]

#: Below this a difference is clear; up to and including :data:`_LIKELY`, likely; past it, it could easily be chance.
_CLEAR: Final = 0.01
_LIKELY: Final = LUCK_EDGE

#: What a page calls how big a change could be, by the reading luck takes: it holds zero exactly where luck is past
#: :data:`_LIKELY`, so the picture and the words beside it never disagree. A gate's interval is never called this.
LIKELY_RANGE: Final = "likely range"

#: What a gap comes to past :data:`_LIKELY`, whichever way it runs and whatever it is of: never "the same", which nothing
#: measured, so its figure goes beside it.
NO_CLEAR_DIFFERENCE: Final = "no clear difference"

#: From here up luck alone does as much at least half the time, so the gap leans no way at all. Its words are those of any
#: gap past :data:`_LIKELY`. What turns on it is the room a gap gets (a long table folds its row into one line, a page that
#: opens on no result keeps to one sentence), and whether trials not read took away what lean the others show.
HALF_THE_TIME: Final = 0.50

#: What a gap comes to that so few cases could never have shown to be clear: that nothing was seen says nothing.
TOO_FEW_END: Final = "too few to tell"
TOO_FEW: Final = f"only {{cases}} cases, {TOO_FEW_END}"
TOO_FEW_ONE: Final = f"only 1 case, {TOO_FEW_END}"

#: From here up a cost is said as a multiple of the control's; under it, as a percentage more or less.
_TIMES_FROM: Final = 1.5

#: From here up the figure is said as "almost always".
_ALWAYS: Final = 0.95

#: The short tag a later mention carries in parentheses: ``10 points lower (likely)``.
LUCK_TAGS: Final[dict[LuckBand, str]] = {"clear": "clear", "likely": "likely", "chance": "could be chance"}

#: The bands whose verdict says which way a change runs; past them it is :data:`NO_CLEAR_DIFFERENCE`.
type _Told = Literal["clear", "likely"]

#: How strongly a band says that way: ``clearly worse``.
_STRONGLY: Final[dict[_Told, str]] = {"clear": "clearly", "likely": "likely"}

#: The head of the column that prints the figure.
LUCK_HEADER: Final = "Luck alone would do this"

#: What a cell prints where the arms were not paired case by case, so there is no figure.
LUCK_UNKNOWN: Final = "not measured"

#: The same where they were paired and the figure is withheld, since identical arms run unequal numbers of times look
#: different too often: said in full, because it is the run's design and the reader can mend it.
LUCK_WITHHELD: Final = "not measured: the two ran different numbers of repeats"

#: The same by why it is withheld (``Contrast.luck_withheld``): a comparison with a run still to finish, and one that came
#: too late to be read, are called nothing, so no word is chosen by their luck.
LUCK_WITHHELD_BY: Final[dict[str, str]] = {
    "repeats": LUCK_WITHHELD,
    "unfinished": "not given: a run has not finished",
    "late": "not given: named after the first result",
}

#: The same where the trials nothing read on the measure could turn the change round: with no way shown, how often luck
#: alone would give it is no question to answer.
LUCK_NOT_READ: Final = "— (not read)"

#: The head of the column that says what the change comes to, by its luck.
SO_HEADER: Final = "So"

#: What a change called neither better nor worse comes to where no luck figure is held: never "the same", and never
#: that nothing was found. The longer form stands where no luck column or caption says the figure is missing.
UNDECIDED: Final = "undecided"
NO_LUCK: Final = "no luck figure"
UNDECIDED_NO_LUCK: Final = f"{UNDECIDED}, {NO_LUCK}"

#: What a change shown to lie within its measure's declared margin adds to its verdict, whatever its luck.
WITHIN_MARGIN: Final = "within the margin"

#: What a change shown to lie within its margin says of that and of its luck, where a sentence states both.
STRICT_AND_LUCK: Final = "The stricter test calls it; luck alone would do this {luck}."

#: The same of a change called better or worse, whose luck here is its own, before the comparisons and looks it is
#: called over are allowed for.
CALLED_AND_LUCK: Final = (
    "It is called over every comparison the campaign is decided on; read alone, luck would do this {luck}."
)

#: The one line that explains the figure and its bands, near the top of a page, once, off the edges :func:`luck_band`
#: reads and the words every verdict carries, so a band moved or renamed is moved here too. It opens on the fact, with no
#: lead-in saying that it explains something (owner, 2026-12-24).
HOW_TO_READ_LUCK: Final = (
    "“Luck” is how often two identical versions would differ at least this much: "
    f"under {FixedForms().share(_CLEAR).text} is {LUCK_TAGS['clear']}, "
    f"{FixedForms().share(_CLEAR).digits}–{FixedForms().share(_LIKELY).text} is {LUCK_TAGS['likely']}, "
    f"and over {FixedForms().share(_LIKELY).text} {LUCK_TAGS['chance']}."
)


def too_few_cases(cases: int) -> bool:
    """Whether a comparison over so few paired cases could not have come out clear, however its cases fell: luck is never
    under ``2 ** (1 - cases)``, which is past the "clear" edge under eight.

    :param cases: The paired cases.
    :return: Whether to say so in place of "no clear difference", which would read as evidence.
    """
    return 2.0 ** (1 - cases) >= _CLEAR


def likely_range_level() -> str:
    """The share of likely ranges (:data:`LIKELY_RANGE`) that hold the true change, where the change is one shift: said
    once beside the name.

    :return: ``90%``.
    """
    return FixedForms().confidence_share(1 - LUCK_EDGE).text


def likely_luck() -> str:
    """The most luck a change called likely or clear carries, as a sentence that sizes one names its test.

    :return: ``luck of 10% or less``.
    """
    return f"luck of {FixedForms().share(_LIKELY).text} or less"


def luck_band(luck: float) -> LuckBand:
    """The band a luck figure falls in.

    :param luck: The share, 0 to 1.
    :return: ``clear`` under 1%, ``likely`` from 1% to 10%, ``chance`` past it.
    """
    if luck < _CLEAR:
        return "clear"
    return "likely" if luck <= _LIKELY else "chance"


def luck_share(luck: float) -> str:
    """The figure as a percentage that never reads as another side of an edge than its own: rounded, then held under the
    edge its luck is under (``0.996%`` is ``0.9%``, clear; ``49.6%`` is ``49%``, beside a line on the rows luck gives at
    least half the time), since a reader sees the rounded figure beside the words the unrounded one chose.

    :param luck: The share, 0 to 1.
    :return: ``under 0.1%``, ``0.4%``, ``6%``, ``17%``.
    """
    return FixedForms().banded_share(luck, under=(_CLEAR, HALF_THE_TIME, _ALWAYS), over=(_LIKELY,)).text


def luck_said(luck: float) -> str:
    """The figure as the phrase that completes "luck alone would do this".

    :param luck: The share, 0 to 1.
    :return: ``6% of the time``, ``under 0.1% of the time``, or ``almost always``.
    """
    return "almost always" if luck >= _ALWAYS else f"{luck_share(luck)} of the time"


def luck_verdict(
    luck: float,
    arm: str,
    *,
    better: bool | None,
    up: bool,
    spend: bool = False,
    multiple: float | None = None,
    cases: int | None = None,
) -> str:
    """What a gap comes to for one arm, in a cell: its direction, as strongly as its luck supports, or that there is no
    clear difference.

    :param luck: The share, 0 to 1.
    :param arm: The arm compared, as the reader knows it; empty where the row or the sentence names it already.
    :param better: Whether the gap is in the arm's favour; None where the measure has no better direction.
    :param up: Whether the arm reads higher than the control, which says the direction where ``better`` is None.
    :param spend: Whether the measure is money spent, whose direction is said as what it is, ``costs more``: "worse" on
        a row of dollars reads as a judgment of the arm.
    :param multiple: For money spent, the arm's cost over the control's, where both are held: a cost's verdict is how
        much more it is, which every row of one arm would otherwise say alike.
    :param cases: The paired cases the luck was read over, where held: past the "likely" band, too few of them
        (:func:`too_few_cases`) come to nothing said either way.
    :return: ``1214 clearly worse``, ``1214 likely better``, or ``no clear difference``; ``likely worse`` with no arm.
        For money spent, ``costs 2.6× as much (clear)``, ``costs 27% more (likely)``, or, with no multiple held, ``1214
        clearly costs more``. ``only 5 cases, too few to tell`` where they are.
    """
    band = luck_band(luck)
    if band == "chance":
        if cases is not None and too_few_cases(cases):
            return TOO_FEW_ONE if cases == 1 else TOO_FEW.format(cases=cases)
        return NO_CLEAR_DIFFERENCE
    if spend and multiple is not None:
        return _spend_verdict(band, multiple)
    if spend:
        way = "costs more" if up else "costs less"
    else:
        way = ("higher" if up else "lower") if better is None else ("better" if better else "worse")
    return f"{arm} {_STRONGLY[band]} {way}".lstrip()


def luck_spent(band: _Told, way: str) -> str:
    """What a cost's gap comes to with no size said, where a count of rows each says its own: the bands' words.

    :param band: The gap's band (:func:`luck_band`), clear or likely: past those no way is said.
    :param way: The way it runs: ``worse`` or ``higher`` where the arm costs more.
    :return: ``clearly costs more``, ``likely costs less``.
    """
    return f"{_STRONGLY[band]} costs {'more' if way in ('worse', 'higher') else 'less'}"


def luck_clause(
    luck: float,
    arm: str,
    control: str,
    *,
    better: bool | None,
    up: bool,
    spend: bool = False,
    multiple: float | None = None,
    cases: int | None = None,
    figure: bool = True,
) -> str:
    """What a gap comes to where a sentence says it of its two arms, with the figure it is read from: a line that opens a
    page, a listing's or an exit line, where no column holds either.

    :param luck: The share, 0 to 1.
    :param arm: The arm compared, as the reader knows it.
    :param control: The arm it is compared with.
    :param better: As :func:`luck_verdict` reads it.
    :param up: As :func:`luck_verdict` reads it.
    :param spend: As :func:`luck_verdict` reads it.
    :param multiple: As :func:`luck_verdict` reads it.
    :param cases: As :func:`luck_verdict` reads it.
    :param figure: Whether the figure is said after it; False where there is none to say (:data:`LUCK_NOT_READ`).
    :return: ``v2 likely worse than v1 (luck alone would do this 6% of the time)``, ``no clear difference between v2
        and v1 (luck alone would do this 46% of the time)``, ``v2 costs 2.6× as much as v1 (luck alone would do this
        under 0.1% of the time)``, ``only 5 cases, too few to tell v2 from v1 (…)``; with no closing stop.
    """
    said = luck_verdict(luck, "", better=better, up=up, spend=spend, multiple=multiple, cases=cases)
    said = said.removesuffix(f" ({LUCK_TAGS[luck_band(luck)]})")
    if said == NO_CLEAR_DIFFERENCE:
        said = f"{said} between {arm} and {control}"
    elif said.endswith(TOO_FEW_END):
        said = f"{said} {arm} from {control}"
    else:
        said = f"{arm} {said} {'as' if said.endswith(' as much') else 'than'} {control}"
    return f"{said} (luck alone would do this {luck_said(luck)})" if figure else said


def _spend_verdict(band: _Told, multiple: float) -> str:
    """A cost's verdict by how many times the control's it is."""
    if multiple >= _TIMES_FROM:
        said = f"costs {FixedForms().multiple(multiple).text}× as much"
    else:
        # A gap that rounds to nothing is still the gap its luck was read for.
        size = FixedForms().share(max(0.01, abs(multiple - 1.0))).text
        said = f"costs {size} {'more' if multiple > 1.0 else 'less'}"
    return f"{said} ({LUCK_TAGS[band]})"


def luck_beside(said: str, luck: float) -> str:
    """A verdict with its figure after it, where there is no column for the figure: a chart's row, a line of reasons. The
    figure takes the place of a band's tag the verdict ends on, so one bracket says how sure it is.

    :param said: The verdict (:func:`luck_verdict`).
    :param luck: The share, 0 to 1.
    :return: ``likely worse (luck 6%)``; ``costs 27% more (luck 6%)`` for ``costs 27% more (likely)``.
    """
    tag, figure = f" ({LUCK_TAGS[luck_band(luck)]})", f" (luck {luck_share(luck)})"
    return said.replace(tag, figure) if tag in said else said + figure
