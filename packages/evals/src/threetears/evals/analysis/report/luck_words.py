"""How a report says how likely luck is: the word, the short tag, the figure in words, and the one line that explains them.

The figure is how often two versions that behave alike would differ by at least what was observed: on a comparison the
campaign is decided on, somewhere among all of them (:mod:`~threetears.evals.analysis.shown`), which is what calls it; on
a quick comparison's, at most, over every read it may have (:func:`quick_luck`), which calls it too; on any other, its own
(:func:`~threetears.evals.analysis.luck.luck_p`). It is said as that and nothing more: "luck alone would
do this 6% of the time", never "a 6% chance this is a coincidence", which is a different claim the figure does not measure.
Every page, table, chart note and figure-key filter reads its words here, so one luck never reads as two bands.

**One word for a gap that is called** (owner, 2026-12-25): a gap a campaign or a question is decided on is **shown** where
its test calls it, which is at a luck of 5% or less wherever the figure is that test's own (``ChangeLuck.by_figure``); up to
10% it is **likely, not shown**; past that it comes to one phrase, "no clear difference", with its figure beside it and no
direction (2026-12-24): "maybe worse" was said of a gap two identical versions would show 46% of the time. That is never
"the same": this run shows no clear difference, which is not evidence that there is none. The word follows the call and
never the figure as it is rounded, so a row that prints 5% and was not called is not shown. A quick comparison is read
while it runs, and its first sentence and its advice say which version is ahead: past 10% its row says that too, "ahead,
could be chance", for as long as its bet may still call it.

**Any other gap is a lead** (:data:`LEAD`): a number, its luck, and no word about it, since that luck is not corrected for
the rest (owner, 2026-12-24).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import Final, Literal, NamedTuple

from threetears.evals.analysis.luck import LUCK_EDGE
from threetears.evals.analysis.report.number_forms.fixed import FixedForms
from threetears.evals.analysis.report.unit_once import interval_beside
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA, unseen_share
from threetears.evals.analysis.style import ADDITIONS_UNTIMED, COUNTED_SINCE, NO_CLEAR_DIFFERENCE

__all__ = [
    "HALF_THE_TIME",
    "LIKELY_RANGE",
    "LUCK_HEADER",
    "LUCK_NOT_READ",
    "LUCK_UNBOUNDED",
    "LUCK_TAGS",
    "LUCK_UNKNOWN",
    "LUCK_WITHHELD",
    "NO_CLEAR_DIFFERENCE",
    "NO_LUCK",
    "ADJUSTED_FOR",
    "CALLED_INTERVAL",
    "SO_HEADER",
    "LEAD",
    "LUCK_ALONE",
    "LUCK_AMONG",
    "NOT_SHOWN",
    "TOO_FEW_END",
    "NO_WORSE",
    "SHOWN_WORSE_WITHIN",
    "MARGIN_AND_LUCK",
    "UNDECIDED",
    "UNDECIDED_NO_LUCK",
    "WITHIN_MARGIN",
    "LuckBand",
    "chance_luck",
    "could_be_chance",
    "how_to_read_luck",
    "quick_luck",
    "accepted_words",
    "few_said",
    "inside_clause",
    "inside_verdict",
    "Withheld",
    "not_judged",
    "rules_nothing_out",
    "lead_clause",
    "moved_alike_clause",
    "lead_verdict",
    "likely_range_head",
    "likely_range_level",
    "RangeKind",
    "RangeLine",
    "RangeMark",
    "RangeRead",
    "range_levels",
    "strict_range_head",
    "luck_aside",
    "luck_band",
    "luck_beside",
    "luck_clause",
    "luck_said",
    "luck_share",
    "luck_verdict",
    "luck_way",
    "says_luck",
    "shown_means",
    "too_few_cases",
]

LuckBand = Literal["shown", "likely", "chance"]

#: Up to and including this a gap that is not called is likely; past it, it could easily be chance.
_LIKELY: Final = LUCK_EDGE

#: The figure prints in tenths of a percent under this, and never there as the whole percent it is under.
_TENTHS_UNDER: Final = 0.01

#: Cases too few for luck ever to be under this say nothing by showing nothing (:func:`too_few_cases`).
_FEW: Final = 0.01

#: What a page calls how big a change could be, by the reading luck takes: it leaves out zero exactly where luck is 5% or
#: less, or on a quick comparison's luck of one read :data:`_LIKELY`, so the picture and the figure beside it never
#: disagree. A gate's interval is never called this.
LIKELY_RANGE: Final = "likely range"

#: What a level or a range that several comparisons are read together at says of them, after its name.
ADJUSTED_FOR: Final = "(adjusted for {size} comparisons)"

#: Which way a gap runs that could be chance and that a quick comparison's bet may still call: in a cell, and of its two
#: arms.
_RUNS: Final = {"better": "ahead", "worse": "behind"}
_RUNS_FROM: Final = {"better": "ahead of", "worse": "behind", "higher": "higher than", "lower": "lower than"}

#: From here up luck alone does as much at least half the time, so the gap leans no way at all. Its words are those of any
#: gap past :data:`_LIKELY`. What turns on it is the room a gap gets (a long table folds its row into one line, a page that
#: opens on no result keeps to one sentence), and whether trials not read took away what lean the others show.
HALF_THE_TIME: Final = 0.50

#: What a likely gap says after its direction: nothing is called there.
NOT_SHOWN: Final = "not shown"

#: What a gap the campaign is not decided on comes to, whatever its luck: a number, and no word for better or worse.
LEAD: Final = "a lead"

#: What such a figure is, once where a page prints one.
_HOW_TO_READ_LEADS: Final = "A lead is outside what the campaign decides, so it has its own luck and no verdict."

#: What a gap comes to that so few cases could hardly ever show: that nothing was seen says nothing.
TOO_FEW_END: Final = "too few to tell"
TOO_FEW: Final = f"only {{cases}} cases, {TOO_FEW_END}"
TOO_FEW_ONE: Final = f"only 1 case, {TOO_FEW_END}"
#: The same where enough cases ran, and too few of them came out differently on the two for any gap to be shown: a cell's, and
#: a sentence's that has said how large the gap is.
_TOO_FEW_APART: Final = f"only {{apart}} of {{cases}} cases differed, {TOO_FEW_END}"
_TOO_FEW_APART_SAID: Final = f"but only {{apart}} of {{cases}} cases came out differently, {TOO_FEW_END}"

#: From here up a cost is said as a multiple of the control's; under it, as a percentage more or less.
_TIMES_FROM: Final = 1.5

#: From here up the figure is said as "almost always".
_ALWAYS: Final = 0.95

#: What it is said as from half the time up where it is read among several comparisons: it is then the most that luck alone
#: would do, and no estimate of it.
_OFTEN: Final = "often"

#: The short tag a later mention carries in parentheses: ``10 points lower (shown)``.
LUCK_TAGS: Final[dict[LuckBand, str]] = {
    "shown": "shown",
    "likely": f"likely, {NOT_SHOWN}",
    "chance": "could be chance",
}

#: What a sentence says before the figure, which completes it.
_LUCK_DOES: Final = "luck alone would do this"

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

#: What the figure is, before what it counts.
_LUCK_IS: Final = "“Luck” is how often two identical versions would differ at least this much"

_SHOWN_AT, _LIKELY_AT = (FixedForms().share(edge).text for edge in (SIGNIFICANCE_ALPHA, _LIKELY))

#: When a gap is shown, likely or neither, a sentence each, off the edges :func:`luck_band` reads and the words every
#: verdict carries, so an edge moved is moved here too. It is said once on a page, on what the figure decides. "Likely" is
#: never said of the gap being real: a luck of 6% does not make a gap 94% likely to be.
_EXPLAINED: Final = (
    f"At {_SHOWN_AT} or less, a gap is shown. Over {_SHOWN_AT} and up to {_LIKELY_AT} it is likely better or worse, but not "
    f"shown. Over {_LIKELY_AT} it {LUCK_TAGS['chance']}."
)
#: The same on a page whose gaps another test calls: an input stored before a campaign's comparisons were read together, and a
#: question about a score, whose figure is of one read while its evidence is read after every case.
_EXPLAINED_BY_TEST: Final = (
    f"A gap is shown where its test calls it. Any other, up to a luck of {_LIKELY_AT}, is likely better or worse, but not "
    f"shown. Over {_LIKELY_AT} it {LUCK_TAGS['chance']}."
)

#: What a quick comparison's figure is besides, right after the line that explains luck (:func:`quick_luck`): its bet may be
#: read whenever the reader likes, so it is a ceiling over every read, and over every arm.
_QUICK_LUCK: Final = "The true figure may be lower: this one already allows for every version and every time you looked"


def quick_luck(once_on: str = "", *, unranged: bool = False) -> str:
    """The sentence that calls a quick comparison's figures a ceiling, true of every one on the page.

    :param once_on: The aspects whose figures are each one read's, as a sentence lists them: a question about a score, whose
        bet leans toward the side it asks about, so that its evidence calls a gap and not the figure. Empty where there is
        none.
    :param unranged: Whether some other figure on the page is of a reading that declares no range, which no bet can take, so
        that it keeps the figure of one read.
    :return: The sentence, and the one that says what such a figure counts.
    """
    said = f"{_QUICK_LUCK}."
    if once_on:
        said = f"{_QUICK_LUCK}, except on {once_on}, where it counts one read and the evidence is what shows a gap."
    return f"{said} A reading that declares no range, such as a cost, counts one read." if unranged else said


def how_to_read_luck(
    over: int | None,
    *,
    rereads: bool = False,
    leads: bool = False,
    called: Literal["figure", "test"] | None = "figure",
) -> str:
    """The line that explains the figure and the words it goes with, near the top of a page, once. It opens on the fact, with
    no lead-in saying that it explains something (owner, 2026-12-24).

    :param over: How many comparisons the page's campaign is decided on, read together; None on a page whose figures are
        each their own, as a quick comparison's are.
    :param rereads: Whether the figure is raised for the other times the campaign may be read, as on any but a plan of one
        look (:func:`~threetears.evals.analysis.significance.read_share`).
    :param leads: Whether the page prints a lead's figure too, which the line then says is none of them.
    :param called: What calls a gap on the page: the ``figure`` itself, another ``test`` (``ChangeLuck.by_figure``), or
        nothing, where every figure on it is a lead's.
    :return: The line.
    """
    counts = f" on any of the campaign's {over} deciding comparisons" if over is not None and over > 1 else ""
    counts += ", counting every time it may be read" if over is not None and rereads else ""
    explained = {"figure": _EXPLAINED, "test": _EXPLAINED_BY_TEST, None: ""}[called]
    return " ".join(filter(None, (f"{_LUCK_IS}{counts}.", explained, _HOW_TO_READ_LEADS if leads else "")))


#: Why how often a campaign could call anything by luck is not known, in place of what "shown" would promise.
_RATE_UNKNOWN: Final = {
    "uncounted": "the reads before this one are not all recorded",
    "untimed": ADDITIONS_UNTIMED,
    "sized": "its test was never measured over this many reads",
    "chosen": "what is compared was chosen after the results",
}


def rate_unknown(why: str) -> str:
    """That no page can say how often luck alone would have the campaign call anything, and why.

    :param why: Why, as :func:`~threetears.evals.analysis.promise.promise` names it.
    :return: The sentence.
    """
    return f"How often luck alone would show a gap here is not known: {_RATE_UNKNOWN[why]}."


def shown_means(
    at_most: float | None, *, fewest: int, unknown: str | None = None, apart: bool = False, rate: bool = True
) -> str:
    """What "shown" promises, once on a page, and what it does not: :func:`how_to_read_luck` says when a gap is.

    :param at_most: How often the campaign could call anything by luck
        (:func:`~threetears.evals.analysis.promise.promise`); None where that is not known.
    :param fewest: The cases its aspects were read over, the fewest where they differ.
    :param unknown: Why it is not known, as the promise names it.
    :param apart: Whether some version ran at another time than the one it is read against, with no check that the setup
        held still between them.
    :param rate: Whether to say how often: not on an aspect's own page where the campaign has others, which that page
        cannot answer for.
    :return: The sentences.
    """
    alike = "If the versions behaved alike, at most"
    if not rate:
        said = ""
    elif at_most is None:
        said = rate_unknown(unknown or "uncounted")
    elif at_most <= SIGNIFICANCE_ALPHA:
        said = f"{alike} 1 campaign in {FixedForms().one_in(SIGNIFICANCE_ALPHA).text} would show any gap."
    else:
        said = f"{alike} {FixedForms().confidence_share(at_most).text} of campaigns would show any gap. {COUNTED_SINCE}"
    rarest = FixedForms().one_in(unseen_share(fewest)).text
    said = f"{said} " if said else ""
    said += (
        f"With {fewest} case{'' if fewest == 1 else 's'}, a kind of case rarer than about 1 in {rarest} may be missing, and "
        "this cannot speak for it."
    )
    return f"{said} It assumes nothing else changed between the runs." if apart else said


def too_few_cases(cases: int) -> bool:
    """Whether a comparison is over so few paired cases that showing nothing says nothing: luck is never under ``2 ** (1 -
    cases)``, which every case falling one way comes to, and under eight cases that is over 1%.

    :param cases: The paired cases.
    :return: Whether to say so in place of "no clear difference", which would read as evidence.
    """
    return 2.0 ** (1 - cases) >= _FEW


def likely_range_level(levels: Collection[float] = ()) -> str:
    """The share of likely ranges (:data:`LIKELY_RANGE`) that hold the true change, where the change is one shift.

    :param levels: The levels the ranges drawn were read at (``ChangeLuck.range_level``); none for a quick comparison's.
    :return: ``90%``, or the lowest to the highest where they differ: ``95% to 99.4%``.
    """
    held = levels or (1 - LUCK_EDGE,)
    low, high = (FixedForms().confidence_share(level).text for level in (min(held), max(held)))
    return low if low == high else interval_beside(low, high)


def likely_range_head(adjusted: Collection[int | None] = ()) -> str:
    """What heads the likely ranges a table's column, a chart or a print holds: their name, and how many comparisons they
    are adjusted for where that is the same for each. A level is the method's to state, once (owner, 2026-12-25).

    :param adjusted: How many comparisons each range is adjusted for (``ChangeLuck.adjusted``); None for one read alone.
    :return: ``Likely range (adjusted for 16 comparisons)``, or ``Likely range``.
    """
    sizes = set(adjusted)
    return _headed(f"{LIKELY_RANGE[0].upper()}{LIKELY_RANGE[1:]}", sizes.pop() if len(sizes) == 1 else None)


#: What heads the intervals a chart draws of its changes where they are not the changes' likely ranges: those its reference
#: line is read on, or those each is called better or worse on.
_READ_ON: Final = "Range the {line} is read on"
CALLED_INTERVAL: Final = "Interval it is called on"

#: What a chart's reference line may be, whose ranges are then those it is read on.
RangeLine = Literal["margin", "floor", "budget"]

#: What a range says it was read without, after its name: that the arms were never paired, or that several slices are not
#: corrected together.
RangeMark = Literal["unpaired", "uncorrected"]


def strict_range_head(line: RangeLine | None, *, called: bool, adjusted: int | None, mark: RangeMark | None) -> str:
    """What heads the intervals a chart or table prints of its changes where it prints no likely range, as
    :func:`likely_range_head` heads those: a name and what they are adjusted for, never a level.

    :param line: What its reference line is (``margin``), which they are read against; None for none.
    :param called: Whether some change holds its luck beside them, so they are not how big it could be by that luck.
    :param adjusted: How many comparisons they are adjusted for; None for none.
    :param mark: What they were read without; None for nothing.
    :return: ``Range the margin is read on (adjusted for 18 comparisons)``, ``Likely range (unpaired)``.
    """
    name = _READ_ON.format(line=line) if line is not None else CALLED_INTERVAL if called else likely_range_head()
    return f"{name} ({mark})" if mark is not None else _headed(name, adjusted)


def _headed(name: str, adjusted: int | None) -> str:
    """A range's name, with how many comparisons it is adjusted for where that is several."""
    return name if adjusted is None or adjusted < 2 else f"{name} {ADJUSTED_FOR.format(size=adjusted)}"


#: How the ranges a page draws were read, a kind a sentence: those of what the campaign is decided on, those of a quick
#: comparison's bet, those read alone, a lead's, an interval a gap is called on where that is not its likely range, those a
#: reference line is read on, and those marked for what they were read without.
RangeKind = Literal[
    "decided", "quick", "alone", "lead", "called", "margin", "floor", "budget", "unpaired", "uncorrected"
]
_RANGE_LEVELS: Final[dict[RangeKind, str]] = {
    "decided": "The {size} comparisons the campaign is decided on are adjusted together, so each likely range of theirs is "
    "read at {level}.",
    "quick": "Where {size} comparisons are adjusted together, each likely range is read at {level}.",
    "alone": "Each likely range is read on its own, at {level}.",
    "lead": "A lead's likely range is read on its own, at {level}.",
    "called": "The interval a gap is called on, where that is not its likely range, is read at {level}.",
    "margin": "The range the margin is read on{adjusted} is at {level}.",
    "floor": "The range the floor is read on{adjusted} is at {level}.",
    "budget": "The range the budget is read on{adjusted} is at {level}.",
    "unpaired": "A range marked unpaired is read on its own, at {level}.",
    "uncorrected": "A range marked uncorrected is read on its own, at {level}.",
}

#: How a range is read: its kind, how many comparisons it is adjusted for, and its level, a share.
RangeRead = tuple[RangeKind, int | None, float]


def range_levels(read: Iterable[RangeRead]) -> str:
    """The level each kind of range on a page is read at, for its method: a head says how many comparisons a range is
    adjusted for (:func:`likely_range_head`), and never the level that comes to, which few readers want.

    :param read: Each range: its kind, how many comparisons it is adjusted for, and the level it is read at.
    :return: The sentences, no level said twice of ranges read one way; empty where there is no range.
    """
    held: dict[tuple[RangeKind, int], set[float]] = {}
    for kind, size, level in read:
        held.setdefault((kind, size or 1), set()).add(level)
    if held.get(("lead", 1), set()) <= held.get(("alone", 1), set()):
        # A lead's is then one of those the sentence on a range read alone states.
        held.pop(("lead", 1), None)
    kinds = list(_RANGE_LEVELS)
    said: list[str] = []
    for (kind, size), levels in sorted(held.items(), key=lambda one: (kinds.index(one[0][0]), one[0][1])):
        count = FixedForms().count(size).text
        adjusted = f", adjusted for {count} comparisons," if size > 1 else ""
        said.append(_RANGE_LEVELS[kind].format(size=count, adjusted=adjusted, level=likely_range_level(levels)))
    return " ".join(said)


def chance_luck() -> str:
    """The luck past which a gap comes to no clear difference, as a sentence that sizes such a gap names it.

    :return: ``luck over 10%``.
    """
    return f"luck over {FixedForms().share(_LIKELY).text}"


def could_be_chance(luck: float) -> bool:
    """Whether luck alone could easily give a gap, past which no way it runs is said unless its test calls it.

    :param luck: The share, 0 to 1.
    :return: True past 10%.
    """
    return luck > _LIKELY


def luck_band(luck: float, *, called: bool) -> LuckBand:
    """How strongly a gap a campaign or a question is decided on is said.

    :param luck: The share, 0 to 1.
    :param called: Whether its test calls it better or worse, which is what "shown" says and the figure never decides alone.
    :return: ``shown`` where it is called, ``likely`` to 10%, ``chance`` past it.
    """
    if called:
        return "shown"
    return "chance" if could_be_chance(luck) else "likely"


def luck_share(luck: float) -> str:
    """The figure as a percentage that never reads as another side of an edge than its own: rounded, then held to its side
    of the edge (``5.04%`` is ``6%``, beside a gap that is not shown; ``49.6%`` is ``49%``, beside a line on the rows luck
    gives at least half the time), since a reader sees the rounded figure beside the words the unrounded one chose.

    :param luck: The share, 0 to 1.
    :return: ``under 0.1%``, ``0.4%``, ``6%``, ``17%``.
    """
    return (
        FixedForms()
        .banded_share(luck, under=(_TENTHS_UNDER, HALF_THE_TIME, _ALWAYS), over=(SIGNIFICANCE_ALPHA, _LIKELY))
        .text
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


#: What a figure in a bracket opens on (:func:`luck_beside`), which :func:`says_luck` knows it by.
_FIGURE: Final = "luck "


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
    called: bool,
    better: bool | None,
    up: bool,
    spend: bool = False,
    multiple: float | None = None,
    cases: int | None = None,
    needs: int | None = None,
    apart: int | None = None,
    pending: bool = False,
) -> str:
    """What a gap a campaign or a question is decided on comes to for one arm, in a cell: its direction where it is shown or
    likely, or that there is no clear difference.

    :param luck: The share, 0 to 1.
    :param arm: The arm compared, as the reader knows it; empty where the row or the sentence names it already.
    :param called: As :func:`luck_band` reads it.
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
    :param pending: Whether a quick comparison's bet may still call it, so that past the "likely" band it still says
        which way it runs; never True of two that read alike, which run no way.
    :return: ``1214 shown worse``, ``1214 likely better, not shown``, or ``no clear difference``; ``shown worse`` with no
        arm; ``1214 ahead, could be chance`` where it is ``pending``. For money spent, ``costs 2.6× as much (shown)``,
        ``costs 27% more (likely, not shown)``, or, with no multiple held, ``1214 costs more (shown)``. ``only 5 cases,
        too few to tell`` where they are.
    """
    band = luck_band(luck, called=called)
    if band == "chance" and (told := _no_way(cases, needs, apart, pending=pending)) is not None:
        return told
    if spend:
        said = f"{arm} {_costs(up)}".lstrip() if multiple is None else _spend_size(multiple)
        return f"{said} ({LUCK_TAGS[band]})"
    way = _way(better, up)
    if band == "chance":
        return f"{arm} {_RUNS.get(way, way)}, {LUCK_TAGS[band]}".lstrip()
    return f"{arm} {luck_way(band, way)}".lstrip()


def _no_way(cases: int | None, needs: int | None, apart: int | None, *, pending: bool) -> str | None:
    """What a gap past the "likely" band comes to, as :func:`luck_verdict` reads its cases; None where it says which way
    it runs all the same."""
    if cases is not None and (cases < needs if needs is not None else too_few_cases(cases)):
        return TOO_FEW_ONE if cases == 1 else TOO_FEW.format(cases=cases)
    if _few_apart(cases, needs, apart):
        return _TOO_FEW_APART.format(apart=apart, cases=cases)
    return None if pending else NO_CLEAR_DIFFERENCE


def _few_apart(cases: int | None, needs: int | None, apart: int | None) -> bool:
    """Whether too few of a gap's cases came out differently for any gap to be shown, of cases enough to show one."""
    return cases is not None and needs is not None and cases >= needs and 0 < (apart or 0) < needs


def luck_way(band: Literal["shown", "likely"], way: str) -> str:
    """Which way a gap runs, as strongly as its band says it.

    :param band: The gap's band (:func:`luck_band`): past those no way is said.
    :param way: The way: ``worse``, ``higher``.
    :return: ``shown worse``; ``likely higher, not shown``.
    """
    return f"shown {way}" if band == "shown" else f"likely {way}, {NOT_SHOWN}"


def _way(better: bool | None, up: bool) -> str:
    return ("higher" if up else "lower") if better is None else ("better" if better else "worse")


def _costs(up: bool) -> str:
    return "costs more" if up else "costs less"


def few_said(cases: int | None, needs: int | None, apart: int | None) -> str | None:
    """How a sentence that has said how large a gap is goes on where too few of its cases came out differently for any gap to
    be shown, as :func:`luck_verdict` reads its cases.

    :param cases: The paired cases.
    :param needs: The fewest that must come out differently before any gap can be shown.
    :param apart: How many did.
    :return: ``but only 4 of 20 cases came out differently, too few to tell``; None where that is not why.
    """
    return _TOO_FEW_APART_SAID.format(apart=apart, cases=cases) if _few_apart(cases, needs, apart) else None


def luck_clause(
    luck: float,
    arm: str,
    control: str,
    *,
    called: bool,
    better: bool | None,
    up: bool,
    spend: bool = False,
    multiple: float | None = None,
    cases: int | None = None,
    needs: int | None = None,
    apart: int | None = None,
    over: int | None = None,
    figure: bool = True,
    pending: bool = False,
    better_end: str = "",
) -> str:
    """What a gap comes to where a sentence says it of its two arms, with the figure it is read from: a line that opens a
    page, a listing's or an exit line, where no column holds either.

    :param luck: The share, 0 to 1.
    :param arm: The arm compared, as the reader knows it.
    :param control: The arm it is compared with.
    :param called: As :func:`luck_band` reads it.
    :param better: As :func:`luck_verdict` reads it.
    :param up: As :func:`luck_verdict` reads it.
    :param spend: As :func:`luck_verdict` reads it.
    :param multiple: As :func:`luck_verdict` reads it.
    :param cases: As :func:`luck_verdict` reads it.
    :param needs: As :func:`luck_verdict` reads it.
    :param apart: As :func:`luck_verdict` reads it.
    :param over: As :func:`luck_said` reads it.
    :param figure: Whether the figure is said after it; False where there is none to say (:data:`LUCK_NOT_READ`,
        :data:`LUCK_UNBOUNDED`), or the sentence goes on to it.
    :param pending: As :func:`luck_verdict` reads it.
    :param better_end: What a gap's better side is, in brackets after the control, on a measure whose better end is not
        the higher one (`` (lower is better)``); empty where the sentence leaves it out.
    :return: ``v2 likely worse than v1, not shown (luck alone would do this 6% of the time)``, ``no clear difference between
        v2 and v1 (luck alone would do this 46% of the time)``, ``v2 ahead of v1, but that could be chance (…)``, ``v2
        costs 2.6× as much as v1 (shown: luck alone would do this under 0.1% of the time)``, ``only 5 cases, too few to
        tell v2 from v1 (…)``; with no closing stop.
    """
    does = f"{_LUCK_DOES} {luck_said(luck, over=over)}" if figure else ""
    band, way = luck_band(luck, called=called), _way(better, up)
    told = _no_way(cases, needs, apart, pending=pending) if band == "chance" else None
    if told is None and spend:
        size = _costs(up) if multiple is None else _spend_size(multiple)
        said = f"{arm} {size} {'as' if size.endswith(' as much') else 'than'} {control}"
        return f"{said} ({': '.join(filter(None, (LUCK_TAGS[band], does)))})"
    if told is not None:
        said = f"{told} between {arm} and {control}" if told == NO_CLEAR_DIFFERENCE else f"{told} {arm} from {control}"
    elif band == "chance":
        said = f"{arm} {_RUNS_FROM[way]} {control}{better_end}, but that {LUCK_TAGS[band]}"
    else:
        said, comma, unshown = luck_way(band, way).partition(",")
        said = f"{arm} {said} than {control}{better_end}{comma}{unshown}"
    return f"{said} ({does})" if does else said


def says_luck(line: str) -> bool:
    """Whether a page's first line gives a luck figure, or a change as likely or as possible chance, so that its reader needs
    what luck is and where each of those words begins.

    :param line: The line, as the page prints it.
    :return: Whether it does.
    """
    likely = [luck_way("likely", way).partition(",")[0] for way in ("better", "worse", "higher", "lower")]
    return any(said in line for said in (_LUCK_DOES, f"({_FIGURE}", LUCK_TAGS["chance"], LUCK_TAGS["likely"], *likely))


def accepted_words(margin: str, *, worse: bool, points: bool = True, than: str = "", ahead: bool = False) -> str:
    """What a gap comes to in a page's first lines where the margin's own test shows it inside the margin: with the margin's
    size, which a cell leaves to the column beside it (:func:`inside_verdict`).

    :param margin: The margin's size in the page's form, with no unit where it is ``points``.
    :param worse: Whether the gap is shown worse all the same.
    :param points: Whether the margin is in points.
    :param than: What the arm is worse than, opening on its space (`` than v1``); empty where the sentence has said it.
    :param ahead: Whether the sentence has said that the arm is ahead, which "no more than 5 points worse" would take back.
    :return: ``shown worse than v1, within the 25-point margin you accept``, ``no more than 5 points worse, the most you
        accept``, ``and shown not to be worse by more than the 5 points you accept``.
    """
    if worse:
        return f"shown worse{than}, within the {margin}{'-point' if points else ''} margin you accept"
    unit = "" if not points else " point" if margin == "1" else " points"
    if ahead:
        return f"and shown not to be worse{than} by more than the {margin}{unit} you accept"
    return f"no more than {margin}{unit} worse{than}, the most you accept"


def inside_verdict(arm: str, *, worse: bool, multiple: float | None = None) -> str:
    """What a gap the campaign is decided on comes to in a cell where the margin's own test shows it inside the margin.

    :param arm: As :func:`luck_verdict` reads it.
    :param worse: Whether it is shown worse all the same.
    :param multiple: As :func:`luck_verdict` reads it, whose size is then said in place of "worse".
    :return: ``no worse than the margin``; ``1214 shown worse, within the margin``, ``costs 27% more (shown), within the
        margin``.
    """
    if not worse:
        return f"{arm} {NO_WORSE}".lstrip()
    said = (
        SHOWN_WORSE_WITHIN if multiple is None else f"{_spend_size(multiple)} ({LUCK_TAGS['shown']}), {WITHIN_MARGIN}"
    )
    return f"{arm} {said}".lstrip()


def inside_clause(arm: str, control: str, *, worse: bool, multiple: float | None = None) -> str:
    """The same where a sentence says it of its two arms.

    :param arm: The arm, as the reader knows it.
    :param control: The arm it is compared with.
    :param worse: As :func:`inside_verdict` reads it.
    :param multiple: As :func:`inside_verdict` reads it.
    :return: ``v2 against v1 no worse than the margin``, ``v2 shown worse than v1, within the margin``, ``v2 costs 27% more
        than v1: shown, and within the margin``, with no bracket of its own, as its luck may follow in one; with no
        closing stop.
    """
    if not worse:
        return f"{arm} against {control} {NO_WORSE}"
    if multiple is None:
        return f"{arm} shown worse than {control}, {WITHIN_MARGIN}"
    size = _spend_size(multiple)
    than = "as" if size.endswith(" as much") else "than"
    return f"{arm} {size} {than} {control}: {LUCK_TAGS['shown']}, and {WITHIN_MARGIN}"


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
    if multiple is None and up is None:
        return f"{arm} {_THE_SAME} as {control}"
    said = _moved(arm, control, up=bool(up), multiple=multiple)
    return f"{said}, {LEAD} ({_LUCK_DOES} {luck_said(luck)})" if figure else f"{said}, {LEAD}"


def _moved(arm: str, control: str, *, up: bool, multiple: float | None) -> str:
    if multiple is None:
        return f"{arm} reads {'higher' if up else 'lower'} than {control}"
    size = _spend_size(multiple)
    return f"{arm} {size} {'as' if size.endswith((' as much', ' the same')) else 'than'} {control}"


def moved_alike_clause(arm: str, control: str, *, up: bool, multiple: float | None = None) -> str:
    """Two arms on a measure every case of which changed by the same amount, which no test can set against luck.

    :param arm: The arm, as the reader knows it.
    :param control: The arm it is read against.
    :param up: Whether the arm reads higher.
    :param multiple: As :func:`luck_verdict` reads it.
    :return: ``v2 costs 2.0× as much as v1, not judged (every case changed by the same amount)``, with no closing stop.
    """
    return f"{_moved(arm, control, up=up, multiple=multiple)}, {LUCK_WITHHELD['constant'].aside}"


def _spend_size(multiple: float) -> str:
    if multiple >= _TIMES_FROM:
        return f"costs {FixedForms().multiple(multiple).text}× as much"
    if multiple == 1.0:
        return "costs the same"
    # A gap that rounds to nothing is still the gap its luck was read for.
    size = FixedForms().share(max(0.01, abs(multiple - 1.0))).text
    return f"costs {size} {'more' if multiple > 1.0 else 'less'}"


def luck_beside(said: str, luck: float, *, over: int | None = None, in_brackets: bool = False) -> str:
    """A verdict with its figure after it, where there is no column for the figure: a chart's row, a line of reasons. The
    figure joins the tag a cost's verdict carries, so one bracket says how sure it is.

    :param said: The verdict (:func:`luck_verdict`).
    :param luck: The share, 0 to 1.
    :param over: As :func:`luck_aside` reads it.
    :param in_brackets: Whether the verdict stands in brackets of its own, as a cell's does after its figures, so the
        figure goes after a comma: no bracket holds another.
    :return: ``shown worse (luck 3%)``; ``costs 27% more (shown, luck 3%)`` for ``costs 27% more (shown)``; ``shown
        worse, luck 3%`` in brackets.
    """
    figure = f"{_FIGURE}{luck_aside(luck, over=over)}"
    for tag in LUCK_TAGS.values():
        if f" ({tag})" in said:
            return said.replace(f" ({tag})", f" ({tag}, {figure})")
    return f"{said}, {figure}" if in_brackets else f"{said} ({figure})"
