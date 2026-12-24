"""The strip under the headline: what to do, how sure, what switching costs, and what would change this.

A decider reads four answers before any table, each in a line or two. Two are code's, read off the input: **how sure** is
counted from the table's own bands, cost apart from quality (:func:`how_sure`), so it never says more than the rows
under it; **what switching costs** is the gap on the cost measure over the tests (:func:`switching_costs`), a range and
never a sum, since one volume does not say how its traffic splits between them. The other two are the document's
wherever it says them, and code's off what it recommends and the caveat it ranks first where it does not
(:func:`from_the_document`).

**A part nothing supplies is not there.** A document stored before the strip holds no field for it and needs none: what
it recommends, its entries and its caveats answer, and a page that compares nothing says neither how sure nor what it
costs. An entry with a lead-in of the analyst's own stays among the entries, since its lead-in is part of what it says.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Final, Literal

from threetears.evals.analysis.costs import PER_THOUSAND_FACTORS, per_noun
from threetears.evals.analysis.report.cost_unit import MoneyRuler, per_one
from threetears.evals.analysis.report.doc_page.model import DocCompareRow
from threetears.evals.analysis.report.doc_page.words import (
    COST_ABOUT,
    COST_ACROSS,
    COST_AGAINST,
    COST_EACH,
    COST_GAP,
    COST_MONTH,
    COST_NO_VOLUME,
    DO_EITHER,
    DO_KEEP,
    DO_NOTHING,
    DO_PICK,
    DO_SWITCH,
    SURE_ALL,
    SURE_BOTH,
    SURE_COST,
    SURE_FELL,
    SURE_HEAD,
    SURE_LEADS,
    SURE_QUALITY,
)
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.luck import printed_change, read_from
from threetears.evals.analysis.report.keys.reads import cost_basis
from threetears.evals.analysis.report.luck_words import LUCK_TAGS, LuckBand, luck_fell
from threetears.evals.analysis.report.parts.look import PageLook
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.kernel.numbers import month_dollars
from threetears.evals.kernel.report_doc import DecisionEntry, ReportDoc

__all__ = ["SPENT", "from_the_document", "how_sure", "month_words", "switching_costs", "what_to_do"]

#: How many of what a cost counts a gap is said over where no volume is set: a round number a reader can scale.
_ROUND = 10_000

#: The slot a strip part takes its words from, the first of them the document writes with no lead-in of its own.
_DO_SLOTS = ("recommendation",)
_RERUN_SLOTS = ("what_settles_it", "recommendation")
_CHANGE_SLOTS = ("where_it_flips", "what_settles_it")


# --- how sure -------------------------------------------------------------------------------------------------------


#: How one test fell: its band with the way its gap runs, or, where no band speaks for it, one of :data:`SURE_FELL`'s.
type _Fell = tuple[LuckBand | Literal["within", "few", "none"], str]

#: The order the falls are said in: what counts against the arm, then for it, then what says nothing.
_ORDER: Final = ("clear", "likely", "within", "chance", "few", "none")
_WAYS: Final = ("worse", "better", "higher", "lower", "")


def _fell(row: DocCompareRow) -> _Fell:
    if row.strength == "none":
        return "none", ""
    if row.within:
        return "within", ""
    if row.too_few:
        return "few", ""
    return row.strength, "" if row.strength == "chance" else row.way


def _head(kinds: set[str]) -> str:
    """How strong a measure's tests are together, in the bands' own words: what holds of every one, else whether any is
    clear."""
    if kinds in ({"clear"}, {"likely"}):
        (band,) = kinds
        return LUCK_TAGS["clear" if band == "clear" else "likely"]
    if len(kinds) == 1 and not kinds & {"chance"}:
        return SURE_HEAD[next(iter(kinds))]
    return SURE_HEAD["some"].format(clear=LUCK_TAGS["clear"]) if "clear" in kinds else SURE_HEAD["open"]


def _said(fell: _Fell, arm: str, *, spend: bool, many: bool) -> str:
    kind, way = fell
    if kind == "within" or kind == "few" or kind == "none":
        return SURE_FELL[kind][many]
    return luck_fell(kind, way, arm, spend=spend, many=many)


def _measure_sure(
    name: str, rows: Sequence[DocCompareRow], arm: str, *, spend: bool, several: bool, forms: PageForms
) -> str:
    """How sure one arm's change on one measure is: ``**Quality: open.** 1 of 3 leans against 1214; 2 could be chance.``
    Where several arms are compared its line opens on the arm, so its head takes no colon of its own."""
    counted = Counter(_fell(row) for row in rows)
    order = sorted(counted, key=lambda fell: (_ORDER.index(fell[0]), _WAYS.index(fell[1])))
    tests, head = len(rows), f"{name}{'' if several else ':'} {_head({kind for kind, _ in counted})}"
    if len(order) == 1:
        (only,) = order
        every = "" if tests == 1 else SURE_BOTH if tests == 2 else SURE_ALL.format(count=forms.count(tests).text)
        # Which way a cost ran is the next part's; what a head says already is not said again.
        if (spend and only == ("clear", "worse")) or only[0] in SURE_FELL:
            return f"**{head}** {every}." if every else f"**{head}.**"
        if only[0] == "chance":
            return f"**{head}.** {'Every gap' if every else 'The gap'} {_said(only, arm, spend=spend, many=False)}."
        # The line names the arm already, or the lean does.
        leans = only[0] == "likely" and not spend and only[1] in ("worse", "better")
        said = _said(only, "" if several else arm, spend=spend, many=False)
        return f"**{head}.** {'It' if several or leans else arm} {said}{f' {every}' if every else ''}."
    parts = [
        f"{forms.count(counted[fell]).text}{f' of {forms.count(tests).text}' if not place else ''} "
        f"{_said(fell, arm, spend=spend, many=counted[fell] > 1)}"
        for place, fell in enumerate(order)
    ]
    return f"**{head}.** {'; '.join(parts)}."


def how_sure(
    read: Mapping[tuple[str, str], Sequence[DocCompareRow]],
    names: Mapping[str, str],
    spent: Sequence[str],
    *,
    controlled: bool,
    forms: PageForms,
) -> str:
    """How sure the call is, counted from the table's own rows, those it says in a line under it included.

    :param read: Every row compared, by arm's name and measure.
    :param names: Each measure's reader name, by key.
    :param spent: The measures that are money spent.
    :param controlled: Whether the arms are read against a control; against a reference every reading is a lead.
    :param forms: The page's forms, which spell each count.
    :return: The words, a line per arm where there are several; empty where no row holds a luck figure.
    """
    if not any(row.strength != "none" for rows in read.values() for row in rows):
        return ""
    quality = {measure for _, measure in read} - set(spent)
    arms = list(dict.fromkeys(arm for arm, _ in read))
    lines = []
    for arm in arms:
        # Cost first: it is said shortest, and its counterpart is what a reader then weighs.
        own = [(measure, rows) for (one, measure), rows in read.items() if one == arm and rows]
        held = sorted(own, key=lambda pair: pair[0] not in spent)
        said = [
            _measure_sure(
                SURE_COST if measure in spent else SURE_QUALITY if len(quality) == 1 else label_case(names[measure]),
                rows,
                arm,
                spend=measure in spent,
                several=len(arms) > 1,
                forms=forms,
            )
            for measure, rows in held
        ]
        lines.append(" ".join([*([f"{arm}:"] if len(arms) > 1 else []), *said]))
    return "\n".join([*([] if controlled else [SURE_LEADS]), *lines])


# --- what switching costs -------------------------------------------------------------------------------------------

#: The units a measure of money states its figures in, which what switching costs can be read off.
SPENT = frozenset(PER_THOUSAND_FACTORS)


def _gap(low: float, high: float, ruler: MoneyRuler, forms: PageForms) -> str:
    """A gap's range in words, its direction said: ``$26 to $135 more``, ``$2.00 less to $30 more``."""

    def spelled(amount: float) -> str:
        return forms.money_in(abs(amount) * ruler.scale).text

    if low < 0 < high:
        return COST_GAP["mixed"].format(low=spelled(low), high=spelled(high))
    if low == high == 0:
        return COST_GAP["none"]
    ends = [spelled(end) for end in sorted((low, high), key=abs)]
    amount = " to ".join(dict.fromkeys(ends))
    return COST_GAP["more" if high > 0 else "less"].format(amount=amount)


def switching_costs(
    report_input: ReportInput,
    base: str,
    arms: Sequence[str],
    measures: Sequence[str],
    look: PageLook,
    *,
    controlled: bool,
    forms: PageForms,
) -> str:
    """What moving off the arm the others are read against costs: per month where the campaign sets a volume, as a range
    over the tests, said as about and with what it multiplies; else per a round number of what the cost counts, saying no volume is set.

    :param report_input: The report input.
    :param base: The arm the others are read against, by id.
    :param arms: The compared arms, by id.
    :param measures: The measures the document compares: its cost, else the one the page's cost is read from.
    :param look: The page's look.
    :param controlled: Whether that arm is the control; else each gap names what it is a gap from.
    :param forms: The page's forms.
    :return: The words, a line per arm where there are several; empty where no comparison holds a cost.
    """
    spends = [m for m in measures if (one := report_input.measures.get(m)) is not None and one.unit in SPENT]
    source = spends[0] if spends else cost_basis(report_input).source
    measure = report_input.measures.get(source)
    if measure is None or measure.unit not in SPENT or measure.higher_is_better is True:
        return ""
    factor = PER_THOUSAND_FACTORS[measure.unit or ""]
    gaps: dict[str, list[float]] = {}
    seen = set()
    for contrast in read_from(report_input, [*report_input.contrasts, *report_input.exploratory], base):
        if contrast.arm not in arms or contrast.measure != source or (contrast.arm, contrast.aspect) in seen:
            continue
        seen.add((contrast.arm, contrast.aspect))
        change = printed_change(report_input, contrast)
        if change is not None:
            gaps.setdefault(contrast.arm, []).append(change * factor)
    if not gaps:
        return ""
    volume, noun = report_input.meta.volume_per_month, per_noun(measure)
    every = [gap for held in gaps.values() for gap in held]
    if volume is not None:
        monthly = float(volume) / 1000.0
        gaps = {arm: [month_dollars(gap * monthly) for gap in held] for arm, held in gaps.items()}
        every = [gap for held in gaps.values() for gap in held]
        ruler = forms.money_ruler_of(every, per=0)
    else:
        ruler = forms.money_ruler_of(every, per=1000, start=_ROUND)
    across = COST_ACROSS if any(len(held) > 1 for held in gaps.values()) else ""
    several = len(gaps) > 1
    than = "" if controlled else (COST_EACH if several else COST_AGAINST).format(arm=look.arm(base).name)
    lines = []
    for arm in look.ordered(gaps):
        gap = _gap(min(gaps[arm]), max(gaps[arm]), ruler, forms)
        if volume is not None and any(gaps[arm]):
            gap = COST_ABOUT.format(gap=gap)
        lines.append(f"{look.arm(arm).name}: **{gap}**." if several else f"**{label_case(gap)}**")
    if volume is not None:
        return _tailed(lines, than + COST_MONTH.format(across=across, **month_words(volume, noun, forms)))
    unset = COST_NO_VOLUME.format(one=per_one(noun).removeprefix("per ") if noun else "monthly")
    return _tailed(lines, f"{than} {ruler.words(noun)}{across}. {unset}")


def month_words(volume: float, noun: str, forms: PageForms) -> dict[str, str]:
    """What a month's figure multiplies, in the words the strip and Method say it with: the volume, what it counts, and
    the cost of one."""
    noun = noun or "calls"
    return {"volume": forms.count(round(volume)).text, "noun": noun, "one": per_one(noun)}


def _tailed(lines: list[str], tail: str) -> str:
    """The gaps with what they are per after them: on the one line, or under several, which share it."""
    if len(lines) == 1:
        return lines[0] + tail
    return "\n".join([*lines, label_case(tail.strip(" ,"))])


# --- what the document says -----------------------------------------------------------------------------------------


def from_the_document(doc: ReportDoc, *, controlled: bool) -> tuple[bool, int | None, int | None]:
    """Which of the document's entries answer the strip's own two questions, by index.

    :param doc: The document.
    :param controlled: Whether the campaign has a control.
    :return: Whether the first part says what a rerun should settle (no control, and nothing recommended), the entry it
        takes, and the one saying what would change this; None for each the document writes no plain entry for.
    """
    rerun = not controlled and not doc.recommends
    first = _plain(doc.decision, _RERUN_SLOTS if rerun else _DO_SLOTS, None)
    return rerun, first, _plain(doc.decision, _CHANGE_SLOTS, first)


def _plain(entries: Sequence[DecisionEntry], slots: Sequence[str], taken: int | None) -> int | None:
    """The first entry of the first of these slots the analyst gave no lead-in of its own."""
    held = [
        index
        for slot in slots
        for index, entry in enumerate(entries)
        if entry.slot == slot and entry.title is None and index != taken
    ]
    return held[0] if held else None


def what_to_do(doc: ReportDoc, look: PageLook, control: str | None) -> str:
    """What to do in code's words, off what the document recommends.

    :param doc: The document.
    :param look: The page's look.
    :param control: The control, by id; None for a campaign with none.
    :return: The sentence.
    """
    picked = [look.arm(arm).name for arm in look.ordered(doc.recommends) if arm in look.arms and arm != control]
    if control is None:
        return DO_PICK.format(arms=_either(picked)) if picked else ""
    name = look.arm(control).name
    if not picked:
        return DO_KEEP.format(control=name) if control in doc.recommends else DO_NOTHING
    said = DO_EITHER if control in doc.recommends else DO_SWITCH
    return said.format(control=name, arms=_either(picked))


def _either(names: Sequence[str]) -> str:
    return f"{', '.join(names[:-1])} or {names[-1]}" if len(names) > 1 else names[0]
