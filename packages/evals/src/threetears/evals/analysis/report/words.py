"""The words a report is read in — one vocabulary for every surface a page is read on.

A confidence tier, an evidence tier, a verdict and an arm are each spelled once, here, and the
:class:`~threetears.evals.analysis.report.model.Report` every door renders takes them from this module. Two spellings
of one arm on two surfaces would read as two arms.

**The first two screens speak a reader's words, not the engine's.** A trial is one case run once on one arm, and it
is passed, failed (the candidate's failure) or lost (the test setup's). The engine's own nouns for the same things —
a cell, an observation, an exclusion, the rig, the harness, the apparatus, a reserved judge axis's stored id — never
reach those screens; :data:`ENGINE_WORDS` maps each to what a reader is told instead, and
:data:`FIRST_SCREEN_BANNED` is what a test holds the rendered screens to. No arm is ever called a winner.
"""

from __future__ import annotations

import re
import typing
from types import MappingProxyType
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

from threetears.evals.analysis.arms import (
    ELISION,
    LABEL_LEVEL_CHARS,
    applicable_levers,
    distinguishing_axes,
    elide_level,
    naming_levels,
)
from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME, AnalysisContextBundle, ComparisonVerdict
from threetears.evals.analysis.bundle.surface import bundle_decision_surface
from threetears.evals.analysis.report.parts.appendix_words import listed
from threetears.evals.analysis.report.parts.words import AT_EACH_LOOK
from threetears.evals.kernel.analysis_measures import BarDecision
from threetears.evals.analysis.stats import UNIFORM_MOVE_NEEDS_RANGE
from threetears.evals.analysis.style import (
    COUNTED_SINCE,
    named_arm_labels,
    printed_arm_labels,
    left_undecided,
    lever_reader_name,
    humanize,
    judged_name,
    measure_name,
)
from threetears.evals.analysis.report.number_forms.fixed import FixedForms
from threetears.evals.analysis.report.level_words import EMPTY, NOT_CHANGED, is_empty, is_unset
from threetears.evals.kernel.campaign import (
    ConfidenceTier,
)
from threetears.evals.kernel.declaration import PASS_RATE_READING, CampaignArm
from threetears.evals.kernel.metrics import ACCURACY_MEASURE, MATCH_MEASURE, goal_check_measure, goal_check_of
from threetears.evals.kernel.surface import DecisionSurface, GuardrailCheck, GuardrailDecision

if TYPE_CHECKING:
    from threetears.evals.analysis.campaign_bundle import ArmSpelling, CampaignBundle


def _literal_values(annotation: Any) -> frozenset[str]:
    """Every value a ``Literal`` annotation admits, through an optional ``| None``."""
    if typing.get_origin(annotation) is Literal:
        return frozenset(typing.get_args(annotation))
    return frozenset(value for arg in typing.get_args(annotation) for value in _literal_values(arg))


def worded(words: dict[str, str], annotation: Any, what: str) -> dict[str, str]:
    """Refuse at import a word table that does not cover exactly the values its field admits.

    A value added to the model and not here would otherwise reach the page as its raw token — the very vocabulary
    a reader's layout exists to keep from them.

    :param words: Value → its words.
    :param annotation: The ``Literal`` the values come from.
    :param what: What the values are, for the refusal.
    :return: ``words``, unchanged.
    :raises RuntimeError: The table and the ``Literal`` disagree.
    """
    if set(words) != _literal_values(annotation):
        raise RuntimeError(
            f"the page's words for {what} {sorted(words)} do not match the model's {sorted(_literal_values(annotation))}"
        )
    return words


#: The engine's nouns, and what a reader of a report's first two screens is told in their place.
ENGINE_WORDS: dict[str, str] = {
    "cell": "arm",
    "observation": "trial",
    "excluded": "lost to the test setup",
    "rig": "test setup",
    "harness": "test setup",
    "apparatus": "test setup",
    "__outcome__": "outcome",
    "__transcript__": "transcript",
}

#: Words that never appear on a report's first two screens: the engine's nouns, and "winner", which no arm is.
FIRST_SCREEN_BANNED: tuple[str, ...] = (*ENGINE_WORDS, "winner")

#: A confidence tier as a reader says it.
CONFIDENCE_WORDS = worded(
    {"very_high": "very high", "high": "high", "medium": "medium", "low": "low"}, ConfidenceTier, "a confidence tier"
)

#: What a contrast's test said against the control, as a reader says it: each arm by its label and the direction by
#: name, never "the control", which a reader took for a place ("improved on the control" read as "in the control").
#: Filled by :func:`comparison_words`.
COMPARISON_VERDICT_WORDS = worded(
    {
        "improved": "{arm} shown better than {control}{better_end}",
        "regressed": "{arm} shown worse than {control}{better_end}",
        "equivalent": "{arm} and {control} equivalent, within the measure's margin",
        "not_separated": left_undecided(["{arm}"], "{control}"),
        "untested": "untested",
    },
    ComparisonVerdict,
    "a comparison verdict",
)

#: A measure's better end, in brackets, where it is not the higher one a reader assumes.
LOWER_IS_BETTER = " (lower is better)"

#: Each reason a bundle stores in the engine's words, as a page says it. A stored reason is part of the evidence a
#: bundle's fingerprint and evidence digest read, so its text never changes once stored: rewording it in the engine
#: would move every stored campaign carrying it and make each host regenerate its reports for a wording change. The
#: stored text stays byte for byte as written, and a page rewords it here, at render time (:func:`reason_words`).
_STORED_REASON_WORDS: dict[str, str] = {
    UNIFORM_MOVE_NEEDS_RANGE: (
        "declare value_range on this measure for a uniform move to be tested: every case moved by the same amount, "
        "and with no declared range no test of a mean can tell that from no move (the exact sign-flip test asks "
        "whether the move is symmetric about zero, not whether the mean moved, and an unbounded value can hide a rare "
        "large move the other way), so this change is undecided, and nothing here says they are alike"
    ),
}

#: The same reason in a written report, which says how likely luck is and never that two arms cannot be told apart.
_UNIFORM_MOVE_WRITTEN = (
    "every case moved by the same amount, and the measure declares no range, so the test cannot rule out a rare "
    "large move the other way; declaring value_range on the measure lets it be tested"
)


#: How a campaign reading's stored reason ends for a superiority row called nothing (``its interval reaches zero, so v2
#: and v1 are not separated``), stored with an analysis's readings (its frame): the arms it names, ``{arm} and
#: {control}``, are kept and said in the glossary's sentence (:func:`left_undecided`).
_STORED_UNSEPARATED = re.compile(r", so (?P<arms>[^,;]+?) are not separated")

#: A reason stored with an analysis's readings while a row was corrected across its arm's aspects alone, naming the level
#: that read it at (``clears zero at 95%, not at the 97.5% its gains are read at, corrected across v2's aspects``): a page
#: says what the correction does, never the adjusted level, which is the Method's (owner ruling, level in headings).
_STORED_CORRECTED_LEVEL = re.compile(
    r"clears zero at (?P<nominal>\S+%), not at the \S+% its (?P<side>gain|drop)s are read at, corrected across "
)

#: A family's stored disclosure naming its per-interval level beside its joint one (``Each interval is at 99.55%, so
#: the family's intervals hold together at 95%.``).
_STORED_PER_INTERVAL = re.compile(
    r"Each interval is at \S+%, so the family's intervals hold together at (?P<joint>\S+%(?: at each look)?)\."
)

#: The same sentence's claim, which is one look's: a family under a plan of looks states its own over the plan.
_STORED_JOINT = re.compile(r"(so the family's intervals hold together at \S+%)\.")

#: A campaign's stored disclosure saying how often it calls anything wrongly, which its looks may not be shown to hold.
_STORED_CALLED = re.compile(
    rf"(in at most \S+% of campaigns whose versions behave alike)\.(?: {re.escape(COUNTED_SINCE)})?"
)

#: What the other stored disclosures say of an interval's own level: a quick comparison's bet's, its even hedge's and a lead's.
_STORED_AT_LEVEL = (
    (re.compile(r"Each interval is at \S+%: "), "Each interval holds "),
    (
        re.compile(
            r"Each interval is the even hedge's at \S+%: (every difference no read so far has ruled out), each end a \S+% bound "
            r"on its own side\."
        ),
        r"Each interval is the even hedge's: \g<1>.",
    ),
    (re.compile(r"Each interval is at \S+%, read on its own\."), "Each interval is read on its own."),
)

#: Its sentence on each interval's own level.
_STORED_OWN_LEVEL = re.compile(
    r"Each interval is read on its own, at \S+% unless it states another level: every difference its row's test does not "
    r"reject there, so it leaves out zero exactly where the row is called\."
)


def disclosure_at_each_look(disclosure: str) -> str:
    """A family's stored disclosure where its level is not shown to hold over the looks taken
    (:func:`~threetears.evals.analysis.caveats.plan_unshown`): how often a campaign calls anything wrongly
    is said not to be shown over them, and what a quick comparison's intervals hold together at is said of each look. The
    stored sentence is not reworded: looks are counted after it, and are no part of the input's digest.

    :param disclosure: The disclosure as stored.
    :return: The disclosure, its level said to be shown no further than it is.
    """
    said = _STORED_JOINT.sub(rf"\g<1>{AT_EACH_LOOK}.", disclosure)
    return _STORED_CALLED.sub(r"\g<1>, which is not shown to hold over the looks taken.", said)


def disclosure_words(disclosure: str) -> str:
    """A family's disclosure, as the bundle stores it, as a page says it: what the family guarantees together, never each
    interval's own level, which the method states once for the page
    (:func:`~threetears.evals.analysis.report.luck_words.range_levels`). Any other disclosure reads unchanged.

    :param disclosure: The disclosure as stored.
    :return: The disclosure in the page's words.
    """
    said = _STORED_PER_INTERVAL.sub(r"The family's intervals hold together at \g<joint>.", disclosure)
    for stored, reworded in _STORED_AT_LEVEL:
        said = stored.sub(reworded, said)
    return _STORED_OWN_LEVEL.sub("Each interval leaves out zero exactly where its row is called better or worse.", said)


def reason_words(reason: str | None) -> str | None:
    """A reason a bundle stores, as a page says it: each stored text :data:`_STORED_REASON_WORDS` rewords in the
    reader's words wherever it appears, a reading's stored "are not separated" sentence (:data:`_STORED_UNSEPARATED`)
    says the evidence leaves its arms undecided, and any other reason reads unchanged.

    :param reason: The reason as the bundle stores it, or None where it stores none.
    :return: The reason in the page's words, or None.
    """
    if reason is None:
        return None
    for stored, said in _STORED_REASON_WORDS.items():
        reason = reason.replace(stored, said)
    reason = _STORED_CORRECTED_LEVEL.sub(r"clears zero at \g<nominal> on its own, not once corrected across ", reason)
    return _STORED_UNSEPARATED.sub(r", so the evidence leaves \g<arms> undecided", reason)


def written_reason(reason: str | None) -> str | None:
    """A reason a bundle stores, as a written report's figures say it: as :func:`reason_words`, but where the reason is
    that a pass rate's interval reaches zero, that much alone, never that its two arms cannot be told apart: the report
    says how likely luck is, and the interval allows for every comparison the campaign is decided on.

    :param reason: The reason as the bundle stores it, or None where it stores none.
    :return: The reason in the report's words, or None.
    """
    if reason is None:
        return None
    reason = _STORED_UNSEPARATED.sub("", reason)
    reason = reason.replace(UNIFORM_MOVE_NEEDS_RANGE, _UNIFORM_MOVE_WRITTEN)
    return reason_words(reason)


def comparison_words(verdict: ComparisonVerdict, arm: str, control: str, *, higher_is_better: bool = True) -> str:
    """A contrast's verdict in words, each arm by its label: ``v2 shown better than v1``, ``v2 shown worse than v1 (lower is
    better)``, ``the evidence leaves v2 and v1 undecided``.

    :param verdict: What the contrast's test came to.
    :param arm: The arm read against the control, as the page names it.
    :param control: The control, as the page names it.
    :param higher_is_better: The reading's direction; a lower-is-better reading's better end is said in brackets.
    :return: The words.
    """
    better_end = "" if higher_is_better else LOWER_IS_BETTER
    return COMPARISON_VERDICT_WORDS[verdict].format(arm=arm, control=control, better_end=better_end)


#: Where an arm stands against the control on a reading the bet read and did not decide: the lead's direction, said
#: before its estimate, its interval and its evidence, never a bare "undecided", which a reader takes for "the same".
_StandingSide = Literal["ahead", "behind", "level"]

#: Filled by :func:`standing_words`.
_STANDING_WORDS = worded(
    {
        "ahead": "{arm} ahead of {control}{better_end}, undecided",
        "behind": "{arm} behind {control}{better_end}, undecided",
        "level": "{arm} level with {control}, undecided",
    },
    _StandingSide,
    "an undecided standing",
)

#: The estimate's sentence on such a reading, its size already in the page's form: ``Over 8 paired cases, v2 is 29
#: points ahead of v1.`` Filled by :func:`standing_words`'s caller through :func:`estimate_sentence`.
_ESTIMATE_WORDS = worded(
    {
        "ahead": "Over {cases} paired cases, {arm} is {size} ahead of {control}.",
        "behind": "Over {cases} paired cases, {arm} is {size} behind {control}.",
        "level": "Over {cases} paired cases, {arm} and {control} are level.",
    },
    _StandingSide,
    "an estimate",
)


def standing_side(delta: float | None, *, higher_is_better: bool) -> _StandingSide:
    """Which side of the control an arm's change puts it on, the better side ``ahead``."""
    if not delta:
        return "level"
    return "ahead" if (delta > 0) == higher_is_better else "behind"


#: What a question's primary still waits for, said after what its change comes to so far
#: (:data:`PROOF_PENDING`, :func:`standing_words`): its bet can yet decide it.
_PENDING = "proof pending"
PROOF_PENDING = f"; {_PENDING}"

#: Where an arm stands on a question's primary that its bet has not yet decided, which the bet can still decide, where
#: no luck speaks for it: what the proof line says beside the advice above it, never "undecided", which beside an advice
#: to switch reads as "nobody knows what to do". Filled by :func:`standing_words`.
_UNPROVEN_WORDS = worded(
    {
        "ahead": "{arm} ahead of {control}{better_end}, " + _PENDING,
        "behind": "{arm} behind {control}{better_end}, " + _PENDING,
        "level": "{arm} level with {control}, " + _PENDING,
    },
    _StandingSide,
    "an unproven standing",
)


def standing_words(
    side: _StandingSide, arm: str, control: str, *, higher_is_better: bool = True, provable: bool = False
) -> str:
    """An undecided contrast the bet read that its luck says nothing of, in words: ``v2 ahead of v1, undecided``; on a
    question's primary, which the bet can still decide (``provable``), ``v2 ahead of v1, proof pending``.

    :param side: Where the arm stands (:func:`standing_side`).
    :param arm: The arm read against the control, as the page names it.
    :param control: The control, as the page names it.
    :param higher_is_better: The reading's direction; a lower-is-better reading's better end is said in brackets.
    :param provable: Whether the contrast is a question's primary, which its bet decides once its evidence clears the
        proof's bar.
    :return: The words.
    """
    better_end = "" if higher_is_better else LOWER_IS_BETTER
    table = _UNPROVEN_WORDS if provable else _STANDING_WORDS
    return table[side].format(arm=arm, control=control, better_end=better_end)


def proof_bar_words(figure: str) -> str:
    """What a question's undecided primary needs to be proven, said after its evidence's sentence, the figure in the
    page's form on the scale the evidence is printed on: ``; proving it needs evidence of 22``, in the words the advice
    states its own bar in.

    :param figure: The evidence the proof's bar comes to, in the page's form.
    :return: The clause, opening on its semicolon.
    """
    return f"; proving it needs evidence of {figure}"


#: What the advice line does, by its value (``FamilyComparison.advice``). Filled by :func:`advice_words`.
_ADVICE_ACTIONS = worded(
    {"switch": "Advice{on}: switch to {arm}.", "keep": "Advice{on}: keep {control}."},
    Literal["switch", "keep"],
    "an advice",
)


#: What the same sentence says of a switch advised before the gap is called: the advice takes less evidence than a call.
_COULD_BE_LUCK = ", though the gap could still be luck"


def advice_words(
    advice: Literal["switch", "keep"],
    arm: str,
    control: str,
    *,
    on: str = "",
    uncalled: bool = False,
    alone: str | None = None,
) -> str:
    """The advice line's action, the one owner of it: ``Advice: switch to v2.`` or ``Advice: keep v1.``; on a page of
    several aspects, ``Advice on billing: switch to v2.``; ahead of a call, ``Advice: switch to v2, though the gap could still
    be luck.``; after a breach the arm is said to have made, ``Advice on Right score alone: switch to v2.``

    :param advice: What the advice says.
    :param arm: The arm it advises switching to, as the page names it.
    :param control: The control it advises keeping, as the page names it.
    :param on: The aspect it is about, opening on its space (`` on billing``); empty on a page of one aspect.
    :param uncalled: Whether it switches on a gap not called better, on a question with no margin.
    :param alone: The reading the advice rests on, as the page heads it, where the arm broke a guardrail that reading does
        not hold: the advice is said to be on it alone. None elsewhere.
    :return: The sentence, with its closing stop.
    """
    on = on if alone is None else f" on {alone}{on} alone"
    said = _ADVICE_ACTIONS[advice].format(arm=arm, control=control, on=on)
    return f"{said.removesuffix('.')}{_COULD_BE_LUCK}." if uncalled else said


class Accepted(NamedTuple):
    """The drop a question accepts, its margin, on the reading the advice reads.

    :ivar size: It in the reading's units, in the page's form, its unit with it (``25 points``).
    :ivar scale: On a reading that is no 0 to 1 rate, whose units the margin was not written in, what share of the scale it
        is: `` (5% of its 1 to 5 scale)``. Empty on a rate.
    """

    size: str
    scale: str = ""

    @property
    def said(self) -> str:
        """What a sentence calls it: ``the 5 points you accept``, ``the 0.2 you accept (5% of its 1 to 5 scale)``."""
        return f"the {self.size} you accept{self.scale}"


def advice_worst_words(side: _StandingSide, control: str, size: str) -> str:
    """The advice line's one caveat where its interval matters most: how far the arm could be behind the control at
    worst (the interval's low end), or the gain the low end still holds where it is above zero: ``At worst it is 25
    points behind v1.``, ``At worst it is 21 points ahead of v1.`` A question with a margin says what its margin's test
    shows instead (:func:`advice_margin_words`).

    :param side: Which side of the control the low end lies on (:func:`standing_side` of it).
    :param control: The control, as the page names it.
    :param size: The low end's size in the page's form, its unit with it; unread where ``side`` is level.
    :return: The sentence, with its closing stop.
    """
    if side == "level":
        return f"At worst it is level with {control}."
    return f"At worst it is {size} {'ahead of' if side == 'ahead' else 'behind'} {control}."


def advice_margin_words(arm: str, accepted: Accepted, *, shown: bool, worse: bool, keep: bool) -> str:
    """The advice line's one caveat on a question with a margin: what the margin's own test shows, with no worst case of its
    own beside the likely range's: ``It is worse, but by less than the 25 points you accept.``, ``It is no more than 25
    points worse, the most you accept.``, or, where that test does not show it, ``It could still be worse by more than the 25
    points you accept.``

    :param arm: The arm, as the page names it, which a line that keeps the control says it of.
    :param accepted: The margin.
    :param shown: Whether that test shows the arm inside the margin.
    :param worse: Whether the arm is shown worse all the same.
    :param keep: Whether the advice keeps the control, so the caveat is why.
    :return: The sentence, with its closing stop.
    """
    if keep:
        return f"{arm} could be worse by more than {accepted.said}."
    if not shown:
        return f"It could still be worse by more than {accepted.said}."
    if worse:
        return f"It is worse, but by less than {accepted.said}."
    return f"It is no more than {accepted.size} worse, the most you accept{accepted.scale}."


def margin_test_words(arm: str, size: str) -> str:
    """What the test a question's margin is read by allows, for the method of a page whose rows draw a yes/no reading by its
    own bet: ``The margin is read by its own test, which allows v2 to be as much as 15 points worse.``

    :param arm: The arm, as the page names it.
    :param size: How far behind the control that test leaves the arm at worst, in the page's form, its unit with it.
    :return: The sentence, with its closing stop.
    """
    return f"The margin is read by its own test, which allows {arm} to be as much as {size} worse."


def advice_held_words(side: _StandingSide, arm: str, *, grade: str, figure: str, bar: str, hard: bool) -> str:
    """The advice line's one caveat where it keeps the control: where the arm stands, and, where it is ahead, the bar a
    switch needs beside the evidence it holds: ``v2 is ahead, but a switch needs evidence of 3 and this is weak
    (1.4).``; ``v2 is level with it.``; ``v2 is behind it.``

    :param side: Where the arm stands (:func:`standing_side`).
    :param arm: The arm, as the page names it.
    :param grade: Its evidence's grade's word (:func:`~threetears.evals.analysis.style.evidence_grade`).
    :param figure: Its evidence, in the page's form.
    :param bar: The bar the advice switches at, in the page's form.
    :param hard: Whether the switch was declared hard to undo, so the bar is said to be that switch's.
    :return: The sentence, with its closing stop.
    """
    if side == "level":
        return f"{arm} is level with it."
    if side == "behind":
        return f"{arm} is behind it."
    which = "a switch that is hard to undo" if hard else "a switch"
    return f"{arm} is ahead, but {which} needs evidence of {bar} and this is {grade} ({figure})."


def advice_lost_words(arm: str, *, accepted: Accepted | None = None, switching: bool = False) -> str:
    """The advice line's one caveat on a row held for the trials the test setup lost
    (:func:`~threetears.evals.analysis.shown.lost_trials`): that they leave the arm's lead open, or, on a question with a
    margin, whether it is within it, which is what a switch there rests on.

    :param arm: The arm, as the page names it.
    :param accepted: The question's margin; None where it has none, and the arm leads.
    :param switching: Whether the advice is to switch, on a margin no lost trial could take the arm past.
    :return: The sentence, with its closing stop.
    """
    if switching and accepted is not None:
        return f"The trials that were not graded could not take {arm} past {accepted.said}."
    if accepted is not None:
        return f"The trials that were not graded leave open whether {arm} is within {accepted.said}."
    return f"{arm} is ahead, but the trials that were not graded leave that open."


def advice_fallen_words(bar: str, cases: int) -> str:
    """The advice line's one caveat where a switch stands on evidence that has fallen since: ``Its evidence reached the 3 a
    switch needs at 4 cases, and has fallen since.``

    :param bar: The bar the advice switches at, in the page's form.
    :param cases: The paired cases at which it was reached.
    :return: The sentence, with its closing stop.
    """
    return f"Its evidence reached the {bar} a switch needs at {cases} cases, and has fallen since."


#: The advice line's one caveat where the earlier cases and the later ones show different changes, so the control is kept.
ADVICE_CASES_DISAGREE = "The cases disagree: run it again as a new comparison."


#: What an engine comparison's first line says where a quick one's advises: what to read, which is the proof under it.
#: Its test is tuned to the count it is read at, and keeps no running evidence an advice could be read off with its
#: promise. It says what to do, never what is missing (owner, 2026-12-22: engine comparisons give no advice).
DECIDE_BY_PROOF_SENTENCE = "Decide by what is proven: this comparison is tested at a set number of cases."


#: Whose read a planning estimate is for: this campaign's next look, or a new campaign's one.
SizedFor = Literal["next_look", "new_campaign"]

#: That read, as the estimate opens with it.
_SIZED_FOR: Final[Mapping[SizedFor, str]] = MappingProxyType(
    {
        "next_look": ", at this campaign's next look",
        "new_campaign": ", in a new campaign with one look planned, as this one's are spent",
    }
)


def cases_to_decide_sentence(
    arm: str,
    control: str,
    needs: Sequence[tuple[str, bool, str]],
    *,
    paired: bool = True,
    sized_for: SizedFor | None = None,
) -> str:
    """About how many cases would decide readings a comparison leaves undecided, said as an estimate to plan by and
    with how often a run of them does: ``Planning estimate for v2 against v1: if new cases come out like these, about
    26 cases in all would decide A and B four times in five; more than 500 cases, C.`` Where the read is one of a
    campaign's looks it says which: ``Planning estimate for v2 against v1, at this campaign's next look: ...``

    :param arm: The arm, as the page names it.
    :param control: The control, as the page names it.
    :param needs: Each count, fewest first: its figure in the page's form, whether more than it is needed (the count
        an estimate stops at), and the readings it would decide, as a list reads.
    :param paired: Whether both arms ran the same cases; else each count is each arm's.
    :param sized_for: The look the count is for; None where the comparison is read after every case, so no look is.
    :return: The sentence, with its closing stop.
    """
    counted = "in all" if paired else "on each arm"
    if sized_for == "new_campaign" and paired:
        counted = "of its own"
    said = [
        f"{'more than' if beyond else 'about'} {figure} cases"
        + (f" {counted} would decide {readings} four times in five" if index == 0 else f", {readings}")
        for index, (figure, beyond, readings) in enumerate(needs)
    ]
    which = "" if sized_for is None else _SIZED_FOR[sized_for]
    return f"Planning estimate for {arm} against {control}{which}: if new cases come out like these, {'; '.join(said)}."


def estimate_sentence(side: _StandingSide, arm: str, control: str, *, cases: int, size: str) -> str:
    """The estimate's sentence: ``Over 8 paired cases, v2 is 29 points ahead of v1.``

    :param side: Where the arm stands (:func:`standing_side`).
    :param arm: The arm, as the page names it.
    :param control: The control, as the page names it.
    :param cases: The paired cases the bet read.
    :param size: The change's size in the page's form, its unit with it (``29 points``).
    :return: The sentence, with its closing stop.
    """
    return _ESTIMATE_WORDS[side].format(arm=arm, control=control, cases=cases, size=size)


def evidence_sentence(
    arm: str, side: Literal["better", "worse"], grade: str, figure: str, *, against_question: bool
) -> str:
    """The graded evidence's sentence, the grade in its one owner's word
    (:func:`~threetears.evals.analysis.style.evidence_grade`) and the e-value in the page's form: ``The evidence that
    v2 is better is moderate (3.6).``; where it points the other way from the side the question asks about, it says
    so: ``The evidence points the other way from the question: that v2 is worse is strong (132).``

    :param arm: The arm, as the page names it.
    :param side: Which side the evidence is for.
    :param grade: Its grade's word.
    :param figure: The e-value, in the page's form.
    :param against_question: Whether the question asks about the other side.
    :return: The sentence, with its closing stop.
    """
    if against_question:
        return f"The evidence points the other way from the question: that {arm} is {side} is {grade} ({figure})."
    return f"The evidence that {arm} is {side} is {grade} ({figure})."


def decided_words(cases: int, figure: str) -> str:
    """When a decision was made, said after it: ``, decided at 24 cases when the evidence reached 22``.

    :param cases: The paired cases it was decided at.
    :param figure: The evidence it had reached then, in the page's form.
    :return: The clause, opening on its comma.
    """
    return f", decided at {cases} cases when the evidence reached {figure}"


#: What a guardrail came to for an arm against the control, as a reader says it, each arm by its label. Filled by
#: :func:`guardrail_words`.
GUARDRAIL_DECISION_WORDS = worded(
    {
        "held": "held: {arm} shown no worse than {control} by more than the margin",
        "breached": "breached: {arm} shown worse than {control} by more than the margin",
        "undecided": "undecided: {arm} may be worse than {control} by more than the margin",
    },
    GuardrailDecision,
    "a guardrail decision",
)


def guardrail_words(decision: GuardrailDecision, arm: str, control: str) -> str:
    """A guardrail's decision in words, each arm by its label: ``held: v2 shown no worse than v1 by more than the
    margin``."""
    return GUARDRAIL_DECISION_WORDS[decision].format(arm=arm, control=control)


#: How a stored reason names the two sides of a guardrail, each said by its label where a page names them.
_STORED_SIDE = re.compile(r"\bthe (arm|control)\b")


def guardrail_reason_words(check: GuardrailCheck, *, arm: str, control: str) -> str:
    """Why a guardrail is undecided, as the bundle stores it, each arm by its label.

    :param check: The guardrail.
    :param arm: The arm checked, by its label.
    :param control: The control, by its label.
    :return: The reason, with no closing stop.
    """
    named = {"arm": arm, "control": control}
    return _STORED_SIDE.sub(lambda side: named[side[1]], reason_words(check.undecided_reason) or "")


def guardrail_count_words(
    check: GuardrailCheck, *, arm: str, control: str, case_name: Callable[[str], str], forms: FixedForms
) -> str:
    """What a guardrail that must never get worse came to, in words for beside its decision: ``worse on 3 of 60 cases,
    double-charge among them``. After it, what a reader must know of the count: how often each arm was tried where that
    differs, and that luck alone could make the breach where the control fell short itself.

    :param check: The guardrail, decided on a count (:attr:`~threetears.evals.kernel.surface.GuardrailCheck.count`).
    :param arm: The arm checked, by its label.
    :param control: The control, by its label.
    :param case_name: Names a case as the page does.
    :param forms: The page's forms, which hand out its figures.
    :return: The words, with no closing stop.
    :raises ValueError: The guardrail was not decided on a count.
    """
    count = check.count
    if count is None:
        raise ValueError(f"the guardrail {check.name!r} was decided on its interval, not on a count of cases")
    said = []
    if check.decision == "held" and count.could_be_worse is not None:
        said.append(
            f"worse on none of {forms.count(count.cases).text} cases, though up to "
            f"{forms.bound_share(count.could_be_worse).text} of cases like these could still be"
        )
    elif count.worse_case is not None:
        among = "" if count.worse == 1 else " among them"
        said.append(
            f"worse on {forms.count(count.worse).text} of {forms.count(count.cases).text} cases, "
            f"{case_name(count.worse_case)}{among}"
        )
    else:
        reason = guardrail_reason_words(check, arm=arm, control=control)
        if count.in_doubt_case is None:
            return f"worse on no case read, but {reason}"
        several = "" if count.in_doubt == 1 else "s"
        among = " among them" if several else ""
        return (
            f"worse on {forms.count(count.in_doubt).text} case{several} read, {case_name(count.in_doubt_case)}{among}, "
            f"which the trials not read could undo: {reason}"
        )
    if count.tries is not None:
        ours, theirs = count.tries
        times = "time" if theirs == 1 else "times"
        said.append(f"{arm} was tried {forms.count(theirs).text} {times} and {control} {forms.count(ours).text}")
    if count.worse:
        short = count.control_short
        cases = "" if short is None else f"{forms.count(short).text} case{'' if short == 1 else 's'}"
        why = "its score has no declared best" if short is None else f"{control} itself fell short on {cases}"
        if short != 0:
            said.append(f"{why}, so luck alone could breach this: give it an allowance")
    return "; ".join(said)


#: What a bar came to on one arm, as a reader says it.
BAR_DECISION_WORDS = worded(
    {
        "cleared": "cleared: the interval lies wholly on the good side of the bar, less its margin",
        "missed": "missed: the interval lies wholly on the bad side of the bar, less its margin",
        "undecided": "undecided: the interval straddles the bar, so not shown cleared",
        "no_interval": "no interval: fewer than two trials, so not read",
        "no_data": "no data: no trial of the measure",
    },
    BarDecision,
    "a bar decision",
)


#: What a bar came to where its interval clears it and failed trials it leaves out keep it from being called cleared.
BAR_UNCALLED_WORDS: Final = "undecided: the interval clears the bar only over the trials that were read"


def reading_name(name: str) -> str:
    """A judged dimension or measure key as a reader reads it: a reserved judge axis by its plain name."""
    return ENGINE_WORDS.get(name, name)


def reading_heading(
    surface: DecisionSurface, name: str, reading: str = "measure", *, declared: str | None = None
) -> str:
    """A reading as the page heads it, in a column, a row or a chart's title.

    A goal check by its name on its aspect, declared else what it tests (``Refund amount check``),
    never its expression, which the page's glossary defines the name by
    (:func:`~threetears.evals.analysis.style.measure_name`); how
    each trial ended (a ``trial`` reading) as :data:`PASS_RATE`; any other reading by the
    surface's heading, a reserved judge axis by its plain name (:func:`reading_name`).

    :param surface: The decision surface the reading is on.
    :param name: The measure's key, or a judged dimension's name.
    :param reading: ``judged`` for a judged dimension, ``trial`` for the overall pass rate; anything else reads a
        measure.
    :param declared: A goal check's declared display name (``AnalysisContextBundle.check_name``), printed in place of
        its expression; None for none declared.
    :return: The heading.
    """
    if reading == "trial":
        return PASS_RATE
    if reading != "judged" and goal_check_of(name) is not None:
        return measure_name(name, declared=declared)
    if reading == "judged":
        return judged_heading(name, declared)
    return reading_name(surface.measure_heading(name, reading))


def decided_readings(bundle: AnalysisContextBundle) -> tuple[str, ...]:
    """The readings an aspect's question is decided on where they are fewer than its evidence holds, as its page heads
    them: a quick question's one reading, or those its design declared.

    :param bundle: The aspect's evidence.
    :return: The headings; empty where the pass rate or every reading decides, or nothing does.
    """
    surface = bundle_decision_surface(bundle)
    for family in bundle.multiple_comparisons.families:
        if (measure := family.primary) is not None:
            # A grader's own measure, whatever its name: one called as the pass rate's reading is keyed is no pass rate.
            return (reading_heading(surface, measure, declared=bundle.check_name(measure)),)
        if family.decided_by == "declared" and family.primary_readings:
            return tuple(primary_heading(bundle, surface, reading) for reading in family.primary_readings)
    return ()


#: The most readings a lead names as those its question is decided on; with more it says how many.
_NAMED_DECIDING = 2


def decided_instead(bundle: AnalysisContextBundle) -> str | None:
    """What an aspect's question is decided on, said beside a reading that is a lead there.

    :param bundle: The aspect's evidence.
    :return: ``the question is decided on Right score``; None where no reading is named (:func:`decided_readings`).
    """
    if not (named := decided_readings(bundle)):
        return None
    by = listed(named) if len(named) <= _NAMED_DECIDING else f"{len(named)} other readings"
    return f"the question is decided on {by}"


def primary_heading(bundle: AnalysisContextBundle, surface: DecisionSurface, reading: str) -> str:
    """A primary reading, as the design names it, as the page heads it (:func:`reading_heading`): the pass rate, a goal
    check by its name, a judged dimension or a measure by its own.

    :param bundle: The aspect's evidence.
    :param surface: Its decision surface.
    :param reading: The reading, as the design names it.
    :return: The heading.
    """
    if reading == PASS_RATE_READING:
        return reading_heading(surface, TRIAL_PASS_NAME, "trial")
    if any(judged.name == reading for judged in bundle.judged_measures):
        return reading_heading(surface, reading, "judged", declared=bundle.judged_label(reading))
    measure = reading if reading in bundle.measure_catalog else goal_check_measure(reading)
    return reading_heading(surface, measure, declared=bundle.check_name(measure))


#: The overall pass rate as every surface names it: a name, capitalised as every other reading's is.
PASS_RATE = "Pass rate"


def judged_heading(name: str, declared: str | None = None) -> str:
    """A judged reading as every surface names it: its declared name where the bundle declares one (a claim
    reading's, ``False claims per answer (rules.claims, judged)``), else its name as
    :func:`~threetears.evals.analysis.style.measure_name` spells it, marked judged (``reply stays on topic (judged)``,
    ``outcome (judged)``), never its stored id.

    :param name: The dimension or reading, as its key names it.
    :param declared: Its declared name (``AnalysisContextBundle.judged_label``), or None.
    :return: The name.
    """
    said = judged_name(name, declared)
    return f"{said[:-1]}, judged)" if said.endswith(")") else f"{said} (judged)"


def _judged_label(heading: str) -> str:
    """A judged dimension's heading as a table prints it in a row or a header: the heading :func:`judged_heading`
    writes (a score's scale or a ruler's words after it where the table adds them), starting with a capital, as every
    measure's label does where it is a label rather than words in a sentence
    (:func:`~threetears.evals.analysis.report.parts.charting.measure_words`), so a judged row reads in the register of
    the measure rows around it (``Reply polite (judged)`` beside ``Lost-call rate``) and a table names a dimension as
    the page's charts do. The printed text only: a table's cell keeps the heading as its value, which a program reads.

    :param heading: The judged dimension's heading.
    :return: The label.
    """
    return label_case(heading)


def label_case(text: str) -> str:
    """Words as a label prints them, where they are a label rather than words in a sentence (a header, a chart's title,
    a series, a table's row): the first letter a capital, the rest as written (``GPT tone`` stays ``GPT tone``, where
    ``str.capitalize`` would print ``Gpt tone``). The one owner of a label's capital: :func:`_judged_label`,
    :func:`heading_case` and :func:`~threetears.evals.analysis.report.parts.charting.measure_words` all take it.

    :param text: The words.
    :return: The label.
    """
    return text[:1].upper() + text[1:]


#: A heading's first word where it is a plain word, which a heading capitalizes, followed by more words; a heading of
#: one token (``tpl-support``, ``extract_invoice_fields``) or one led by an identifier (``queue_v5 traffic``) is a name.
_PLAIN_LEAD = re.compile(r"[a-z]+(?:['-][a-z]+)*\s+\S")


def heading_case(heading: str) -> str:
    """A heading as a label prints it (:func:`label_case`) where it opens on a plain word and runs on in words
    (``tone judgement on GPT replies`` reads ``Tone judgement on GPT replies``, #1127); a heading that is
    one token, or opens on an identifier, is a name and keeps its case as written.

    :param heading: The heading, as declared.
    :return: The heading.
    """
    return label_case(heading) if _PLAIN_LEAD.match(heading) else heading


#: A judged dimension's heading as :func:`judged_heading` writes it, a score's scale or a ruler's words after its mark
#: where a table adds them (``outcome (judged, 1–5)``).
_JUDGED_HEADING = re.compile(r".+ \(judged(?:, [^()]+)?\)")


#: The reading a table by stratum opens each arm with: how many cases and trials each column rests on. A program reads
#: the row by it (``reading == "cases"``); a page prints it as the label it is (:func:`table_label`).
CASES_READING = "cases"


def table_label(text: str) -> str:
    """A table cell's words as a page prints them (the one rule every serializer's table applies, at render time): a
    judged dimension's heading (:func:`_judged_label`), and the cases reading a table by stratum opens each arm with
    (:data:`CASES_READING`), starting with a capital, so each reads as the measure rows around it do; any other words
    as written. The cell keeps its words as its value, which a program reads and looks a row up by.

    :param text: The cell's words.
    :return: The words printed.
    """
    if text == CASES_READING:
        return label_case(text)
    return _judged_label(text) if _JUDGED_HEADING.fullmatch(text) else text


def given_name(identifier: str, declared: str | None = None) -> str:
    """What a host may name (an aspect, a stratum, a task) as every surface prints it, the one rule for each: its
    declared display name, else its id with its underscores and dots as spaces (``edge case``). The printed name only:
    a program reads each by its id.

    :param identifier: The id.
    :param declared: Its declared display name, or None for none.
    :return: The name.
    """
    return declared or humanize("dimension", identifier)


def stratum_name(stratum: str, declared: str | None = None) -> str:
    """A stratum as every surface prints it (:func:`given_name`). Where other strata sit beside it, two that would
    print alike each print as their id (:func:`stratum_names`).

    :param stratum: The stratum's id.
    :param declared: Its declared display name, or None for none.
    :return: The name.
    """
    return given_name(stratum, declared)


def aspect_stratum_key(aspect: str, stratum: str) -> str:
    """The key a stratum held on more than one aspect, named differently there, is named by on its aspect: the stem its
    figure keys take there (``aspects.<aspect>.strata.<id>``). A stratum every aspect names alike is named by its id.

    :param aspect: The aspect's id.
    :param stratum: The stratum's id.
    :return: The key.
    """
    return f"aspects.{aspect}.strata.{stratum}"


def stratum_names(strata: Iterable[str], declared: Mapping[str, str | None] | None = None) -> dict[str, str]:
    """Each stratum's printed name (:func:`stratum_name`), by id, in the order given, where no two strata print alike:
    two ids whose names would read the same (``off_lane`` and ``off.lane`` both ``off lane``) each print as the id
    itself, so a reader never sees one stratum where the cases declare two.

    :param strata: The strata's ids.
    :param declared: Each stratum's declared display name, by id, where it declares one.
    :return: Each id's printed name.
    """
    named = {stratum: stratum_name(stratum, (declared or {}).get(stratum)) for stratum in dict.fromkeys(strata)}
    counts: dict[str, int] = {}
    for name in named.values():
        counts[name] = counts.get(name, 0) + 1
    return {stratum: name if counts[name] == 1 else stratum for stratum, name in named.items()}


#: The verb a counted reading's figure takes in a sentence, by its name as the page heads it: only the pass rate's
#: trials "passed" (the glossary's "passed"); a classifier's accuracy counts the trials it was right on.
_READING_VERBS: dict[str, str] = {PASS_RATE: "passed", "Accuracy": "was right"}

#: The verb any other counted reading takes: a pass/fail check's or score's trials it was met on. Neutral, and no
#: glossary term: "held" is a guardrail's decision (held or breached), so a lead's figure never borrows it.
_MET = "was met"


def reading_verb(heading: str) -> str:
    """The verb a counted reading's figure takes in a sentence (:data:`_READING_VERBS`), never "passed" for a reading
    that is not the pass rate.

    :param heading: The reading, as the page heads it.
    :return: The verb.
    """
    return _READING_VERBS.get(heading, _MET)


def one_figure_each(measures: Iterable[str], *, read: Iterable[str] = ()) -> list[str]:
    """``measures`` with each figure listed once: a classifier's per-trial label match is its accuracy, so where the
    accuracy is read the match is not listed under a second name.

    :param measures: Measure keys, in order.
    :param read: Every measure the page reads elsewhere, whose accuracy names the match where ``measures`` lacks it.
    :return: The keys, in order, the match left out where the accuracy is read.
    """
    held = list(measures)
    if ACCURACY_MEASURE not in held and ACCURACY_MEASURE not in set(read):
        return held
    return [key for key in held if key != MATCH_MEASURE]


def positions(numbers: list[int]) -> str:
    """Finding positions as a reader counts them: from one, each named ``F<n>``."""
    return ", ".join(f"F{position + 1}" for position in numbers)


#: The control's letter tag, which no candidate wears.
_CONTROL_TAG = "P"


def arm_tags(variant_keys: Sequence[str], control: str | None) -> dict[str, str]:
    """Each arm's letter tag (GENERATOR.md §6.1): ``P`` for the control, then ``A``, ``B``, ``C``… for the others in
    the order given (``AA`` after ``Z``), skipping ``P``, which is the control's alone, so every chart of one page tags
    an arm alike and colours it by its tag.

    :param variant_keys: The arms, in the page's order.
    :param control: The control's variant key; None where there is none.
    :return: Variant key -> tag, for every arm given.
    """
    tags: dict[str, str] = {}
    place = 0
    for key in variant_keys:
        if key == control:
            tags[key] = _CONTROL_TAG
            continue
        tag = _CONTROL_TAG
        while tag == _CONTROL_TAG:
            place += 1
            tag, number = "", place
            while number:
                number, letter = divmod(number - 1, 26)
                tag = chr(ord("A") + letter) + tag
        tags[key] = tag
    return tags


def campaign_arm_tags(
    bundles: Iterable[AnalysisContextBundle],
    control: str | None,
    *,
    arms: Iterable[str] = (),
    also: Iterable[str] = (),
    label_of: Callable[[str], str] | None = None,
) -> dict[str, str]:
    """Each arm's letter tag across a campaign's pages (:func:`arm_tags`), in the one order every page tags arms in:
    the campaign's own arms as it declares them (``arms``), then the other variants its aspects index, aspect by
    aspect, then any its scoreboards list besides, then ``also``'s. It is the order a campaign's report input lists
    its arms in (``report_input_build``), so the code page, every aspect's page and the report document's page tag
    and colour one arm alike (the review's P40); an arm one aspect lacks shifts no other arm's tag.

    :param bundles: Each aspect's bundle, in the campaign's order.
    :param control: The campaign's control's variant key; None where there is none.
    :param arms: The campaign's arms' variant keys, in its declared order; none for a page with no campaign.
    :param also: Arms to tag after the others, where they are not among them.
    :param label_of: Each variant key's arm, where several keys name one arm (the campaign bundle's ``label_of``), so
        keys of one arm share its tag; None where each key is its own arm.
    :return: Variant key -> tag.
    """
    held = list(bundles)
    listed = dict.fromkeys(
        [
            *arms,
            *(entry.variant_key for bundle in held for entry in bundle.variant_index),
            *(board.variant_key for bundle in held for board in bundle.scoreboard),
            *also,
        ]
    )
    named = label_of or (lambda key: key)
    first: dict[str, str] = {}
    for key in listed:
        first.setdefault(named(key), key)
    tagged = arm_tags(list(first.values()), first.get(named(control)) if control is not None else None)
    return {key: tagged[first[named(key)]] for key in listed}


# --- an arm's reader name: what a page prints for a computed name that holds a cut level or a placeholder ---------
#
# A computed arm name is spelled from its levels (:func:`~threetears.evals.analysis.arms.arm_names`), and that spelling
# is frozen with the evidence: a derived arm's label, the bundle's arms and the census order read it, so it never
# changes. What a reader is shown is decided here, at render time only (owner ruling, 2026-11-07): a level too long
# to print whole is never shown cut, and the engine's placeholders never show at all. A level the arm did not set and
# one it set to nothing are two facts, told apart by :mod:`~threetears.evals.analysis.report.level_words`: an arm that left
# its directives alone is not one with no directives.

#: What tells two arms that would read alike apart in a computed name: a digest (``(arm 0123456789ab)``, or the bare
#: ``(0123456789ab)`` a page adds) or a taken label's number (``(2)``). A lettered name needs neither.
_TELL_APART = re.compile(r"^(?P<name>.*?)(?P<apart> \((?:arm )?[0-9a-f]{12,64}\)| \(\d+\))?$")

#: How a text lever set to nothing reads in a name; any other lever so set reads its name, then ``empty``.
EMPTY_LEVEL = "no {lever}"


def _placeholder_part(lever: str, display: str, *, text: bool) -> str | None:
    """A level with no text of its own as a name's part: ``directives not changed`` for one the arm did not set, ``no
    system prompt`` for a text it set to nothing; None for any other level."""
    if is_unset(display):
        return f"{lever} {NOT_CHANGED}"
    if is_empty(display):
        return EMPTY_LEVEL.format(lever=lever) if text else f"{lever} {EMPTY}"
    return None


def _whole(display: str) -> str:
    return " ".join(display.split())


def cut_level(display: str) -> bool:
    """Whether a level cannot be printed whole in a name: past the cut, or cut already by its host.

    :param display: The level, as it is displayed.
    :return: Whether a name says it by its lever alone.
    """
    shown = _whole(display)
    return len(shown) > LABEL_LEVEL_CHARS or shown.endswith(ELISION)


def joined_change(cut: Sequence[str], whole: Sequence[str]) -> str:
    """What an arm changed, as its name: ``changed directives and goals, temperature 0.7``.

    :param cut: The levers whose levels are too long to print, by reader name; one named twice is one change.
    :param whole: Each other level, its lever's name before it.
    :return: The name, opening in lower case.
    """
    *first, last = list(dict.fromkeys(cut)) or [""]
    changed = f"changed {', '.join(first)} and {last}" if first else f"changed {last}" if last else ""
    return ", ".join(part for part in (changed, *dict.fromkeys(whole)) if part)


def text_levers(levels: Iterable[Mapping[str, object]]) -> frozenset[str]:
    """The levers that hold text among some arms' levels: one some arm carries at a level that reads as words (a
    prompt, instructions), never a number or a single token. Only such a lever set to nothing reads ``no <lever>``.

    :param levels: Each arm's levels, lever to display.
    :return: The text levers.
    """
    return frozenset(
        axis
        for held in levels
        for axis, display in held.items()
        if isinstance(display, str) and not is_unset(display) and not is_empty(display) and " " in _whole(display)
    )


def _read_part(
    part: str, levels: Mapping[str, object], text: Collection[str], declared: Mapping[str, str] | None
) -> tuple[str, bool] | None:
    """One part of a computed name as a reader reads it, and whether it was a cut: a cut level as its lever alone, a
    placeholder in words (:func:`_placeholder_part`), each lever by its stored reader name (``declared``); None for a part no level of
    ``levels`` spells, and for one several levels spell (two long settings cut to one text): which lever it names
    cannot be told, so it keeps its level's text rather than take one lever's name."""
    matched: list[tuple[str, str]] = []
    for axis, display in levels.items():
        if not isinstance(display, str):
            continue
        shown = _whole(display)
        reader = lever_reader_name(axis, declared)
        spelled = {elide_level(shown), f"{reader} {elide_level(shown)}"}
        if part in spelled or part[:1].lower() + part[1:] in spelled:
            matched.append((axis, shown))
    if len(matched) != 1:
        return None
    ((axis, shown),) = matched
    reader = lever_reader_name(axis, declared)
    if cut_level(shown):
        return reader, True
    said = _placeholder_part(reader, shown, text=axis in text)
    return (said, False) if said is not None else None


def _spelled_reader_name(
    name: str,
    spelling: ArmSpelling,
    levels: Mapping[str, object],
    *,
    text: Collection[str],
    declared: Mapping[str, str] | None = None,
    knobs: Mapping[str, str] = MappingProxyType({}),
) -> str:
    """What a page prints for a derived arm code spelled from several levers, read from its spelling lever by lever,
    never from its printed name's text: :func:`reader_arm_name`'s rule, each part matched by position. A level too long
    to print whole is said as what changed, its lever's name alone (:func:`joined_change`), and then the suffix that told the arm from another spelled alike goes
    (:func:`told_apart` tells such arms apart by their tags); a placeholder reads in words (:func:`_placeholder_part`).
    Where no level reads otherwise, ``name`` is printed as it is.

    :param name: The name the page would print (:func:`printed_arm_labels`).
    :param spelling: How code spelled the arm (:attr:`~threetears.evals.analysis.campaign_bundle.CampaignBundle.
        arm_spellings`).
    :param levels: The arm's levels, whole, by lever id.
    :param text: The campaign's text levers.
    :param declared: Each lever's stored reader name, by id (:func:`~threetears.evals.analysis.style.lever_reader_name`).
    :param knobs: For each resolved setting, the one written into it; the two are one change.
    :return: The name a reader is shown.
    """
    parts: list[str] = []
    cut: list[str] = []
    moved = False
    for lever, level in zip(spelling.levers, spelling.levels, strict=True):
        if knobs.get(lever) in spelling.levers:
            # What a setting resolved into is that setting's change, which the name says.
            moved = True
            continue
        reader = lever_reader_name(lever, declared)
        display = levels.get(lever)
        shown = _whole(display) if isinstance(display, str) else None
        if cut_level(shown if shown is not None else level) or ELISION in level:
            cut.append(reader)
            moved = True
        elif shown is not None and (said := _placeholder_part(reader, shown, text=lever in text)) is not None:
            parts.append(said)
            moved = True
        else:
            parts.append(f"{reader} {level}")
    if not moved:
        return name
    words = joined_change(cut, parts)
    # A computed name opens upper case, as every page prints it (``arm_display_name``).
    words = words[:1].upper() + words[1:]
    return words if cut else words + spelling.suffix()


def reader_arm_name(
    name: str, levels: Mapping[str, object], *, text: Collection[str], declared: Mapping[str, str] | None = None
) -> str:
    """What a page prints for an arm whose name code computed from its levels, at render time only.

    A level too long to print whole (past :data:`~threetears.evals.analysis.arms.LABEL_LEVEL_CHARS`, or cut by its
    host) is said as what changed, ``Changed extractor instructions``, never as a cut of itself; the digest or number a
    frozen name carried to tell it from another arm cut alike goes, and :func:`told_apart` tells such arms apart by
    their tags. A level the arm did not set reads ``<lever> not changed``, and one of a text lever (:func:`text_levers`)
    it set to nothing ``no <lever>``; neither placeholder is shown. Any other name, and a name a person gave, is printed
    as it is.

    :param name: The name as the page would print it (a frozen label through
        :func:`~threetears.evals.analysis.style.arm_display_name`).
    :param levels: The levels the name may be spelled from, lever to display.
    :param text: The campaign's text levers.
    :param declared: Each lever's stored reader name, by id (:func:`~threetears.evals.analysis.style.lever_reader_name`).
    :return: The name a reader is shown.
    """
    held = _TELL_APART.fullmatch(name)
    base, apart = (held["name"], held["apart"] or "") if held is not None else (name, "")
    # The name read whole first: a single level may itself hold the separator (a prompt's text).
    parts = [base] if _read_part(base, levels, text, declared) is not None else base.split(", ")
    read = [_read_part(part, levels, text, declared) for part in parts]
    if all(one is None for one in read):
        return name
    cut = [one[0] for one in read if one is not None and one[1]]
    words = joined_change(
        cut,
        [one[0] if one is not None else part for part, one in zip(parts, read, strict=True) if not (one and one[1])],
    )
    # A name opening on a lever's reader name opens upper case, as every computed name does (``arm_display_name``).
    if name[:1].isupper() or (read[0] is not None and read[0][1]):
        words = words[:1].upper() + words[1:]
    return words if cut else words + apart


#: How a name several arms would print alike is told apart: by the arm's tag, as a figure key writes it.
TOLD_APART = "{name} ({tag})"


def told_apart(names: Mapping[str, str], tags: Mapping[str, str], read: Collection[str]) -> dict[str, str]:
    """Names with every one of ``read`` that another arm also prints told apart by its tag (:data:`TOLD_APART`,
    ``Changed extractor instructions (B)``), the tag the page prints that arm by; keys of one arm share a tag, and are one arm.

    :param names: Each arm's name, by key (a variant key, or a report input's arm id).
    :param tags: Each arm's tag on the page, by the same key.
    :param read: The keys whose names :func:`reader_arm_name` rewrote; only they are told apart, the rest as they are.
    :return: The names.
    """
    worn: dict[str, set[str | None]] = {}
    for key, name in names.items():
        worn.setdefault(name, set()).add(tags.get(key))
    return {
        key: TOLD_APART.format(name=name, tag=tags[key])
        if key in read and key in tags and len(worn[name]) > 1
        else name
        for key, name in names.items()
    }


def reader_arm_labels(bundle: CampaignBundle, tags: Mapping[str, str]) -> dict[str, str]:
    """The name a code-written surface prints for each arm of a campaign: :func:`printed_arm_labels`, each computed name
    read by :func:`reader_arm_name`, and told apart by its tag among ``tags`` where two arms then read alike
    (:func:`told_apart`). Render time only: the labels the bundle froze, its fingerprint and the order it lays arms out
    in are read under the frozen spelling, and a report input's arm names stay :func:`printed_arm_labels`' (a
    snapshot's id is its content's digest).

    :param bundle: The campaign's evidence.
    :param tags: Each arm's tag on the surface, by variant key: the code page's (:func:`campaign_arm_tags`), or the
        document page's (:func:`input_arm_tags`) for a surface that prints the document's words beside code's.
    :return: Variant key -> the name a reader is shown.
    """
    printed = printed_arm_labels(bundle)
    given = {key for arm in bundle.declaration.arms for key in bundle.arm_keys(arm)}
    entries = {entry.variant_key: entry for aspect in bundle.aspects for entry in aspect.variant_index}
    distinguishing = distinguishing_axes(list(entries.values()))
    text = text_levers({axis: level.display for axis, level in applicable_levers(entry)} for entry in entries.values())
    spellings = {
        key: spelling
        for arm in bundle.arms
        if (spelling := bundle.arm_spellings.get(arm.variant_key)) is not None
        for key in bundle.arm_keys(arm)
    }
    knobs = {lever: facts.knob for lever, facts in bundle.lever_facts.items() if facts.knob is not None}
    names = dict(printed)
    for key, name in printed.items():
        if key not in given and key in entries:
            levels = {level.axis_id: level.display for level in naming_levels(entries[key], distinguishing)}
            names[key] = (
                _spelled_reader_name(name, spellings[key], levels, text=text, declared=bundle.lever_names, knobs=knobs)
                if key in spellings
                else reader_arm_name(name, levels, text=text, declared=bundle.lever_names)
            )
    return told_apart(names, tags, {key for key in names if names[key] != printed[key]})


def input_arm_tags(bundle: CampaignBundle) -> dict[str, str]:
    """Each arm's tag as the campaign's report document page tags it, by every variant key that names it: over the
    arms in its report input's order (the campaign's arms, then the other variants its aspects index, one per label;
    :func:`~threetears.evals.analysis.report_input_build.report_input`), the control ``P``. It is
    :func:`campaign_arm_tags` over the campaign's declared arms, the call the code page tags by, so every page of a
    campaign tags an arm alike. Read off the bundle, so a surface that prints the document's words beside code's (the
    campaign listing) tags an arm as the document does.

    :param bundle: The campaign's evidence.
    :return: Variant key -> tag.
    """
    control = bundle.control()
    return campaign_arm_tags(
        bundle.aspects,
        control.variant_key if control is not None else None,
        arms=[arm.variant_key for arm in bundle.arms],
        label_of=bundle.label_of,
    )


def reader_arms(bundle: CampaignBundle, tags: Mapping[str, str]) -> list[CampaignArm]:
    """The bundle's arms, each a person did not name carrying the name its page prints
    (:func:`reader_arm_labels`) where that differs from its frozen label, else its label with each lever named as
    every page names it: for a title or a listing's few words, never stored. The bundle's own arms, and everything they
    fingerprint, are not touched.

    :param bundle: The campaign's evidence.
    :param tags: Each arm's letter tag on the page, by variant key.
    :return: The arms, in the bundle's order.
    """
    printed, reader, named = printed_arm_labels(bundle), reader_arm_labels(bundle, tags), named_arm_labels(bundle)
    arms = []
    for arm in bundle.arms:
        key = arm.variant_key
        if reader.get(key, printed.get(key)) != printed.get(key):
            arms.append(arm.model_copy(update={"label": reader[key]}))
        elif (label := named[key][0] if key in named else arm.label) != arm.label:
            # A label code spelled from levers, each lever by the name every page calls it.
            arms.append(arm.model_copy(update={"label": label}))
        else:
            arms.append(arm)
    return arms


def counted(n: int, of: int, what: str) -> str:
    """``n of m <what>``: a count, never a rate."""
    return f"{n} of {of} {what}"


__all__ = [
    "BAR_DECISION_WORDS",
    "BAR_UNCALLED_WORDS",
    "DECIDE_BY_PROOF_SENTENCE",
    "disclosure_at_each_look",
    "ADVICE_CASES_DISAGREE",
    "advice_fallen_words",
    "advice_held_words",
    "advice_lost_words",
    "advice_margin_words",
    "Accepted",
    "advice_words",
    "advice_worst_words",
    "decided_instead",
    "decided_words",
    "PROOF_PENDING",
    "proof_bar_words",
    "evidence_sentence",
    "estimate_sentence",
    "standing_words",
    "standing_side",
    "CASES_READING",
    "COMPARISON_VERDICT_WORDS",
    "CONFIDENCE_WORDS",
    "ENGINE_WORDS",
    "FIRST_SCREEN_BANNED",
    "GUARDRAIL_DECISION_WORDS",
    "LOWER_IS_BETTER",
    "arm_tags",
    "campaign_arm_tags",
    "SizedFor",
    "cases_to_decide_sentence",
    "TOLD_APART",
    "input_arm_tags",
    "reader_arm_labels",
    "reader_arms",
    "told_apart",
    "reader_arm_name",
    "text_levers",
    "comparison_words",
    "counted",
    "guardrail_words",
    "positions",
    "PASS_RATE",
    "aspect_stratum_key",
    "given_name",
    "judged_heading",
    "label_case",
    "table_label",
    "stratum_name",
    "stratum_names",
    "one_figure_each",
    "reading_heading",
    "reading_verb",
    "reading_name",
    "reason_words",
    "written_reason",
    "worded",
]
