"""The caveats a report's confidence carries, as page one says them: worded, those of one cause in one line, and ranked.

**The order is code's.** The document lists its caveats in any order; the page reads them by what each could do to the
call, so a reader who stops after two has read the two that matter:

1. *It could reverse the call.* It questions what a figure page one compares means: a judge no person has checked,
   where a compared measure is judged; a second change on an arm compared; a gate a compared or recommended arm clears
   on its line. An ``analyst:`` caveat is here where a claim it is named beside rests on a compared arm and measure:
   the analyst left it open on the evidence that decides.
2. *It touches the deciding evidence* and questions no figure: criteria set after the results, runs that fell short,
   nothing declared. An ``analyst:`` caveat no claim names is here, since its writer ties it to the whole call.
3. *The rest*: it bears only on an arm or a measure page one does not compare, or its reach is the method.
4. *Checked*: code proved it does not move the call.

Within a rank, one on the measure listed first comes before one on the second, then the document's order holds. What a
code caveat touches is read off the input (:func:`~threetears.evals.analysis.report.call.caveat_touches`), so no
campaign, arm or setting is named here.

**One cause is one line.** Criteria set late read as one sentence naming each, with its aspects where the input says
which; settings that changed together on the same arms read as one tangle. Each caveat keeps its own condition, a
condition two share said once. A checked caveat never joins an open one.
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
)
from threetears.evals.analysis.report.doc_page.model import DocCaveatLine
from threetears.evals.analysis.report.doc_page.words import (
    CAVEAT_LABELS,
    CONDITIONS_JOIN,
    DIFFERED_ON,
    LATE_NAMED,
    LATE_ON,
    LATE_SENTENCE,
    PASS_RATE_NAME,
    TANGLED,
    TANGLED_ALONE,
    TANGLED_NOWHERE,
)
from threetears.evals.analysis.report.keys.names import NamedKind
from threetears.evals.analysis.report.parts.look import PageLook
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.report_input import LateCriterion, ReportInput
from threetears.evals.analysis.style import humanize, lever_reader_name
from threetears.evals.kernel.report_doc import ReportDoc, is_analyst_caveat

__all__ = ["RankedCaveat", "caveat_label", "caveat_line", "condition_clause", "page_order"]

#: The caveat kinds whose id names something by a reader name, and which kind of name it is.
_READER_NAMED: Mapping[str, NamedKind] = {
    "unsettled": "aspect",
    "point_estimate": "criterion",
    "borderline": "criterion",
}

#: The ranks, first read first (this module's order).
_REVERSES, _DECIDES, _REST, _CHECKED = range(4)

#: How many caveats page one says in full, and only those that could reverse the call; the first that touches the
#: deciding evidence stands in where none could.
_LEADS = 2

#: What a writer may open a condition on, which the page's own words say already.
_CONDITION_OPENING = re.compile(r"^(?:only\s+)?if\s+", re.IGNORECASE)


@dataclass(frozen=True)
class RankedCaveat:
    """One caveat, or several of one cause, before its words are written out.

    :ivar rank: How much it could do to the call, 0 first.
    :ivar at: Its caveats' places in the confidence, in the document's order.
    """

    rank: int
    at: tuple[int, ...]


@dataclass
class _Group:
    rank: int
    measure: int
    at: list[int] = field(default_factory=list)


def condition_clause(text: str) -> str:
    """A caveat's condition as the clause that finishes ``which matters if``: with no opening ``if`` or ``only if`` and
    no full stop, which the page's sentence writes.

    :param text: The condition, its figure keys written out.
    :return: The clause.
    """
    clause = " ".join(text.split())
    opening = _CONDITION_OPENING.match(clause)
    return (clause[opening.end() :] if opening else clause).rstrip(".")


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


def page_order(doc: ReportDoc, report_input: ReportInput) -> tuple[list[RankedCaveat], list[RankedCaveat]]:
    """The confidence's caveats in the page's order, those of one cause together (this module's account).

    :param doc: The document.
    :param report_input: The report input it was written from.
    :return: The at most two page one says in full, then the rest.
    """
    touches = caveat_touches(report_input)
    method = {caveat.id for caveat in every_caveat(report_input) if caveat.reach == "method"}
    arms, measures = _deciding(doc, report_input)
    groups: dict[tuple[str, bool], _Group] = {}
    for index, caveat in enumerate(doc.confidence.caveats):
        checked = caveat.checked is not None
        touch = touches.get(caveat.id)
        if touch is None:
            touch = (
                _analyst_touch(doc, caveat.id)
                if is_analyst_caveat(caveat.id)
                else CaveatTouch(None, None, False, caveat.id)
            )
        on = _on(touch.measures, measures)
        bears = caveat.id not in method and on is not None and (touch.arms is None or bool(set(touch.arms) & arms))
        rank = _CHECKED if checked else (_REVERSES if touch.questions else _DECIDES) if bears else _REST
        group = groups.setdefault((touch.cause, checked), _Group(rank, on or 0))
        group.rank, group.measure = min(group.rank, rank), min(group.measure, on or 0)
        group.at.append(index)
    ordered = sorted(groups.values(), key=lambda group: (group.rank, group.measure, group.at[0]))
    ranked = [RankedCaveat(group.rank, tuple(group.at)) for group in ordered]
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


def _late_name(late: LateCriterion, report_input: ReportInput, look: PageLook) -> str:
    """A late criterion as its sentence names it: what was set, and what it was set on where its kind alone would not
    say which."""
    word = humanize("dimension", late.criterion)
    kin = sum(other.criterion == late.criterion for other in report_input.caveats.late_criteria)
    if not late.name or (len(report_input.aspects) < 2 and kin < 2):
        return word
    aspect, measure = late_subject(report_input, late)
    if measure == TRIAL_PASS_NAME:
        named = PASS_RATE_NAME
    elif measure is not None:
        named = look.reader("judged" if measure in report_input.judged else "measure", measure)
    else:
        named = look.reader("criterion", late.name)
    if aspect is None:
        return LATE_NAMED["measure"].format(criterion=word, measure=named)
    place = look.reader("aspect", aspect)
    return LATE_NAMED["both" if measure is not None else "aspect"].format(criterion=word, measure=named, aspect=place)


def _late_aspects(late: LateCriterion, report_input: ReportInput, look: PageLook) -> str:
    """The aspects a criterion was late on, as the page names them; empty where it was late on every one, or the input
    does not say which. A floor names its own aspect already (:func:`_late_name`)."""
    if late.criterion == "floor":
        return ""
    return _and_list([look.reader("aspect", aspect) for aspect in late_on(report_input, late)])


def _late_label(caveat_ids: Sequence[str], report_input: ReportInput, look: PageLook) -> str:
    """The criteria set late as one sentence, each with its aspects, said once at the end where they all share them."""
    lates = [late for late in report_input.caveats.late_criteria if late_id(late) in caveat_ids]
    on = [_late_aspects(late, report_input, look) for late in lates]
    shared = on[0] if len(set(on)) == 1 else ""
    named = [
        _late_name(late, report_input, look) + (f" ({where})" if where and not shared else "")
        for late, where in zip(lates, on, strict=True)
    ]
    names = [f"the {name}" for name in dict.fromkeys(named)]
    said = LATE_SENTENCE["one" if len(names) == 1 else "many"].format(names=_and_list(names))
    return said + (LATE_ON.format(aspects=shared) if shared else "")


def _unreported_name(observation: str) -> str:
    """An unreported observation as its label names it, whole: the measure's name in words, then its reason in
    parentheses as written, where it has one (``grounded share (a judge-graded host measure: ...; dropped, not
    pooled)``). The reason is free text that may hold a colon, so nothing after the name is cut or reworded, and two
    measures dropped for one reason keep two labels."""
    name, opened, reason = observation.partition(" (")
    return f"{humanize('dimension', name)}{opened}{reason}"


def _setting_name(caveat_id: str, report_input: ReportInput) -> str:
    """What a confound's id names, its namespace left off: a setting by its declared name, else in words."""
    name = caveat_id.rsplit(":", 1)[-1]
    if name in report_input.lever_names:
        return lever_reader_name(name, report_input.lever_names)
    return humanize("dimension", name)


def _confound_label(caveat_ids: Sequence[str], touch: CaveatTouch, report_input: ReportInput, look: PageLook) -> str:
    """Settings or conditions that differed between arms, as one sentence naming the arms they differed on. A resolved
    setting folded into the one written into it is that one's change, so it is named only where it stands alone."""
    folded = [caveat_id for caveat_id in caveat_ids if caveat_id.startswith("confound:unverified_fold:")]
    named = [caveat_id for caveat_id in caveat_ids if caveat_id not in folded] or folded
    settings = _and_list([_setting_name(caveat_id, report_input) for caveat_id in named])
    if touch.arms is not None and not touch.arms:
        return TANGLED_NOWHERE.format(settings=settings)
    arms = _and_list([look.arm(arm).name for arm in touch.arms or ()])
    if not arms:
        return CAVEAT_LABELS["confound"].format(name=settings)
    if not touch.cause.startswith("settings:"):
        return DIFFERED_ON.format(name=settings, arms=arms)
    return (TANGLED if len(named) > 1 else TANGLED_ALONE).format(settings=settings, arms=arms)


def caveat_label(caveats: Sequence[Caveat | ImpliedCaveat], report_input: ReportInput, look: PageLook) -> str:
    """One caveat code assigns, or several of one cause, as one short sentence with no full stop: the fact, naming what
    its id names as a reader is shown it.

    :param caveats: The caveats, of one cause.
    :param report_input: The report input they are assigned on.
    :param look: The page's look, whose names a reader is shown.
    :return: The sentence.
    """
    first, ids = caveats[0], [caveat.id for caveat in caveats]
    rest = first.id.partition(":")[2]
    if first.kind == "late":
        return label_case(_late_label(ids, report_input, look))
    if first.kind == "confound":
        return label_case(_confound_label(ids, caveat_touches(report_input)[first.id], report_input, look))
    named = _READER_NAMED.get(first.kind)
    if named is not None:
        name = look.reader(named, rest)
    elif first.kind == "unreported":
        name = _unreported_name(rest)
    else:
        name = _setting_name(first.id, report_input)
    label = CAVEAT_LABELS.get(first.kind, humanize("dimension", first.kind)).format(name=name)
    return label_case(label)


def caveat_line(label: str, conditions: Sequence[str]) -> DocCaveatLine:
    """An open caveat's line: its sentence, and each distinct condition under which it matters.

    :param label: The caveat's sentence.
    :param conditions: Its conditions, their keys written out, one per caveat it says.
    :return: The line.
    """
    clauses = dict.fromkeys(condition_clause(condition) for condition in conditions)
    return DocCaveatLine(label=label, text=CONDITIONS_JOIN.join(clauses), checked=False)
