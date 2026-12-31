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
    COMPARE_CANDIDATE,
    COMPARE_OPTION,
    COST_ABOUT,
    COST_ACROSS,
    COST_AGAINST,
    COST_EACH,
    COST_GAP,
    COST_MONTH,
    COST_MONTHS,
    COST_MONTH_OF,
    COST_NO_VOLUME,
    COST_UNSHOWN,
    DO_EITHER,
    DO_KEEP,
    DO_NOTHING,
    DO_PICK,
    DO_SWITCH,
    SURE_ALL,
    SURE_ANY,
    SURE_ARM,
    SURE_BOTH,
    SURE_COST,
    SURE_EITHER,
    SURE_FELL,
    SURE_LACKS,
    SURE_LEAD,
    SURE_NO_CONTROL,
    SURE_LEAD_SHORT,
    SURE_LEANS,
    SURE_OF,
    SURE_ON,
    SURE_ON_MORE,
    SURE_OTHER,
    SURE_QUALITY,
)
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.luck import contrast_luck, printed_change, read_from
from threetears.evals.analysis.report.keys.reads import cost_basis, money_set
from threetears.evals.analysis.report.luck_words import (
    LEAD,
    LUCK_WITHHELD,
    NO_CLEAR_DIFFERENCE,
    UNDECIDED,
    WITHIN_MARGIN,
    luck_way,
)
from threetears.evals.analysis.report.parts.appendix_words import listed
from threetears.evals.analysis.report.parts.look import PageLook
from threetears.evals.analysis.report.unit_once import interval_beside
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.report_input import Contrast, ReportInput
from threetears.evals.kernel.report_doc import DecisionEntry, ReportDoc

__all__ = ["SPENT", "from_the_document", "how_sure", "month_words", "switching_costs", "what_to_do"]

#: The slot a strip part takes its words from, the first of them the document writes with no lead-in of its own.
_DO_SLOTS = ("recommendation",)
_RERUN_SLOTS = ("what_settles_it", "recommendation")
_CHANGE_SLOTS = ("where_it_flips", "what_settles_it")


# --- how sure -------------------------------------------------------------------------------------------------------


#: How one test fell: that it is shown or likely, with the way it ran, or, where no way is said of it, its own words.
type _Fell = tuple[Literal["shown", "likely", "within", "chance", "few", "lead", "none"], str]

#: The order the falls are said in: the surest first, then what says nothing.
_ORDER: Final = ("shown", "likely", "within", "chance", "few", "lead", "none")


#: What a row nothing is claimed of comes to, which is then how sure its measure is.
_UNJUDGED: Final = frozenset(held.head for held in LUCK_WITHHELD.values())

#: Which way money spent ran, by which way that is for the arm.
_SPENT_WAY: Final = {"better": "lower", "worse": "higher"}


def _fell(row: DocCompareRow, *, spend: bool) -> _Fell:
    if row.strength == "none":
        return "none", row.so if row.so in _UNJUDGED else SURE_FELL["none"]
    if row.strength == "lead":
        return "lead", LEAD
    if row.too_few:
        return "few", SURE_FELL["few"]
    way = _SPENT_WAY.get(row.way, row.way) if spend else row.way
    if row.within:
        worse = row.shown and row.way == "worse"
        return ("shown", f"{way}, {WITHIN_MARGIN}") if worse else ("within", SURE_FELL["within"])
    if row.strength != "chance":
        return row.strength, way
    # The row's own verdict, so one result has one wording on the page; the arm is the strip's to name.
    return "chance", row.so.removeprefix(f"{row.arm} ")


#: What a verdict that says a thing is missing is said of: none of the tests, never all of them.
_MISSING: Final = frozenset((NO_CLEAR_DIFFERENCE, SURE_FELL["none"]))


def _on(said: str, count: int, tests: int, *, first: bool, forms: PageForms) -> str:
    """The tests a verdict holds on: ``in all 3 tests``, ``on 1 of 3 tests``, then ``on 2``; ``in either test`` for what
    is missing from both; empty where there is one."""
    if count == tests:
        each, both = (SURE_ANY, SURE_EITHER) if said in _MISSING else (SURE_ALL, SURE_BOTH)
        return "" if tests == 1 else both if tests == 2 else each.format(count=forms.count(tests).text)
    said = SURE_ON if first else SURE_ON_MORE
    return said.format(count=forms.count(count).text, tests=forms.count(tests).text)


def _leaning(way: str, count: int, tests: int, left: int, *, first: bool, forms: PageForms) -> str:
    """That some tests lean a way and are not shown to: ``1 of 3 tests leans worse but is not shown``, ``the other leans
    better but is not shown`` where it is the one test ``left`` of them."""
    if first:
        which = SURE_OF.format(count=forms.count(count).text, tests=forms.count(tests).text)
    else:
        which = SURE_OTHER if count == left == 1 else forms.count(count).text
    return SURE_LEANS["one" if count == 1 else "many"].format(which=which, way=way)


def _strong(said: str, after: str) -> str:
    """The strong words, then what they hold of; a comma of their own closes before it."""
    if not after:
        return f"**{said}**"
    return f"**{_closed(said)}** {after}"


def _closed(said: str) -> str:
    """Words that may go on, a comma of their own closed: ``worse, within the margin,``."""
    return f"{said}," if "," in said else said


def _measure_sure(name: str, rows: Sequence[DocCompareRow], *, spend: bool, short: bool, forms: PageForms) -> str:
    """How sure one arm's change on one measure is, with no closing stop: what is shown and on how many of its tests, then
    how the rest fell, so no word for the measure is stronger than its tests: ``**Quality: shown worse** on 1 of 3 tests,
    no clear difference on 2``, ``**Quality: undecided.** 1 of 3 tests leans worse but is not shown; no clear difference on
    2``. ``short``, for a line of several arms', it is a clause with no colon of its own that leaves out the tests that
    say nothing: ``**quality shown worse** on 1 of 3 tests``."""
    of = f"{name} {{}}" if short else f"{name}: {{}}"
    counted = Counter(_fell(row, spend=spend) for row in rows)
    falls = sorted(counted.items(), key=lambda fall: _ORDER.index(fall[0][0]))
    tests, (kind, only) = len(rows), falls[0][0]
    if len(falls) == 1 and (kind in ("likely", "within", "few", "none") or only == UNDECIDED):
        said = luck_way("likely", only) if kind == "likely" else only
        every = "" if short and kind != "likely" else _on(said, tests, tests, first=True, forms=forms)
        if short and said in (SURE_FELL["few"], SURE_FELL["none"]):
            return _strong(SURE_LACKS.format(name=name, said=said), every)
        return _strong(of.format(said), every)
    parts: list[str] = []
    left, opened = tests, ""
    for (kind, said), count in falls:
        on = _on(said, count, tests, first=left == tests, forms=forms)
        if kind == "shown":
            word = luck_way("shown", said)
            parts.append(_strong(word if parts else of.format(word), on))
        elif kind == "likely":
            parts.append(_leaning(said, count, tests, left, first=left == tests, forms=forms))
        elif not short:
            parts.append(f"{_closed(said)} {on}" if on else said)
        left -= count
    if falls[0][0][0] != "shown":
        opened = f"**{of.format(UNDECIDED)}{(',' if parts else '') if short else '.'}**"
        parts[:1] = [part if short else label_case(part) for part in parts[:1]]
    # Commas part the tests, unless what is said of some holds one.
    held = any(kind == "likely" or (kind == "chance" and "," in said) for (kind, said), _ in falls)
    between = "; " if held and not short else ", "
    return f"{opened} {between.join(parts)}".strip()


def _ended(said: str) -> str:
    """A clause as a sentence, its stop inside the strong words it ends on."""
    return f"{said.removesuffix('**')}.**" if said.endswith("**") else f"{said}."


def how_sure(
    read: Mapping[tuple[str, str], Sequence[DocCompareRow]],
    names: Mapping[str, str],
    spent: Sequence[str],
    *,
    controlled: bool,
    stands: Mapping[str, str],
    leads: Mapping[tuple[str, str], str],
    forms: PageForms,
) -> str:
    """How sure the call is, counted from the table's own rows, those it says in a line under it included, then what it
    stands on. What the campaign is decided on comes first; a measure it is not decided on gives its luck as a number.

    :param read: Every row compared, by arm's name and measure.
    :param names: Each measure's reader name, by key.
    :param spent: The measures that are money spent.
    :param controlled: Whether the arms are read against a control; with none, the first line says they are compared with
        each other, two at a time, and no other line of page one does.
    :param stands: What the call on each arm stands on, by its name; empty for one the campaign is decided on no row of.
    :param leads: How often luck alone would give each arm's gap on each measure the campaign is not decided on, by its
        name and the measure's key.
    :param forms: The page's forms, which spell each count.
    :return: The words, a line per arm where there are several; empty where no row holds a luck figure.
    """
    if not any(row.strength != "none" for rows in read.values() for row in rows):
        return ""
    quality = {measure for _, measure in read} - set(spent)
    arms = list(dict.fromkeys(arm for arm, _ in read))
    several = len(arms) > 1
    lines = [] if controlled else [SURE_NO_CONTROL]
    for arm in arms:
        # What the campaign is decided on first. Of that, cost: it is said shortest, and its counterpart is what a reader
        # then weighs.
        own = [(measure, rows) for (one, measure), rows in read.items() if one == arm and rows]
        said = []
        for measure, rows in sorted(own, key=lambda pair: ((arm, pair[0]) in leads, pair[0] not in spent)):
            spend = measure in spent
            name = SURE_COST if spend else SURE_QUALITY if len(quality) == 1 else names[measure]
            if several:
                name = name.lower() if name in (SURE_COST, SURE_QUALITY) else name
            else:
                name = label_case(name)
            if (arm, measure) in leads and any(row.strength == "lead" for row in rows):
                said.append((SURE_LEAD_SHORT if several else SURE_LEAD).format(name=name, luck=leads[arm, measure]))
                continue
            sure = _measure_sure(name, rows, spend=spend, short=several, forms=forms)
            said.append(sure if several else _ended(sure))
        role = COMPARE_CANDIDATE if controlled else COMPARE_OPTION
        lines.append(_ended(SURE_ARM.format(role=role, arm=arm, said="; ".join(said))) if several else " ".join(said))
        if stands.get(arm):
            lines[-1:] = [f"{lines[-1]} {stands[arm]}"] if several else [lines[-1], stands[arm]]
    return "\n".join(lines)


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
    least, most = (spelled(end) for end in sorted((low, high), key=abs))
    amount = least if least == most else interval_beside(least, most)
    return COST_GAP["more" if high > 0 else "less"].format(amount=amount)


def _shown(report_input: ReportInput, contrast: Contrast) -> bool:
    """Whether a cost's change is shown, in the table's own reading: as its luck has it, or, with none held, as the engine's
    test came to."""
    read = contrast_luck(report_input, contrast)
    if read is not None:
        return read.shown
    return contrast.verdict not in ("not_separated", "untested")


#: How an amount too small for cents opens, which is a bound and so never "about" one.
_UNDER = "under "

#: The most tests a cost is said not to be shown on by name; past it they are counted.
_NAMED_TESTS = 2


def _unshown(places: Sequence[str], tests: int, forms: PageForms, *, lead: bool) -> str:
    """Which tests a cost is not shown on, in a few words; empty where it is on each, and that it is a ``lead`` where the
    campaign is decided on none of them."""
    if not places:
        return ""
    if lead:
        return COST_UNSHOWN["lead"]
    if len(places) == tests:
        return COST_UNSHOWN["one" if tests == 1 else "all"]
    if len(places) <= _NAMED_TESTS:
        return COST_UNSHOWN["named"].format(places=listed(list(places)))
    return COST_UNSHOWN["some"].format(count=forms.count(len(places)).text, tests=forms.count(tests).text)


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
    """What moving off the arm the others are read against costs, as a range over the tests, on the ruler the table's own
    cost column takes, so each end is a gap a reader finds between two of its figures; then a month of it, said as about
    and with what it multiplies, where the campaign sets a volume, else that none is set.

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
    unshown: dict[str, list[str]] = {}
    decided: set[str] = set()
    seen = set()
    for contrast in read_from(report_input, [*report_input.contrasts, *report_input.exploratory], base):
        if contrast.arm not in arms or contrast.measure != source or (contrast.arm, contrast.aspect) in seen:
            continue
        # A stored document may name an arm its input no longer holds, which has no name to print a cost beside.
        if contrast.arm not in look.arms:
            continue
        seen.add((contrast.arm, contrast.aspect))
        if not contrast.lead:
            decided.add(contrast.arm)
        change = printed_change(report_input, contrast)
        if change is not None:
            gaps.setdefault(contrast.arm, []).append(change * factor)
            if change and not _shown(report_input, contrast):
                place = look.reader("aspect", contrast.aspect) if contrast.aspect is not None else ""
                unshown.setdefault(contrast.arm, []).append(place)
    if not gaps:
        return ""
    volume, noun = report_input.meta.volume_per_month, per_noun(measure)
    # The table's own scale, so a small gap between large costs is never per another count than they are.
    held = money_set(report_input, source).times(factor)
    ruler, monthly = forms.money_ruler_of(held.amounts, per=1000, beside=held.beside), None
    if volume is not None:
        thousands = float(volume) / 1000.0
        months = {arm: [gap * thousands for gap in held] for arm, held in gaps.items()}
        monthly = forms.money_ruler_of([gap for held in months.values() for gap in held], per=0)
    several = len(gaps) > 1
    lines, month, doubt = [], "", ""
    for arm in look.ordered(gaps):
        said = f"**{_gap(min(gaps[arm]), max(gaps[arm]), ruler, forms)}**"
        if monthly is not None:
            month = _gap(min(months[arm]), max(months[arm]), monthly, forms)
            if any(months[arm]) and not month.startswith(_UNDER):
                month = COST_ABOUT.format(gap=month)
        doubt = _unshown(unshown.get(arm, []), len(gaps[arm]), forms, lead=arm not in decided)
        if several:
            lines.append(f"{look.arm(arm).name}: {said}{doubt}{COST_MONTH_OF.format(gap=month) if month else ''}.")
        else:
            lines.append(said)
    than = "" if controlled else (COST_EACH if several else COST_AGAINST).format(arm=look.arm(base).name)
    # Two gaps that print alike are one figure, which depends on nothing.
    across = (
        COST_ACROSS if any(len({_gap(gap, gap, ruler, forms) for gap in held}) > 1 for held in gaps.values()) else ""
    )
    per = f"{than} {ruler.words(noun)}{across}{'' if several else doubt}."
    if volume is not None:
        counted = month_words(volume, noun, forms)
        said = COST_MONTHS.format(**counted) if several else COST_MONTH.format(gap=label_case(month), **counted)
    else:
        said = COST_NO_VOLUME.format(one=per_one(noun).removeprefix("per ") if noun else "monthly")
    if several:
        return "\n".join([*lines, label_case(per.strip()), said])
    return f"{lines[0]}{per}\n{said}"


def month_words(volume: float, noun: str, forms: PageForms) -> dict[str, str]:
    """What a month's figure multiplies, in the words the strip and Method say it with: the volume, what it counts, and
    the cost of one."""
    noun = noun or "calls"
    one = per_one(noun)
    counted = one.removeprefix("per ") if volume == 1 else noun
    return {"volume": forms.count_cell(volume).value_text or "", "noun": counted, "one": one}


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
