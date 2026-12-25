"""How a report says how likely luck is: the bands, the short tag, the figure in words, and the one line that explains them.

The figure is how often two versions that behave alike would differ by at least what was observed: on a comparison the
campaign is decided on, somewhere among all of them (:mod:`~threetears.evals.analysis.shown`), which is what calls it; on
a quick comparison's, at most, over every read it may have (:data:`QUICK_LUCK`), which calls it too; on any other, its own
(:func:`~threetears.evals.analysis.luck.luck_p`). It is said as that and nothing more: "luck alone would
do this 6% of the time", never "a 6% chance this is a coincidence", which is a different claim the figure does not measure.
Every page, table, chart note and figure-key filter reads its words here, so one luck never reads as two bands.

The owner's three bands (2026-12-22): under 1% is clear, 1% to 10% is likely, over 10% could easily be chance. Past 10%
every gap comes to one phrase, "no clear difference", with its figure beside it and no direction (2026-12-24): "maybe
worse" was said of a gap two identical versions would show 46% of the time. It is never "the same": this run shows no
clear difference, which is not evidence that there is none.

**The bands are for the comparisons a campaign is decided on.** One is **shown** at 5% or less, so a likely one past that says
it is not (:data:`NOT_SHOWN`). Any other is a lead (:data:`LEAD`): a number, and no word about it (owner, 2026-12-24).
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Final, Literal, NamedTuple

from threetears.evals.analysis.luck import LUCK_EDGE
from threetears.evals.analysis.report.number_forms.fixed import FixedForms
from threetears.evals.analysis.report.unit_once import interval_beside
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from threetears.evals.analysis.style import ADDED_WITH_NO_PLAN, ADDITIONS_UNTIMED

__all__ = [
    "HALF_THE_TIME",
    "HOW_TO_READ_LUCK",
    "LIKELY_RANGE",
    "LUCK_HEADER",
    "LUCK_NOT_READ",
    "LUCK_UNBOUNDED",
    "LUCK_TAGS",
    "LUCK_UNKNOWN",
    "LUCK_WITHHELD",
    "NO_CLEAR_DIFFERENCE",
    "NO_LUCK",
    "SO_HEADER",
    "HOW_TO_READ_LEADS",
    "LEAD",
    "LUCK_ALONE",
    "LUCK_AMONG",
    "NOT_SHOWN",
    "QUICK_LUCK",
    "NO_WORSE",
    "SHOWN_WORSE_WITHIN",
    "MARGIN_AND_LUCK",
    "UNDECIDED",
    "UNDECIDED_NO_LUCK",
    "WITHIN_MARGIN",
    "LuckBand",
    "how_to_read_luck",
    "quick_luck",
    "inside_clause",
    "inside_verdict",
    "Withheld",
    "not_judged",
    "rules_nothing_out",
    "lead_clause",
    "lead_verdict",
    "likely_luck",
    "likely_range_level",
    "luck_aside",
    "luck_band",
    "luck_beside",
    "luck_clause",
    "luck_said",
    "luck_share",
    "luck_spent",
    "luck_verdict",
    "shown_means",
    "too_few_cases",
]

LuckBand = Literal["clear", "likely", "chance"]

#: Below this a difference is clear; up to and including :data:`_LIKELY`, likely; past it, it could easily be chance.
_CLEAR: Final = 0.01
_LIKELY: Final = LUCK_EDGE

#: What a page calls how big a change could be, by the reading luck takes: it leaves out zero exactly where luck is 5% or
#: less, or on a quick comparison's luck of one read :data:`_LIKELY`, so the picture and the figure beside it never
#: disagree. A gate's interval is never called this.
LIKELY_RANGE: Final = "likely range"

#: What a gap comes to past :data:`_LIKELY`, whichever way it runs and whatever it is of: never "the same", which nothing
#: measured, so its figure goes beside it.
NO_CLEAR_DIFFERENCE: Final = "no clear difference"

#: From here up luck alone does as much at least half the time, so the gap leans no way at all. Its words are those of any
#: gap past :data:`_LIKELY`. What turns on it is the room a gap gets (a long table folds its row into one line, a page that
#: opens on no result keeps to one sentence), and whether trials not read took away what lean the others show.
HALF_THE_TIME: Final = 0.50

#: What a likely gap adds past 5%, where it is one the campaign is decided on: nothing is called there.
NOT_SHOWN: Final = "not shown"

#: What a gap the campaign is not decided on comes to, whatever its luck: a number, and no word for better or worse.
LEAD: Final = "a lead"

#: What such a figure is, once where a page prints one.
HOW_TO_READ_LEADS: Final = "A lead is outside what the campaign decides, so it has its own luck and no verdict."

#: What a gap comes to that so few cases could never have shown to be clear: that nothing was seen says nothing.
TOO_FEW_END: Final = "too few to tell"
TOO_FEW: Final = f"only {{cases}} cases, {TOO_FEW_END}"
TOO_FEW_ONE: Final = f"only 1 case, {TOO_FEW_END}"
#: The same where enough cases ran, and too few of them came out differently on the two for any gap to be shown.
TOO_FEW_APART: Final = f"differed on only {{cases}} cases, {TOO_FEW_END}"
TOO_FEW_APART_ONE: Final = f"differed on only 1 case, {TOO_FEW_END}"

#: From here up a cost is said as a multiple of the control's; under it, as a percentage more or less.
_TIMES_FROM: Final = 1.5

#: From here up the figure is said as "almost always".
_ALWAYS: Final = 0.95

#: What it is said as from half the time up where it is read among several comparisons: it is then the most that luck alone
#: would do, and no estimate of it.
_OFTEN: Final = "often"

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


class Withheld(NamedTuple):
    """Why a comparison whose arms were paired case by case is given no luck figure, in every form a page says it in.

    :ivar head: What the comparison comes to in its place: ``not judged``.
    :ivar why: Why, in a few words.
    :ivar long: The sentence a line under a table or a chart says of the comparisons in ``{which}``.
    """

    head: str
    why: str
    long: str

    @property
    def short(self) -> str:
        """What a cell says: ``not judged: added after the first results``."""
        return f"{self.head}: {self.why}"

    @property
    def aside(self) -> str:
        """What a sentence says after the arm it is of: ``not judged (added after the first results)``."""
        return f"{self.head} ({self.why})"


#: Each reason a luck figure is withheld for, by ``Contrast.luck_withheld``. Uneven repeats make identical arms look
#: different too often, which is the run's design and the reader's to mend. On any other nothing is claimed of the
#: comparison, so it is not judged, and every page says that and why from here.
LUCK_WITHHELD: Final[dict[str, Withheld]] = {
    "repeats": Withheld(
        "not measured",
        "uneven repeats",
        "No luck figure for {which}: the two ran different numbers of repeats.",
    ),
    "unfinished": Withheld(
        "not judged yet",
        "a run has not finished",
        "Nothing is claimed of {which} yet: a run they read has not finished.",
    ),
    "late": Withheld(
        "not judged",
        "added after the first results",
        "Nothing is claimed of {which}, added after the campaign's first results.",
    ),
    "lost": Withheld(
        "not judged",
        "the trials not graded leave it open",
        "Nothing is claimed of {which}: the trials that were not graded leave the gap open.",
    ),
    "disagree": Withheld(
        "not judged",
        "the cases disagree",
        "Nothing is claimed of {which}: the earlier cases and the later ones show different changes.",
    ),
    "spent": Withheld(
        "not judged",
        "read past the last look planned",
        "Nothing is claimed of {which}, read past the last look planned.",
    ),
    "alone": Withheld(
        "not judged",
        "read without the campaign's other aspects",
        "Nothing is claimed of {which}, read without the campaign's other aspects.",
    ),
    "constant": Withheld(
        "not judged",
        "every case changed by the same amount",
        "Nothing is claimed of {which}: every case changed by the same amount, which no test here can set against luck.",
    ),
}


def not_judged(why: str | None) -> Withheld | None:
    """How a page says that nothing is claimed of a comparison.

    :param why: Why it is given no luck figure (``Contrast.luck_withheld``); None where it is given one.
    :return: The words; None where it is judged, or where only its figure is missing (uneven repeats).
    """
    return None if why is None or why == "repeats" else LUCK_WITHHELD[why]


#: The same where the trials nothing read on the measure could turn the change round: with no way shown, how often luck
#: alone would give it is no question to answer.
LUCK_NOT_READ: Final = "— (not read)"

#: The same where the figure is a ceiling that rules nothing out (:func:`rules_nothing_out`).
LUCK_UNBOUNDED: Final = "—"

#: The head of the column that says what the change comes to, by its luck.
SO_HEADER: Final = "So"

#: What a change called neither better nor worse comes to where no luck figure is held: never "the same", and never
#: that nothing was found. The longer form stands where no luck column or caption says the figure is missing.
UNDECIDED: Final = "undecided"
NO_LUCK: Final = "no luck figure"
UNDECIDED_NO_LUCK: Final = f"{UNDECIDED}, {NO_LUCK}"

#: What a change shown to lie within its measure's declared margin adds to its verdict, whatever its luck.
WITHIN_MARGIN: Final = "within the margin"

#: What a change shown worse comes to where the margin's own test shows it inside the drop the campaign accepts: both facts
#: (owner, 2026-12-24).
SHOWN_WORSE_WITHIN: Final = f"shown worse, {WITHIN_MARGIN}"

#: What any other change the campaign is decided on comes to where that test shows it inside. It is the same wherever a page
#: says it, and no luck figure words it: the margin's test is what decided it.
NO_WORSE: Final = "no worse than the margin"

#: What is said of the luck of a change its margin's test shows inside the margin, after that: its gap is no finding.
MARGIN_AND_LUCK: Final = "The gap itself could be luck{aside}."

#: How a sentence says a change's luck beside its call: on its own, and where it is read among several comparisons.
LUCK_ALONE: Final = "Luck alone would do this {luck}."
LUCK_AMONG: Final = "Luck alone would do this {luck}, on at least one of {over} comparisons."

_BANDS: Final = (
    f"under {FixedForms().share(_CLEAR).text} is {LUCK_TAGS['clear']}, "
    f"{FixedForms().share(_CLEAR).digits}–{FixedForms().share(_LIKELY).text} is {LUCK_TAGS['likely']}, "
    f"and over {FixedForms().share(_LIKELY).text} {LUCK_TAGS['chance']}."
)

#: The one line that explains the figure and its bands, near the top of a page, once, off the edges :func:`luck_band`
#: reads and the words every verdict carries, so a band moved or renamed is moved here too. It opens on the fact, with no
#: lead-in saying that it explains something (owner, 2026-12-24). This is a quick comparison's, whose luck is its own;
#: :func:`how_to_read_luck` is a campaign's.
HOW_TO_READ_LUCK: Final = f"“Luck” is how often two identical versions would differ at least this much: {_BANDS}"


#: What a quick comparison's figure is besides, right after that line (:func:`quick_luck`): its bet may be read whenever the
#: reader likes, so it holds over every read together. A reading no bet can take (one that declares no range) keeps a figure
#: of one read.
QUICK_LUCK: Final = (
    "On a pass rate, or a score with a declared range, it is a ceiling, counted over every arm and every read."
)


def quick_luck(once_on: str = "") -> str:
    """The sentence that calls a quick comparison's figures a ceiling (:data:`QUICK_LUCK`), true of every one on the page.

    :param once_on: The aspects whose figures are each one read's, as a sentence lists them: a question about a score, whose
        bet leans toward the side it asks about. Empty where there is none.
    :return: The sentence.
    """
    return f"{QUICK_LUCK.removesuffix('.')}, except on {once_on}, where it counts one read." if once_on else QUICK_LUCK


def how_to_read_luck(over: int | None, *, rereads: bool = False, leads: bool = False) -> str:
    """The line that explains the figure and its bands (:data:`HOW_TO_READ_LUCK`), on a page whose campaign is decided on
    ``over`` comparisons read together.

    :param over: How many; None on a page whose figures are each their own.
    :param rereads: Whether the figure is raised for the other times the campaign may be read, as on any but a plan of one
        look (:func:`~threetears.evals.analysis.significance.read_share`).
    :param leads: Whether the page prints a lead's figure too, which the line then says is none of them.
    :return: The line.
    """
    if over is None:
        return HOW_TO_READ_LUCK
    raised = f" on any of the campaign's {over} deciding comparisons" if over > 1 else ""
    raised += ", counting every time it may be read" if rereads else ""
    # Two sentences where it says more than the gap, so neither runs long.
    bands = f"{raised}. {_BANDS[0].upper()}{_BANDS[1:]}" if raised else f": {_BANDS}"
    said = f"“Luck” is how often two identical versions would differ at least this much{bands}"
    return f"{said} {HOW_TO_READ_LEADS}" if leads else said


#: Why how often a campaign could call anything by luck is not known, in place of what "shown" would promise.
_RATE_UNKNOWN: Final = {
    "uncounted": "the reads before this one are not all recorded",
    "untimed": ADDITIONS_UNTIMED,
    "sized": "its test was never measured over this many reads",
}


def shown_means(at_most: float | None, *, fewest: int, unknown: str | None = None, apart: bool = False) -> str:
    """When a gap is shown and what that promises, once on a page, and what it does not.

    :param at_most: How often the campaign could call anything by luck
        (:func:`~threetears.evals.analysis.promise.promise`); None where that is not known.
    :param fewest: The cases its aspects were read over, the fewest where they differ.
    :param unknown: Why it is not known, as the promise names it.
    :param apart: Whether some version ran at another time than the one it is read against, with no check that the setup
        held still between them.
    :return: The sentences.
    """
    edge = f"A gap is shown when its luck is {FixedForms().share(SIGNIFICANCE_ALPHA).text} or less"
    if at_most is None:
        why = _RATE_UNKNOWN[unknown or "uncounted"]
        said = f"{edge}. How often luck alone would show one here is not known: {why}."
    elif at_most <= SIGNIFICANCE_ALPHA:
        said = f"{edge}: if the versions behaved alike, at most 1 campaign in {FixedForms().one_in(SIGNIFICANCE_ALPHA).text} would show any."
    else:
        rate = FixedForms().confidence_share(at_most).text
        said = (
            f"{edge}: if the versions behaved alike, at most {rate} of campaigns would show any. {ADDED_WITH_NO_PLAN}"
        )
    rarest = FixedForms().one_in(1.0 - SIGNIFICANCE_ALPHA ** (1.0 / fewest)).text
    said += (
        f" With {fewest} case{'' if fewest == 1 else 's'}, a kind of case rarer than about 1 in {rarest} may be missing, and "
        "this cannot speak for it."
    )
    return f"{said} It assumes nothing else changed between the runs." if apart else said


def too_few_cases(cases: int) -> bool:
    """Whether a comparison over so few paired cases could not have come out clear, however its cases fell: luck is never
    under ``2 ** (1 - cases)``, which is past the "clear" edge under eight.

    :param cases: The paired cases.
    :return: Whether to say so in place of "no clear difference", which would read as evidence.
    """
    return 2.0 ** (1 - cases) >= _CLEAR


def likely_range_level(levels: Collection[float] = ()) -> str:
    """The share of likely ranges (:data:`LIKELY_RANGE`) that hold the true change, where the change is one shift: said
    once beside the name.

    :param levels: The levels the ranges drawn were read at (``ChangeLuck.range_level``); none for a quick comparison's.
    :return: ``90%``, or the lowest to the highest where they differ: ``95% to 99.4%``.
    """
    held = levels or (1 - LUCK_EDGE,)
    low, high = (FixedForms().confidence_share(level).text for level in (min(held), max(held)))
    return low if low == high else interval_beside(low, high)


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
    return (
        FixedForms().banded_share(luck, under=(_CLEAR, HALF_THE_TIME, _ALWAYS), over=(SIGNIFICANCE_ALPHA, _LIKELY)).text
    )


def luck_said(luck: float, *, over: int | None = None) -> str:
    """The figure as the phrase that completes "luck alone would do this".

    :param luck: The share, 0 to 1.
    :param over: How many comparisons it is read among; None where it is one's own.
    :return: ``6% of the time``, ``under 0.1% of the time``, or ``almost always``; ``often`` from half the time up among
        several.
    """
    if over is not None and over > 1 and luck >= HALF_THE_TIME:
        return _OFTEN
    return "almost always" if luck >= _ALWAYS else f"{luck_share(luck)} of the time"


def rules_nothing_out(ceiling: float) -> bool:
    """Whether a figure that is the most luck alone would do is so high that it says nothing: up to almost always is up to any
    share at all, and printed it would read as an estimate that luck did it.

    :param ceiling: The figure, 0 to 1.
    :return: True where a page prints the words beside it alone.
    """
    return ceiling >= _ALWAYS


def luck_aside(luck: float, *, over: int | None = None) -> str:
    """The figure as a bracket states it, beside words that say what it is.

    :param luck: The share, 0 to 1.
    :param over: How many comparisons it is read among; None where it is one's own.
    :return: ``6%``; ``50% or more`` from half the time up among a campaign's, where it is the most that luck alone would do.
    """
    if over is not None and luck >= HALF_THE_TIME:
        return f"{FixedForms().share(HALF_THE_TIME).text} or more"
    return luck_share(luck)


def luck_verdict(
    luck: float,
    arm: str,
    *,
    better: bool | None,
    up: bool,
    spend: bool = False,
    multiple: float | None = None,
    cases: int | None = None,
    needs: int | None = None,
    apart: int | None = None,
    over: int | None = None,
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
    :param needs: The fewest cases that must come out differently before any gap can be shown, where the reading is one of
        several and that is known (``Contrast.needs_cases``): under it the cases are too few, or too few of them differed.
    :param apart: How many did.
    :param over: How many comparisons the luck is read among, where the campaign is decided on it: a likely one past 5% is
        not shown, and says so. None where the luck is the gap's own.
    :return: ``1214 clearly worse``, ``1214 likely better``, or ``no clear difference``; ``likely worse`` with no arm.
        For money spent, ``costs 2.6× as much (clear)``, ``costs 27% more (likely)``, or, with no multiple held, ``1214
        clearly costs more``. ``only 5 cases, too few to tell`` where they are.
    """
    band = luck_band(luck)
    if band == "chance":
        if cases is not None and (cases < needs if needs is not None else too_few_cases(cases)):
            return TOO_FEW_ONE if cases == 1 else TOO_FEW.format(cases=cases)
        if needs is not None and apart and apart < needs:
            return TOO_FEW_APART_ONE if apart == 1 else TOO_FEW_APART.format(cases=apart)
        return NO_CLEAR_DIFFERENCE
    unshown = f", {NOT_SHOWN}" if over is not None and luck > SIGNIFICANCE_ALPHA else ""
    if spend and multiple is not None:
        return _spend_verdict(band, multiple) + unshown
    if spend:
        way = "costs more" if up else "costs less"
    else:
        way = ("higher" if up else "lower") if better is None else ("better" if better else "worse")
    return f"{arm} {_STRONGLY[band]} {way}{unshown}".lstrip()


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
    needs: int | None = None,
    apart: int | None = None,
    over: int | None = None,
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
    :param needs: As :func:`luck_verdict` reads it.
    :param apart: As :func:`luck_verdict` reads it.
    :param over: As :func:`luck_verdict` reads it.
    :param figure: Whether the figure is said after it; False where there is none to say (:data:`LUCK_NOT_READ`,
        :data:`LUCK_UNBOUNDED`).
    :return: ``v2 likely worse than v1 (luck alone would do this 6% of the time)``, ``no clear difference between v2
        and v1 (luck alone would do this 46% of the time)``, ``v2 costs 2.6× as much as v1 (luck alone would do this
        under 0.1% of the time)``, ``only 5 cases, too few to tell v2 from v1 (…)``; with no closing stop.
    """
    said = luck_verdict(
        luck,
        "",
        better=better,
        up=up,
        spend=spend,
        multiple=multiple,
        cases=cases,
        needs=needs,
        apart=apart,
        over=over,
    )
    said, comma, unshown = said.partition(f", {NOT_SHOWN}")
    said = said.removesuffix(f" ({LUCK_TAGS[luck_band(luck)]})")
    if said == NO_CLEAR_DIFFERENCE:
        said = f"{said} between {arm} and {control}"
    elif said.endswith(TOO_FEW_END):
        said = f"{said} {arm} from {control}"
    else:
        said = f"{arm} {said} {'as' if said.endswith(' as much') else 'than'} {control}"
    said += comma + unshown
    return f"{said} (luck alone would do this {luck_said(luck, over=over)})" if figure else said


def inside_verdict(arm: str, *, worse: bool, multiple: float | None = None) -> str:
    """What a gap the campaign is decided on comes to in a cell where the margin's own test shows it inside the margin.

    :param arm: As :func:`luck_verdict` reads it.
    :param worse: Whether it is shown worse all the same.
    :param multiple: As :func:`luck_verdict` reads it, whose size is then said in place of "worse".
    :return: ``no worse than the margin``; ``1214 shown worse, within the margin``, ``costs 27% more, within the margin``.
    """
    if not worse:
        return f"{arm} {NO_WORSE}".lstrip()
    said = SHOWN_WORSE_WITHIN if multiple is None else f"{_spend_size(multiple)}, {WITHIN_MARGIN}"
    return f"{arm} {said}".lstrip()


def inside_clause(arm: str, control: str, *, worse: bool, multiple: float | None = None) -> str:
    """The same where a sentence says it of its two arms.

    :param arm: The arm, as the reader knows it.
    :param control: The arm it is compared with.
    :param worse: As :func:`inside_verdict` reads it.
    :param multiple: As :func:`inside_verdict` reads it.
    :return: ``v2 against v1 no worse than the margin``, ``v2 shown worse than v1, within the margin``, ``v2 costs 27% more
        than v1, within the margin``; with no closing stop.
    """
    if not worse:
        return f"{arm} against {control} {NO_WORSE}"
    if multiple is None:
        return f"{arm} shown worse than {control}, {WITHIN_MARGIN}"
    size = _spend_size(multiple)
    return f"{arm} {size} {'as' if size.endswith(' as much') else 'than'} {control}, {WITHIN_MARGIN}"


#: What a lead that reads the same on the two comes to.
_THE_SAME: Final = "reads the same"


def lead_verdict(arm: str, *, level: bool = False, multiple: float | None = None) -> str:
    """What a gap the campaign is not decided on comes to in a cell: that it is a lead, or, for money spent, its size, which
    is a number and no judgment.

    :param arm: As :func:`luck_verdict` reads it.
    :param level: Whether the two read the same, which is no lead to follow.
    :param multiple: As :func:`luck_verdict` reads it.
    :return: ``a lead``, ``1214, a lead``, ``costs 27% more, a lead``; ``reads the same``, ``costs the same``.
    """
    if multiple is None and level:
        return f"{arm} {_THE_SAME}".lstrip()
    said = f"{arm} {_spend_size(multiple)}".lstrip() if multiple is not None else arm
    return f"{said}, {LEAD}" if said and multiple != 1.0 else said or LEAD


def lead_clause(
    luck: float, arm: str, control: str, *, up: bool | None, multiple: float | None = None, figure: bool = True
) -> str:
    """The same where a sentence says it of its two arms, with the figure after it.

    :param luck: The share, 0 to 1.
    :param arm: The arm, as the reader knows it.
    :param control: The arm it is read against.
    :param up: Whether the arm reads higher; None where the two read alike.
    :param multiple: As :func:`luck_verdict` reads it.
    :param figure: As :func:`luck_clause` reads it.
    :return: ``v2 reads higher than v1, a lead (luck alone would do this 3% of the time)``; with no closing stop.
    """
    if multiple is not None:
        size = _spend_size(multiple)
        said = f"{arm} {size} {'as' if size.endswith((' as much', ' the same')) else 'than'} {control}"
    elif up is None:
        return f"{arm} {_THE_SAME} as {control}"
    else:
        said = f"{arm} reads {'higher' if up else 'lower'} than {control}"
    return f"{said}, {LEAD} (luck alone would do this {luck_said(luck)})" if figure else f"{said}, {LEAD}"


def _spend_verdict(band: _Told, multiple: float) -> str:
    """A cost's verdict by how many times the control's it is."""
    return f"{_spend_size(multiple)} ({LUCK_TAGS[band]})"


def _spend_size(multiple: float) -> str:
    if multiple >= _TIMES_FROM:
        return f"costs {FixedForms().multiple(multiple).text}× as much"
    if multiple == 1.0:
        return "costs the same"
    # A gap that rounds to nothing is still the gap its luck was read for.
    size = FixedForms().share(max(0.01, abs(multiple - 1.0))).text
    return f"costs {size} {'more' if multiple > 1.0 else 'less'}"


def luck_beside(said: str, luck: float, *, over: int | None = None) -> str:
    """A verdict with its figure after it, where there is no column for the figure: a chart's row, a line of reasons. The
    figure takes the place of a band's tag the verdict ends on, so one bracket says how sure it is.

    :param said: The verdict (:func:`luck_verdict`).
    :param luck: The share, 0 to 1.
    :param over: As :func:`luck_aside` reads it.
    :return: ``likely worse (luck 6%)``; ``costs 27% more (luck 6%)`` for ``costs 27% more (likely)``.
    """
    tag, figure = f" ({LUCK_TAGS[luck_band(luck)]})", f" (luck {luck_aside(luck, over=over)})"
    return said.replace(tag, figure) if tag in said else said + figure
