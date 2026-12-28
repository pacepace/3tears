"""The caveats a report's call carries, as page one says them: worded, those of one cause in one line, and ranked.

**Every caveat the document lands is here**, in its confidence or beside a claim: a scoped caveat may land on a claim
alone, and one that could reverse the call is no less able to there. One the writer gave no condition for reads the
condition code holds for its kind.

**The order is code's.** The document lists its caveats in any order; the page reads them by what each could do to the
call, so a reader who stops after two has read the two that matter:

1. *It could reverse the call.* It questions what a figure page one compares means: a gate a compared or recommended arm
   clears only on its line or on a point estimate, then a judge no person has checked, where a compared measure is
   judged, then a second change on an arm compared. An ``analyst:`` caveat is here where a claim it is named beside rests
   on a compared arm and measure: the analyst left it open on the evidence that decides.
2. *It touches the deciding evidence* and questions no figure: choices made after the results were in, then runs that
   fell short, nothing declared. An ``analyst:`` caveat no claim names is here, since its writer ties it to the whole
   call.
3. *The rest*: it bears only on an arm or a measure page one does not compare, or its reach is the method.
4. *Checked*: code proved it does not move the call.

Within a kind, one on the measure listed first comes before one on the second, then the document's order holds. What a
code caveat touches is read off the input (:func:`~threetears.evals.analysis.report.call.caveat_touches`), so no
campaign, arm or setting is named here.

**One cause is one line.** Choices made late read as one sentence naming each in plain words, with its aspects where the
input says which; runs that lost measurements are counted, on the arms they ran; settings that changed together on the same arms read as one tangle; and everything that touches only
arms the comparison leaves out reads under those arms' name. Each caveat keeps its own condition, a condition two share
said once. A checked caveat never joins an open one.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME
from threetears.evals.analysis.caveats import late_id, late_on
from threetears.evals.analysis.report.call import (
    Caveat,
    CaveatTouch,
    ImpliedCaveat,
    caveat_touches,
    every_caveat,
    late_subject,
    unsettled_arms,
)
from threetears.evals.analysis.report.doc_page.compare import compared_with
from threetears.evals.analysis.report.doc_page.model import DocCaveatLine
from threetears.evals.analysis.report.doc_page.words import (
    CAVEAT_LABELS,
    CODE_CONDITIONS,
    CONDITIONS_JOIN,
    DIFFERED,
    DIFFERED_WHY,
    LATE_CHOICES,
    LATE_SENTENCE,
    MANY_ARMS,
    OBSERVED_NAMES,
    ONLY_ON,
    REMARKS_JOIN,
    SHORT_RUNS,
    SMALL_COUNTS,
    TANGLED,
    TANGLED_ALONE,
    TANGLED_NOWHERE,
)
from threetears.evals.analysis.report.keys.names import NamedKind, arms_shown
from threetears.evals.analysis.report.parts.look import PageLook
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.report_input import LateCriterion, ReportInput
from threetears.evals.analysis.style import humanize, lever_reader_name
from threetears.evals.kernel.analysis_measures import observed_name
from threetears.evals.kernel.report_doc import ReportDoc, is_analyst_caveat

__all__ = [
    "RankedCaveat",
    "caveat_label",
    "caveat_line",
    "code_condition",
    "condition_clause",
    "page_order",
    "reads_as_condition",
    "says_nothing",
]

#: The caveat kinds whose id names something by a reader name, and which kind of name it is.
_READER_NAMED: Mapping[str, NamedKind] = {
    "unsettled": "aspect",
    "pass_check_unread": "aspect",
    "point_estimate": "criterion",
    "borderline": "criterion",
}

#: The ranks, first read first (this module's order).
_REVERSES, _DECIDES, _REST, _CHECKED = range(4)

#: How many caveats page one says in full, and only those that could reverse the call; the first that touches the
#: deciding evidence stands in where none could.
_LEADS = 2

#: What a writer may open a condition on, which the page's own words say already.
_CONDITION_OPENING = re.compile(r"^(?:material\s+)?(?:only\s+)?if\b,?\s*", re.IGNORECASE)

#: How a text opens that finishes no "if": it says what the caveat bears on ("only for the lean", "material to any
#: call"), or states a fact in a sentence of its own ("Every gate but latency is judged").
_REMARK_OPENING = re.compile(
    r"^(?:(?i:material\b|only\s+(?:at|for|in|on|to|when|where|with)\b|when(?:ever)?\b|where(?:ver)?\b|(?:the\s+)?high\s+applies\b)"
    r"|(?:All|Each|Every|No|None|Nothing)\b)"
)

#: The words a clause opens on in lower case, since the page writes what stands before them.
_CLAUSE_OPENERS = frozenset(("A", "An", "Another", "Any", "It", "One", "Our", "People", "Some", "That", "The", "This"))


@dataclass(frozen=True)
class RankedCaveat:
    """One caveat, or several of one cause, before its words are written out.

    :ivar rank: How much it could do to the call, 0 first.
    :ivar ids: Its caveats, by id, in the document's order.
    :ivar only: The arms outside the comparison it is all about, by id; empty where it touches the call or every arm.
    """

    rank: int
    ids: tuple[str, ...]
    only: tuple[str, ...] = ()

    @property
    def could_reverse(self) -> bool:
        """Whether it could reverse the call, so a fold that holds it never calls it a smaller one."""
        return self.rank == _REVERSES


@dataclass
class _Group:
    rank: int
    kind: int
    measure: int
    place: int
    only: tuple[str, ...]
    ids: list[str] = field(default_factory=list)


#: Within a rank, the kinds read before the others: a reading on its line, then who scored it or what was chosen late.
_KIND_ORDER: Mapping[str, int] = {
    "borderline": 0,
    "point_estimate": 0,
    "unsettled": 0,
    "judge_uncalibrated": 1,
    "judge_unstated": 1,
    "judge_partly_uncalibrated": 1,
    "late": 1,
}


def condition_clause(text: str) -> str:
    """A caveat's condition as the clause that finishes ``which matters if``: with no opening ``if``, ``only if`` or
    ``material if`` and no full stop, which the page's sentence writes. A text that finishes none
    (:func:`reads_as_condition`) is as it stands, with no full stop.

    :param text: The condition, its figure keys written out.
    :return: The clause.
    """
    clause = " ".join(text.split())
    opening = _CONDITION_OPENING.match(clause)
    said = (clause[opening.end() :] if opening else clause).rstrip(".")
    return said[:1].lower() + said[1:] if said.partition(" ")[0] in _CLAUSE_OPENERS else said


def reads_as_condition(text: str) -> bool:
    """Whether a caveat's condition finishes ``which matters if``. A document stored before that sentence was the page's
    could write a remark there, saying what the caveat bears on (``Only for the lean, whose range reaches the gate.``);
    after an "if" that says nothing.

    :param text: The condition, as written or with its figure keys written out.
    :return: Whether it does.
    """
    said = " ".join(text.split())
    return _CONDITION_OPENING.match(said) is not None or _REMARK_OPENING.match(said) is None


# --- the order -----------------------------------------------------------------------------------------------------


def _deciding(doc: ReportDoc, report_input: ReportInput) -> tuple[set[str], tuple[str, ...] | None]:
    """The arms and the measures the call turns on: what page one compares, and every arm recommended; with nothing
    compared, every arm on every measure."""
    if doc.compare is None:
        return {arm.id for arm in report_input.arms}, None
    return {*doc.compare.arms, *doc.recommends}, tuple(doc.compare.measures)


def _analyst_touch(doc: ReportDoc, caveat_id: str) -> CaveatTouch:
    """What an analyst's caveat touches: what the evidence of each claim it is named beside reads; the whole call, as a
    fact about it, where no claim names it."""
    beside = [evidence.query for claim in doc.claims if caveat_id in claim.caveats for evidence in claim.evidence]
    if not beside:
        return CaveatTouch(None, None, False, caveat_id)
    arms = None if any(not query.arms for query in beside) else tuple(arm for query in beside for arm in query.arms)
    every = any(not query.measures for query in beside)
    measures = None if every else tuple(key for query in beside for key in query.measures)
    return CaveatTouch(arms, measures, True, caveat_id)


def _landed(doc: ReportDoc) -> dict[str, bool]:
    """Every caveat the document lands on the call or a claim, each once, the confidence's first, and whether it is
    checked; one named in Method alone is about how the evidence was gathered."""
    landed = {caveat.id: caveat.checked is not None for caveat in doc.confidence.caveats}
    return landed | {named: False for claim in doc.claims for named in claim.caveats if named not in landed}


def says_nothing(doc: ReportDoc, report_input: ReportInput) -> frozenset[str]:
    """The caveats code assigns that the page has nothing to say of, so it prints none and a document need not list them.

    - The best of several is partly the luckiest: only where the document picks one of them, by recommending it or
      leaning to it.
    - A setting that differed: with no control nothing declares what is compared, so a setting that is all that moved on
      each arm that moved it is raised too, and it is the thing the page compares, never what clouds it.

    :param doc: The document.
    :param report_input: The report input it was written from.
    :return: Their ids.
    """
    against = compared_with(report_input, doc.compare)
    leans = any(entry.slot == "our_lean" for entry in doc.decision)
    silent = set()
    # Where nothing says which arm the others are read against, a setting is what is compared only if it is so from each.
    bases = [against] if against is not None else [arm.id for arm in report_input.arms]
    read_from = [caveat_touches(report_input, base) for base in bases] if _uncontrolled(report_input) else []
    for caveat in every_caveat(report_input):
        if isinstance(caveat, ImpliedCaveat) and caveat.kind == "best_of_n":
            if not leans and not set(doc.recommends) & set(caveat.arms):
                silent.add(caveat.id)
        elif caveat.kind == "confound" and read_from and all(held[caveat.id].arms == () for held in read_from):
            silent.add(caveat.id)
    return frozenset(silent)


def _uncontrolled(report_input: ReportInput) -> bool:
    """Whether the campaign names no control, so nothing in it says which change it tests."""
    return all(arm.role != "control" for arm in report_input.arms)


def page_order(doc: ReportDoc, report_input: ReportInput) -> tuple[list[RankedCaveat], list[RankedCaveat]]:
    """The document's caveats in the page's order, those of one cause together (this module's account).

    :param doc: The document.
    :param report_input: The report input it was written from.
    :return: The at most two page one says in full, then the rest.
    """
    touches = caveat_touches(report_input, compared_with(report_input, doc.compare))
    silent = says_nothing(doc, report_input)
    assigned = {caveat.id: caveat for caveat in every_caveat(report_input)}
    arms, measures = _deciding(doc, report_input)
    groups: dict[tuple[str, bool], _Group] = {}
    for place, (caveat_id, checked) in enumerate(_landed(doc).items()):
        if caveat_id in silent:
            continue
        touch = touches.get(caveat_id)
        if touch is None:
            touch = (
                _analyst_touch(doc, caveat_id)
                if is_analyst_caveat(caveat_id)
                else CaveatTouch(None, None, False, caveat_id)
            )
        held = assigned.get(caveat_id)
        on = _on(touch.measures, measures)
        touched = touch.arms is None or bool(set(touch.arms) & arms)
        bears = (held is None or held.reach != "method") and on is not None and touched
        rank = _CHECKED if checked else (_REVERSES if touch.questions else _DECIDES) if bears else _REST
        only = touch.arms if touch.arms and not touched and held is not None and not checked else ()
        cause = f"only:{'|'.join(only)}" if only else touch.cause
        order = _KIND_ORDER.get(held.kind if held is not None else "", 2)
        group = groups.setdefault((cause, checked), _Group(rank, order, on or 0, place, only))
        group.rank, group.kind = min(group.rank, rank), min(group.kind, order)
        group.measure = min(group.measure, on or 0)
        group.ids.append(caveat_id)
    ordered = sorted(groups.values(), key=lambda group: (group.rank, group.kind, group.measure, group.place))
    ranked = [RankedCaveat(group.rank, tuple(group.ids), group.only) for group in ordered]
    leads = [caveat for caveat in ranked if caveat.rank == _REVERSES][:_LEADS]
    leads = leads or [caveat for caveat in ranked if caveat.rank == _DECIDES][:1]
    return leads, [caveat for caveat in ranked if caveat not in leads]


def _on(touched: Sequence[str] | None, deciding: Sequence[str] | None) -> int | None:
    """The place of the first deciding measure a caveat touches; None where it touches none of them."""
    if touched is None or deciding is None:
        return 0
    return next((place for place, measure in enumerate(deciding) if measure in touched), None)


# --- the words -----------------------------------------------------------------------------------------------------


def _and_list(names: Sequence[str]) -> str:
    """Names as a sentence lists them: ``a``, ``a and b``, ``a, b and c``."""
    *first, last = names or ("",)
    return f"{', '.join(first)} and {last}" if first else last


def _late_choice(late: LateCriterion, report_input: ReportInput, look: PageLook) -> str:
    """A choice made late in plain words (``what to compare against``), with the measure it is about where another of its
    kind was late too, and the aspects it was late on where it was not late on every one."""
    said = LATE_CHOICES.get(late.criterion, humanize("dimension", late.criterion))
    kin = sum(other.criterion == late.criterion for other in report_input.caveats.late_criteria)
    aspect, measure = late_subject(report_input, late)
    if late.name and kin > 1:
        if measure is not None and measure != TRIAL_PASS_NAME:
            said += f" on {look.reader('judged' if measure in report_input.judged else 'measure', measure)}"
        elif measure is None and aspect is None:
            said += f" on {look.reader('criterion', late.name)}"
    on = [aspect] if aspect is not None and len(report_input.aspects) > 1 else late_on(report_input, late)
    return f"{said} ({', '.join(look.reader('aspect', one) for one in on)})" if on else said


def _late_label(caveat_ids: Sequence[str], report_input: ReportInput, look: PageLook) -> str:
    """The choices made after the results were in, as one sentence that counts and names each."""
    lates = [late for late in report_input.caveats.late_criteria if late_id(late) in caveat_ids]
    choices = list(dict.fromkeys(_late_choice(late, report_input, look) for late in lates))
    count = SMALL_COUNTS.get(len(choices), str(len(choices)))
    return LATE_SENTENCE["one" if len(choices) == 1 else "many"].format(count=count, choices=_and_list(choices))


def _unreported_name(observation: str, report_input: ReportInput) -> str:
    """An unreported observation as its label names it, whole: a measure somebody declared by its reader name and why no
    arm is compared on it, else the measure's name in words, then its reason in
    parentheses, where it has one (``grounded share (a judge-graded host measure: ...; dropped, not pooled)``), or the
    whole sentence where the observation is one the input's builder wrote about an arm. The reason is free text that may
    hold a colon, so nothing after the name is cut, and two measures dropped for one reason keep two labels; an arm it
    names is named as the page names it (:func:`~threetears.evals.analysis.report.keys.names.arms_shown`)."""
    held = next((one for one in report_input.caveats.not_compared if one.measure == observed_name(observation)), None)
    if held is not None:
        return f"{held.name} ({arms_shown(held.why, report_input)})"
    # Named before it is cut at its first parenthesis: an arm's id may hold one.
    name, opened, reason = arms_shown(observation, report_input).partition(" (")
    return f"{humanize('dimension', name)}{opened}{reason}"


def _setting_name(caveat_id: str, report_input: ReportInput) -> str:
    """What a confound's id names, its namespace left off: a setting by its declared name, else in words; a resolved
    setting folded into the one written into it by that one's, since the two are one change."""
    dimension = caveat_id.partition(":")[2]
    name = report_input.caveats.knobs.get(dimension) or caveat_id.rsplit(":", 1)[-1]
    if name in report_input.lever_names:
        return lever_reader_name(name, report_input.lever_names)
    return OBSERVED_NAMES.get(dimension) or humanize("dimension", name)


def _confound_fact(
    caveat_ids: Sequence[str], touch: CaveatTouch, report_input: ReportInput, look: PageLook, *, named_arms: bool
) -> str:
    """Settings or conditions that differed between arms, as one sentence naming the arms they differed on, or without
    them where the line already opens on their name. A resolved setting folded into the one written into it is that
    one's change, so it is named only where it stands alone."""
    folded = [caveat_id for caveat_id in caveat_ids if caveat_id.startswith("confound:unverified_fold:")]
    named = [caveat_id for caveat_id in caveat_ids if caveat_id not in folded] or folded
    settings = _and_list(list(dict.fromkeys(_setting_name(caveat_id, report_input) for caveat_id in named)))
    if touch.arms is not None and not touch.arms:
        return TANGLED_NOWHERE.format(settings=settings)
    if touch.arms is None:
        return CAVEAT_LABELS["confound"].format(name=settings)
    arms = f" on {_and_list([look.arm(arm).name for arm in touch.arms])}" if named_arms else ""
    if not touch.cause.startswith("settings:"):
        return DIFFERED.format(settings=settings) + arms
    return (TANGLED if len(named) > 1 else TANGLED_ALONE).format(settings=settings) + arms


def _short_label(caveat_ids: Sequence[str], report_input: ReportInput, look: PageLook, *, named_arms: bool) -> str:
    """The runs that lost measurements, counted, with the arms that ran them where the line does not open on those."""
    runs = {caveat_id.partition(":")[2] for caveat_id in caveat_ids}
    ran = dict.fromkeys(
        run.arm
        for run in report_input.caveats.short_runs
        if run.arm is not None and run.run in runs and run.arm in look.arms
    )
    arms = f" on {_and_list([look.arm(arm).name for arm in ran])}" if named_arms and ran else ""
    if len(caveat_ids) == 1:
        return CAVEAT_LABELS["short_run"].format(arms=arms)
    return SHORT_RUNS.format(count=SMALL_COUNTS.get(len(caveat_ids), str(len(caveat_ids))), arms=arms)


#: The most arms a sentence names before it counts them.
_NAMED_ARMS = 3


def _named(arms: Sequence[str], look: PageLook) -> str:
    """The arms a sentence is about, by name, or counted where there are more than it names."""
    if len(arms) > _NAMED_ARMS:
        return MANY_ARMS.format(count=SMALL_COUNTS.get(len(arms), str(len(arms))))
    return _and_list([look.arm(arm).name for arm in arms])


def _fact(
    caveats: Sequence[Caveat | ImpliedCaveat],
    report_input: ReportInput,
    look: PageLook,
    against: str | None,
    *,
    named_arms: bool = True,
) -> str:
    """The caveats of one cause as one short sentence with no full stop, opening in lower case where it opens on a word
    of its own."""
    first, ids = caveats[0], [caveat.id for caveat in caveats]
    rest = first.id.partition(":")[2]
    if first.kind == "late":
        return _late_label(ids, report_input, look)
    if first.kind == "confound":
        touch = caveat_touches(report_input, against)[first.id]
        return _confound_fact(ids, touch, report_input, look, named_arms=named_arms)
    if first.kind == "short_run":
        return _short_label(ids, report_input, look, named_arms=named_arms)
    named = _READER_NAMED.get(first.kind)
    if named is not None:
        name = look.reader(named, rest)
    elif first.kind == "unreported":
        name = _unreported_name(rest, report_input)
    else:
        name = _setting_name(first.id, report_input)
    # A caveat about a gate opens on the arms that clear it, so its verb agrees with them.
    clearing = first.arms if isinstance(first, ImpliedCaveat) else ()
    arms, ending = _named(clearing, look), "s" if len(clearing) == 1 else ""
    if first.kind == "unsettled":
        arms = f" for {_named(unsettled_arms(report_input)[first.id], look)}" if named_arms else ""
    return CAVEAT_LABELS.get(first.kind, humanize("dimension", first.kind)).format(name=name, arms=arms, s=ending)


def caveat_label(
    caveats: Sequence[Caveat | ImpliedCaveat],
    report_input: ReportInput,
    look: PageLook,
    *,
    against: str | None = None,
    only: Sequence[str] = (),
    why: bool = False,
) -> str:
    """One caveat code assigns, or several said together, as one short sentence with no full stop: the fact, naming what
    its id names as a reader is shown it.

    :param caveats: The caveats, of one cause, or all about ``only``.
    :param report_input: The report input they are assigned on.
    :param look: The page's look, whose names a reader is shown.
    :param against: The arm the page's table reads the others against, by id, where it holds one.
    :param only: The arms outside the comparison they are all about, which the line then opens on; none otherwise.
    :param why: Whether to say why something else that differed matters, where the line's condition does not: code's
        own condition for it does.
    :return: The sentence.
    """
    if not only:
        said = label_case(_fact(caveats, report_input, look, against))
        return said + DIFFERED_WHY if why and len(caveats) == 1 and caveats[0].kind == "confound" else said
    touches = caveat_touches(report_input, against)
    causes: dict[str, list[Caveat | ImpliedCaveat]] = {}
    for caveat in caveats:
        causes.setdefault(touches[caveat.id].cause, []).append(caveat)
    facts = [_fact(held, report_input, look, against, named_arms=False) for held in causes.values()]
    return ONLY_ON.format(arms=_and_list([look.arm(arm).name for arm in only]), facts="; ".join(facts))


def code_condition(caveat: Caveat | ImpliedCaveat) -> str:
    """When a caveat code assigns matters, where the document lands it with no condition of its own.

    :param caveat: The caveat.
    :return: The clause that finishes ``which matters if``; empty for a kind that has none.
    """
    return CODE_CONDITIONS.get(caveat.kind, "")


def caveat_line(label: str, conditions: Sequence[str]) -> DocCaveatLine:
    """An open caveat's line: its sentence, and each distinct condition under which it matters.

    :param label: The caveat's sentence.
    :param conditions: Its conditions, their keys written out, one per caveat it says.
    :return: The line.
    """
    clauses = {one: reads_as_condition(one) for one in dict.fromkeys(conditions)}
    text = dict.fromkeys(clause for one, reads in clauses.items() if reads and (clause := condition_clause(one)))
    remarks = dict.fromkeys(label_case(condition_clause(one)) for one, reads in clauses.items() if not reads)
    return DocCaveatLine(label=label, text=CONDITIONS_JOIN.join(text), remark=REMARKS_JOIN.join(remarks), checked=False)
