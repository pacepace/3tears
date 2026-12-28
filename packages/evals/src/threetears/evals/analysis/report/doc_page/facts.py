"""The editor's facts: what code computes about a report document on its snapshot, for the report editor to weigh.

A report document (:class:`~threetears.evals.kernel.report_doc.ReportDoc`) is held to two kinds of finding (ruling 1).
The mechanical ones are the invariants (``analysis/report/doc_page/checks.py``): code can prove them wrong, and a verdict
blocks storage. The interpretive ones are here. Code can compute that something holds, but not whether the document
handles it well, so each is handed to the editor as a fact: one sentence stating a computed truth, with the figure keys
it rests on. **A fact never refuses**, never blocks storage, and never says what the editor should conclude. The
editor reads each beside the page and decides whether the document answers it.

**The facts** (:func:`editor_facts`), in this order, each from code the analyst's tools and the report decision
already hold:

- ``gate_failed``: an arm the document recommends misses a declared gate or guardrail figure
  (:func:`~threetears.evals.analysis.analyst.analyses.gate_reads`), one fact per figure missed.
- ``warning_unanswered``: code raises a warning on an arm the document recommends
  (a floor read broken or unclear, an aspect where a pair reading shows another arm ahead, a bar missed), and no figure key in the document names it. A key
  names a floor's warning where its path holds the floor's key and the arm, a pair's where it holds both arms, a bar's
  where it holds the bar's measure and the arm.
- ``call_vs_dominance``: the call (``recommends``) differs from code's call as ``options_dominance`` reads it
  (:func:`~threetears.evals.analysis.analyst.analyses.dominance`): one option dominates and the document recommends
  anything else, or nothing; or code's rule allows no decide mode (a tradeoff, or no call) and the document recommends
  an arm.
- ``weakest_not_in_watch``: the snapshot has a weakest margin
  (:func:`~threetears.evals.analysis.report_margins.weakest_margin`) and no Watch entry of the decision block cites a
  key naming it: a ``weakest.`` key, or one whose path holds the margin's arm and its line (the criterion or its
  measure, the aspect, or the floor). The sentence says whether the margin's arm is one the document recommends;
  whether Watch should say more about it is the editor's.
- ``adoption``: a recommended arm is a candidate (the snapshot has a control and it is not that arm), and the
  evidence for switching to it is short: the snapshot asks no question of
  any aspect; or a guardrail the pipeline read on it is breached
  (:func:`~threetears.evals.analysis.analyst.analyses.breached_guardrails`); or its standing on the asked aspects is
  not shown no worse (:func:`~threetears.evals.analysis.report.call.asked_standing`) with a floor not held
  (:func:`~threetears.evals.analysis.report.call.floors_not_held`): it is shown better on no asked aspect
  (:func:`~threetears.evals.analysis.report.call.shown_better`, which sets aside an improvement read by a judge not
  calibrated, and the sentence names it), or a floor read broken caps it though it is shown better.
- ``settled_loss_unasked``: a recommended candidate's reading on an aspect the campaign does not ask about is a loss
  settled past the aspect's margin: its interval lies wholly at or below minus the margin. It is the other side of
  #980's open caveat (``unsettled:<aspect>``, an interval that allows a loss past the margin and a change short of
  it): code's decision never reads an unasked aspect, so no caveat carries a settled loss there.
- ``undecided_implied``: an option a gate has no figure for somewhere is undecided
  (:func:`~threetears.evals.analysis.report_margins.undecided_arms`), and its figure over every case misses the line,
  so if the places split the cases between them at least one place misses too; and no figure key in the document
  names that read (a key whose path holds the option's arm beside the criterion or the measure it reads).
  ``options_dominance`` hands the same inference to the analyst, labelled inferred; a document that cites the read
  answers it, as a cited key answers a warning.
- ``count_in_words``: prose writes a count as words with no figure key: one count word (``zero`` to ``twenty``, as
  the ``words`` filter spells counts) or key, then ``of``, then another, where at least one of the two is a bare word
  (``four of five``, ``two of the three``). That is a count a reader reads as a number. A lone count word (``one
  arm``) reads as an article or a name, and is not one; nor is ``one`` before ``of``, which picks an item (``the only
  one of {n_candidates|words} configurations``).
- ``arm_not_named``: a page-one entry cites figures of two arms or more, or of any where page one compares several
  candidates, and names none of them as the page does, by key or by the name in its text ("61% of trials passed, against
  88%"). It reads keys and names alone, so an entry that tells the arms apart in words of its own holds it too: whether
  a reader can tell whose each figure is, is the editor's. One fact per entry.
- ``condition_no_clause``: an open caveat's ``material_if`` finishes no "which matters if", which is how the page says it
  (:func:`~threetears.evals.analysis.report.doc_page.caveats.reads_as_condition`): it says what the caveat bears on
  ("only for the lean"), or states a fact. The page prints it as a remark beside the caveat, and never under "What would
  change this". One fact per caveat.
- ``caveat_not_carried``: code attaches a caveat to a contrast a claim's evidence reads (a confound the contrast
  names, as ``caveats_list`` ids it: ``confound:<dimension>``, or ``apparatus:<dimension>`` where the apparatus
  confound is that dimension), and neither the claim nor the confidence carries it. A claim's evidence reads a
  contrast when one of its blocks reads the contrast's measure for its arm (the query names the measure, or reads the
  ``contrasts`` source with no measure named; it names the arm or every arm; it names the contrast's aspect or none),
  or a figure key in the claim's text or a caption names the contrast's arm and measure. A block reading every reading
  of an aspect does not name a contrast's measure, so it reads none; the editor's rubric (a finding called immune while
  a caveat on its evidence could move it is a must_fix) covers what this fact does not. A method-reach caveat landed
  on a Method term is carried too (it may land in Method alone). One fact per claim, contrast and caveat. Whether the
  caveat could move the claim, and which way, is the editor's.
- ``cost_served_by``: the document's prose compares costs: a field cites figure keys reading the costs of two arms or
  more (:func:`~threetears.evals.analysis.report.figure_keys.cost_arms`: a money figure's arms, a ratio of costs' with
  the control it is on, every arm for a range over them). The fact states, for each arm compared, the providers its
  pricing names as serving its model calls (``ScoreboardRow.pricing.providers``), and that the rest were not recorded
  where only part were (``providers_in_part``), or that none was recorded, or that the input states no pricing for it, and the tools its cost spent on apart from them (``tool_providers``). A cost is the
  provider routing's, not the model's alone (owner, 2026-10-25, restated 2026-10-29), so a cost compared between models
  names who served each; whether the text does is the editor's, never this fact's. One fact for the document, naming
  the fields that compare costs and each arm they compare once, in the input's order: the routing is an arm's, not a
  field's.
- ``cost_unexplained``, or ``cost_split``: the document compares an arm's cost with the control's: a field reading both
  costs or a key reading the change between them, or page one's table comparing production cost. The fact always states what the input holds of what the gap is made of, by aspect,
  so a cause the text names is read beside it: the share its tools are and the share its own calls are, or each one's
  change in dollars where the gap has no shares; or that the input holds no split, so it is not known. It is
  ``cost_unexplained`` where the document cites no key of what the arm's cost is made of
  (``aspects.<aspect>.cost_source.<arm>.``), and ``cost_split`` where it cites one: one source cited is not the gap
  explained. An arm whose cost luck alone could easily set apart on every aspect has no gap to explain, and is no part of
  either. One fact of each kind for the document.
- ``cost_at_set_rate``: page one gives an arm's cost as a multiple of the control's, by a key or in
  its comparison table, some of that cost is a paid tool
  priced at a rate the team set (:func:`~threetears.evals.analysis.report.keys.cost_sources.set_rate_tools`), and page
  one does not cite the multiple without it; whether it says so in words is the editor's. The fact names the tools and states that multiple on each
  aspect holding one: a rate somebody chose moves the headline's number the day they choose another.
- ``clear_difference_unsaid``: an arm the document compares (on page one, else by a figure key) or recommends differs
  from the control with luck of 1% or less on a measure outside the ones the question is decided on
  (``ReportInput.exploratory``, ``ReportInput.descriptive``), and the document neither cites that measure on that aspect
  by key nor draws it in a block or in page one's table. The few luck would give least often are named and the rest counted, an asked
  aspect's first; two measures that moved alike on the same arm and aspect (one the other's complement) are one
  difference, and so is one measure on several aspects. What it cost to measure the arm is no difference of the arm.
  One fact per arm. A difference the document names only in ``omitted`` is a fact of its own at that entry, carrying the
  reason written there: whether the reason holds for so large a difference is the editor's.
- ``aim_not_compared``: the runs recorded measures no arm is compared on (``ReportInput.caveats.not_compared``), and page
  one cites none of them by its key (``not_compared.<measure>``), the only way a document names one. The fact states what
  the campaign set out to learn, its question else its behaviour, and names them, with what page one's table does compare,
  which may be the question's own measure. Whether one of them is the measure the
  campaign was run for, so that page one has to say its question can't be answered, is the editor's.
- ``untagged_difference``: the luck of what the prose says, wherever the prose does not print it. The one fact states
  every row page one compares, each with what its luck makes of it, which is what the headline is read against; then each
  field above the appendix whose keys read a comparison's figures (its change, an arm's value on a compared measure, a
  cost's multiple), one that is not shown, and neither its luck nor its verdict, with that luck; then the fields that
  read no comparison at all. It reads keys alone, never words, so it holds in any language: whether a sentence claims
  more or less than its luck supports is the editor's. The conditions a caveat is open on claim nothing, and are not read.
- ``high_over_open``: the confidence's form is ``high_if_immaterial``, so the page's confidence line reads "High",
  conditional, above caveats the confidence leaves open: each one listed with its ``material_if`` and none of them one
  code proves immaterial (an open caveat carries no ``checked``). One fact for the confidence, naming how many and
  which. Code writes the form's words and checks only that the form matches its caveats (invariant 4); whether a high
  stands over these caveats, each clause saying what would make it matter and why the call holds until then, is the
  editor's, and the editor's rubric makes a high that does not stand a must_fix.

**What a fact is.** An :class:`EditorFact` is ``{kind, path, fact, figures}``. ``path`` is the document field the fact
is about (``recommends[0]``, ``decision[2]``, ``claims[1].text``), or empty for the document as a whole. ``fact`` is the
sentence, every figure in it written as the page writes its key; ``figures`` are those keys' paths, in the order the
sentence cites them, so the editor can read each with its tools. A sentence is built from parts, text and the keys
this module builds, and each key is written out on its own: a name the snapshot holds is text, never read for a key,
so a brace in a label, a name or an id is written as it is and never raises. The sentences are short, since the editor's user
message carries them all.

**Every condition is on data.** Nothing here reads ``story``, a slot's word other than Watch's, a claim's weight or the
eval's kind or shape. Each fact reads the snapshot's figures and what the document names: its ``recommends``, its
Watch entries and its prose. So the facts are byte-identical when only ``story`` changes.

**An arm the snapshot does not hold.** The document's validity
(:func:`~threetears.evals.kernel.report_doc.report_doc_validity`) refuses a recommended arm the snapshot does not
hold, before the invariants run. The facts never refuse, so they read such an arm as one code says nothing about: no
gate, warning, adoption or settled-loss fact names it, and the call fact writes its id as the document does.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from threetears.evals.analysis.analyst.analyses import (
    Dominance,
    GateRead,
    breached_guardrails,
    dominance,
    gate_reads,
)
from threetears.evals.analysis.analyst.cited import cite
from threetears.evals.analysis.analyst.facts import confound_caveat_id, contrast_key
from threetears.evals.analysis.bundle.schema import FLOOR_COST_MEASURE, TRIAL_PASS_NAME
from threetears.evals.analysis.costs import PER_THOUSAND_FACTORS
from threetears.evals.analysis.errors import UnresolvableReference
from threetears.evals.analysis.report.keys.cost_sources import set_rate_tools
from threetears.evals.analysis.report.keys.figure import Figure
from threetears.evals.analysis.report_margins import higher_is_better
from threetears.evals.analysis.report.keys.names import page_arm_names, reader_name
from threetears.evals.analysis.report.keys.resolve import cost_arms, format_figure, key_subjects, resolve
from threetears.evals.analysis.report.keys.weakest import WEAKEST_PREFIX
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.doc_page.words import PASS_RATE_NAME
from threetears.evals.analysis.report.luck_words import could_be_chance
from threetears.evals.analysis.report.number_forms.fixed import FixedForms
from threetears.evals.analysis.report.parts.appendix_words import listed
from threetears.evals.analysis.report.doc_page.caveats import reads_as_condition
from threetears.evals.analysis.report.doc_page.compare import compared_with
from threetears.evals.analysis.report.doc_page.words import STRIP_TITLES
from threetears.evals.analysis.report.keys.luck import contrast_luck, read_against, read_from
from threetears.evals.analysis.report.call import (
    asked_standing,
    control_arm,
    floors_not_held,
    report_caveats,
    shown_better,
)
from threetears.evals.analysis.report_input import Aspect, Contrast, Criterion, Reading, ReportInput
from threetears.evals.analysis.report_margins import Margin, lead_aspect, weakest_margin
from threetears.evals.kernel.report_doc import Claim, ReportDoc, report_doc_prose
from threetears.evals.kernel.chart_query import ChartQuery
from threetears.evals.kernel.metrics import MEASURING_SPEND_MEASURES

#: The names with a caller outside this module: the writing loop's editor turn, whose user message carries the facts.
#: ``EditorFact`` and ``EditorFactKind`` join them with their first production caller outside this module.
__all__ = ["editor_facts"]

#: What a fact is about, one word per fact this module computes, in the order :func:`editor_facts` lists them.
EditorFactKind = Literal[
    "gate_failed",
    "warning_unanswered",
    "call_vs_dominance",
    "weakest_not_in_watch",
    "adoption",
    "settled_loss_unasked",
    "undecided_implied",
    "count_in_words",
    "arm_not_named",
    "condition_no_clause",
    "caveat_not_carried",
    "cost_served_by",
    "cost_unexplained",
    "cost_split",
    "cost_at_set_rate",
    "clear_difference_unsaid",
    "aim_not_compared",
    "untagged_difference",
    "high_over_open",
]


class EditorFact(BaseModel):
    """One computed truth about a report document on its snapshot, for the editor to weigh; never a verdict."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: EditorFactKind = Field(description="What the fact is about.")
    path: str = Field(
        description="The document field it is about (`recommends[0]`, `decision[2]`, `claims[1].text`); empty for "
        "the document as a whole."
    )
    fact: str = Field(
        min_length=1, description="The fact, in one sentence, its figures written as the page writes them."
    )
    figures: list[str] = Field(description="The figure keys the sentence cites, by path, in its order; may be empty.")


def editor_facts(doc: ReportDoc, report_input: ReportInput) -> list[EditorFact]:
    """Every interpretive fact code computes about a report document on its snapshot (this module's facts).

    :param doc: The document, as the model accepts it; its validity is not required.
    :param report_input: The report input of the snapshot it was written from.
    :return: Each fact, kinds in this module's order, then in document order; empty when none holds.
    """
    arms = {arm.id for arm in report_input.arms}
    recommended = [(f"recommends[{index}]", arm) for index, arm in enumerate(doc.recommends) if arm in arms]
    keys = _cited_keys(doc)
    options = dominance(report_input)
    facts: list[EditorFact] = []
    facts += [fact for path, arm in recommended for fact in _gate_facts(report_input, path, arm)]
    facts += [fact for path, arm in recommended for fact in _warning_facts(report_input, path, arm, keys)]
    facts += _call_facts(doc, report_input, options)
    facts += _weakest_facts(doc, report_input)
    facts += [fact for path, arm in recommended for fact in _adoption_facts(report_input, path, arm)]
    facts += [fact for path, arm in recommended for fact in _settled_loss_facts(report_input, path, arm)]
    facts += _undecided_facts(doc, report_input, options, keys)
    facts += _count_facts(doc)
    facts += _whose_facts(doc, report_input)
    facts += _condition_facts(doc)
    facts += _caveat_facts(doc, report_input)
    facts += _served_facts(doc, report_input)
    facts += _cost_facts(doc, report_input, keys)
    facts += _set_rate_facts(doc, report_input)
    facts += _unsaid_facts(doc, report_input, keys)
    facts += _aim_facts(doc, report_input)
    facts += _untagged_facts(doc, report_input)
    facts += _high_facts(doc, report_input)
    return facts


# --- writing a fact ------------------------------------------------------------------------------------------------

#: A figure key as prose holds it: one pair of single braces, its path before any filter.
_KEY = re.compile(r"\{([^{}|]*)(?:\|[^{}]*)?\}")


@dataclass(frozen=True)
class _Key:
    """A figure key a fact's sentence cites, built here from what the input holds: its path, with no filter."""

    path: str


#: One part of a fact's sentence: text written as it is, or a key written as the page writes it.
_Part = str | _Key


def _fact(kind: EditorFactKind, path: str, parts: Sequence[_Part], report_input: ReportInput) -> EditorFact:
    """A fact from its sentence's parts: each text as it is, each key written out on its own and listed by path.

    The text is never read for keys, so a name the input holds that carries a brace (a label, a task's or aspect's
    name, a floor's key) is written as it is, and ``figures`` holds exactly the keys built here, each of which names
    something the input holds.
    """
    return EditorFact(
        kind=kind,
        path=path,
        fact="".join(_written(part, report_input) if isinstance(part, _Key) else part for part in parts),
        figures=[part.path for part in parts if isinstance(part, _Key)],
    )


def _written(key: _Key, report_input: ReportInput) -> str:
    """A key as the page writes it, with no filter (:func:`~threetears.evals.analysis.analyst.cited.cite`'s
    ``reads``): resolved by its path alone, never parsed out of braces, so an id that carries a brace reads too."""
    return cite(key.path, report_input).reads


def _arm(arm: str) -> _Key:
    """An arm as a fact cites it: its key, which the page writes as its name and tag."""
    return _Key(f"arm:{arm}")


def _bounded(name: str, path: str) -> bool:
    """Whether a key's path holds a name as whole dotted parts: at its start or after a dot, and before a dot or its
    end. Ids carry dots, so a name is matched whole, never split."""
    return re.search(rf"(?:^|\.){re.escape(name)}(?:\.|$)", path) is not None


# --- the keys a document cites -------------------------------------------------------------------------------------


def _cited_keys(doc: ReportDoc) -> list[str]:
    """The path of every figure key the document's prose cites, as written; whether each resolves is invariant 1's."""
    return [match.group(1) for _, text in report_doc_prose(doc) for match in _KEY.finditer(text)]


# --- a recommended arm and the gates -------------------------------------------------------------------------------


def _place(report_input: ReportInput, read: GateRead) -> str:
    """Where a gate read sits, for a sentence: nothing overall, a task by its reader name, a cell as its key names it."""
    if read.place is None:
        return ""
    if any(task.id == read.place for task in report_input.tasks):
        return f" in {reader_name('task', read.place, report_input)}"
    return f" in cell {read.place}"


def _gate_facts(report_input: ReportInput, path: str, arm: str) -> Iterator[EditorFact]:
    for read in gate_reads(report_input, arm, "fail"):
        threshold, figure = read.figures[0], read.figures[1]
        kind = next(criterion.kind for criterion in report_input.criteria if criterion.id == read.criterion)
        name = reader_name("criterion", read.criterion, report_input)
        parts: list[_Part] = [
            "Recommended ",
            _arm(arm),
            f" misses the declared {kind} {name}{_place(report_input, read)}: ",
            _Key(figure.key),
            " against ",
            _Key(threshold.key),
            ".",
        ]
        yield _fact("gate_failed", path, parts, report_input)


# --- a recommended arm and the warnings code raises on it -----------------------------------------------------------


@dataclass(frozen=True)
class _Warning:
    """One warning code raises on an arm, named by what it is about in the report input's ids.

    - ``floor_broken`` and ``floor_unclear``: ``aspect`` is the floor's aspect, ``name`` its ``floor`` key.
    - ``behind_on``: ``aspect`` is where another arm is shown better, ``name`` that arm's id.
    - ``bar_missed``: ``aspect`` is the bar's aspect, ``name`` its measure key.
    """

    kind: Literal["floor_broken", "floor_unclear", "behind_on", "bar_missed"]
    aspect: str
    name: str


def _raised_warnings(report_input: ReportInput, arm: str) -> list[_Warning]:
    """Every warning code raises on an arm, each once: floors first, then pair readings, then bars."""
    raised: dict[_Warning, None] = {}
    for floor in report_input.floors:
        if floor.arm == arm and floor.status == "broken":
            raised.setdefault(_Warning("floor_broken", floor.aspect, floor.floor))
        elif floor.arm == arm and floor.status == "unclear":
            raised.setdefault(_Warning("floor_unclear", floor.aspect, floor.floor))
    for aspect in report_input.aspects:
        for pair in aspect.pairs:
            if arm in pair.arms and pair.ahead is not None and pair.ahead != arm:
                raised.setdefault(_Warning("behind_on", aspect.id, pair.ahead))
    for bar in report_input.bars:
        if bar.arm == arm and bar.status == "missed":
            raised.setdefault(_Warning("bar_missed", bar.aspect, bar.measure))
    return list(raised)


def _names_warning(key: str, warning: _Warning, arm: str) -> bool:
    """Whether a cited key's path names a warning's figure: a floor's by its key, a pair's by the other arm, a bar's
    by its measure, each beside the arm."""
    return _bounded(arm, key) and _bounded(warning.name, key)


def _warning_said(report_input: ReportInput, warning: _Warning) -> list[_Part]:
    """What a warning says, in a sentence's parts: its floor's key, the arm shown better or the bar's measure as written."""
    aspect = _aspect_name(report_input, warning.aspect)
    if warning.kind == "behind_on":
        # A pair names an arm ahead only where its luck shows it better, never where it is likely better and not shown.
        return [_arm(warning.name), f" is shown better than it on {aspect}"]
    if warning.kind == "bar_missed":
        return [f"it misses the bar on {warning.name} on {aspect}"]
    return [f"floor {warning.name} on {aspect} reads {warning.kind.removeprefix('floor_')}"]


def _warning_facts(report_input: ReportInput, path: str, arm: str, keys: Sequence[str]) -> Iterator[EditorFact]:
    for warning in _raised_warnings(report_input, arm):
        if any(_names_warning(key, warning, arm) for key in keys):
            continue
        parts: list[_Part] = [
            f"Code raises {warning.kind} on recommended ",
            _arm(arm),
            ": ",
            *_warning_said(report_input, warning),
            ". No figure key in the document names it.",
        ]
        yield _fact("warning_unanswered", path, parts, report_input)


def _aspect_name(report_input: ReportInput, aspect: str) -> str:
    """An aspect's reader name; a read may name an aspect the input holds no record for, which reads by its id."""
    if any(held.id == aspect for held in report_input.aspects):
        return reader_name("aspect", aspect, report_input)
    return aspect


# --- the call and code's -------------------------------------------------------------------------------------------

#: How code's modes read in a sentence.
_MODE_WORDS = {"decide": "a decision", "tradeoff": "a tradeoff", "no_call": "no call"}


def _arms_said(arms: Sequence[str], held: set[str]) -> list[_Part]:
    """Arms as a sentence names them: each held one by its key, any other by its id as the document wrote it."""
    if not arms:
        return ["no arm"]
    parts: list[_Part] = []
    for index, arm in enumerate(arms):
        parts += [", "] if index else []
        parts += [_arm(arm) if arm in held else f"`{arm}`"]
    return parts


def _call_facts(doc: ReportDoc, report_input: ReportInput, options: Dominance) -> Iterator[EditorFact]:
    call = options.code_call
    dominant = [arm.removeprefix("arm:") for arm in call.dominant]
    held = {arm.id for arm in report_input.arms}
    code: list[_Part]
    if len(dominant) == 1:
        if list(doc.recommends) == dominant:
            return
        code = [_arm(dominant[0]), " as the one option dominating"]
    elif "decide" not in call.modes and doc.recommends:
        modes = " or ".join(_MODE_WORDS[mode] for mode in call.modes)
        code = [f"code's call as {modes}, with no one option at least as good as every other, cost weighed"]
        for row in options.survivors:
            if row.dominated_by:
                over = [arm.removeprefix("arm:") for arm in row.dominated_by]
                code += ["; pair by pair, ", *_arms_said([row.arm.removeprefix("arm:")], held)]
                code += [" is dominated by ", *_arms_said(over, held)]
    else:
        return
    parts: list[_Part] = [
        "options_dominance reads ",
        *code,
        "; the document recommends ",
        *_arms_said(doc.recommends, held),
        ".",
    ]
    yield _fact("call_vs_dominance", "recommends", parts, report_input)


# --- the weakest margin and Watch ----------------------------------------------------------------------------------


def _line_names(margin: Margin) -> list[str]:
    """What a key's path may name a margin's line by: the criterion and its measure, the aspect, or the floor's key."""
    return [name for name in (margin.source, margin.measure, margin.aspect) if name]


def _names_weakest(key: str, margin: Margin) -> bool:
    if key.startswith(WEAKEST_PREFIX):
        return True
    return _bounded(margin.arm, key) and any(_bounded(name, key) for name in _line_names(margin))


#: How the weakest margin reads in a sentence, by its keys.
_WEAKEST_SAID: tuple[_Part, ...] = (
    _Key("weakest.arm"),
    ", ",
    _Key("weakest.value"),
    " against ",
    _Key("weakest.criterion"),
    " at ",
    _Key("weakest.threshold"),
    ", a gap of ",
    _Key("weakest.margin"),
)


def _weakest_facts(doc: ReportDoc, report_input: ReportInput) -> Iterator[EditorFact]:
    margin = weakest_margin(report_input)
    if margin is None:
        return
    watch = [(f"decision[{index}]", entry.text) for index, entry in enumerate(doc.decision) if entry.slot == "watch"]
    cited = [match.group(1) for _, text in watch for match in _KEY.finditer(text)]
    if any(_names_weakest(key, margin) for key in cited):
        return
    where = "no Watch entry cites a key naming it" if watch else "the decision block has no Watch entry"
    whose = "an arm the document recommends" if margin.arm in doc.recommends else "no arm the document recommends"
    # A margin read on an interval names the interval it is read on, plain or multiplicity-corrected.
    read_on: list[_Part] = [", read on ", _Key("weakest.interval")] if margin.kind != "criterion" else []
    parts = ["The weakest margin is ", *_WEAKEST_SAID, *read_on, f", on {whose}; {where}."]
    yield _fact("weakest_not_in_watch", watch[0][0] if watch else "decision", parts, report_input)


# --- switching to a candidate --------------------------------------------------------------------------------------


def _adoption_facts(report_input: ReportInput, path: str, arm: str) -> Iterator[EditorFact]:
    control = control_arm(report_input)
    if control is None or arm == control:
        return
    asked = [aspect for aspect in report_input.aspects if aspect.asked]
    named: list[_Part] = ["Recommended ", _arm(arm), " is a candidate against ", _arm(control)]
    if not asked:
        said = "the snapshot asks no question of any aspect, so no reading is confirmatory"
    elif breached := breached_guardrails(report_input, arm):
        said = f"it breached the guardrail on {', '.join(breached)}"
    elif (held := asked_standing(report_input)[arm]).standing == "not_shown_no_worse" and (
        open_floors := floors_not_held(report_input, arm, asked)
    ):
        if shown_better(report_input, arm):
            better = "it is shown better, but a floor read broken on an asked aspect caps its standing"
        else:
            better = "no confirmatory reading shows it better and no contrast on an asked aspect shows it improved"
            if held.set_aside:
                dimensions = ", ".join(repr(dimension) for dimension in held.set_aside)
                better += f" save on {dimensions}, whose judge is not calibrated, so it is set aside"
        said = f"{better}, and it is not shown no worse: {'; '.join(open_floors)}"
    else:
        return
    yield _fact("adoption", path, [*named, f"; {said}."], report_input)


# --- a settled loss on an aspect nobody asked about ----------------------------------------------------------------


def _settled_loss(aspect: Aspect, reading: Reading) -> bool:
    """Whether a reading is a loss settled past its margin: its interval wholly at or below minus the margin."""
    margin = reading.margin if reading.margin is not None else aspect.margin
    if margin is None or reading.within_interval is None:
        return False
    return float(reading.within_interval[1]) <= -float(margin)


def _settled_loss_facts(report_input: ReportInput, path: str, arm: str) -> Iterator[EditorFact]:
    if arm == control_arm(report_input):
        return
    for aspect in report_input.aspects:
        if aspect.asked:
            continue
        for reading in aspect.readings:
            if reading.arm != arm or not _settled_loss(aspect, reading):
                continue
            prefix = f"aspects.{aspect.id}"
            margin = f"{prefix}.reading.{arm}.margin" if reading.margin is not None else f"{prefix}.margin"
            parts: list[_Part] = [
                "Recommended ",
                _arm(arm),
                f"'s reading on {reader_name('aspect', aspect.id, report_input)}, which the campaign does not ask "
                "about, is a loss settled past the margin: its interval, ",
                _Key(f"{prefix}.reading.{arm}.interval"),
                " points, lies wholly at or below minus the margin of ",
                _Key(margin),
                " points.",
            ]
            yield _fact("settled_loss_unasked", path, parts, report_input)


# --- options a gate has no figure for ------------------------------------------------------------------------------


def _names_undecided(key: str, arm: str, criterion: Criterion) -> bool:
    """Whether a cited key's path names an undecided read: the arm, beside the criterion or the measure it reads."""
    return _bounded(arm, key) and (_bounded(criterion.id, key) or _bounded(criterion.measure, key))


def _undecided_facts(
    doc: ReportDoc, report_input: ReportInput, options: Dominance, keys: Sequence[str]
) -> Iterator[EditorFact]:
    recommended = {arm: f"recommends[{index}]" for index, arm in enumerate(doc.recommends)}
    criteria = {criterion.id: criterion for criterion in report_input.criteria}
    for row in options.undecided:
        arm = row.arm.removeprefix("arm:")
        for implied in row.implied:
            if any(_names_undecided(key, arm, criteria[implied.criterion]) for key in keys):
                continue
            threshold, figure = implied.figures[0], implied.figures[1]
            name = reader_name("criterion", implied.criterion, report_input)
            parts: list[_Part] = [
                _arm(arm),
                f" is undecided on {name}, which has no figure for it at some place it reads; its figure over every "
                "case, ",
                _Key(figure.key),
                ", misses ",
                _Key(threshold.key),
                ", so if the places split the cases at least one misses too (inferred, not stated). No figure key in "
                "the document names it.",
            ]
            yield _fact("undecided_implied", recommended.get(arm, ""), parts, report_input)


# --- counts written as words ---------------------------------------------------------------------------------------

#: The count words, as the ``words`` filter spells a count from zero to twenty: the one vocabulary, read off it. A
#: count is no measure's figure and reads off no page, so it is spelled in an off-page surface's forms.
_COUNT_WORDS = tuple(
    format_figure(
        Figure(path="count", kind="number", value=float(count), scale="count"), ("words",), forms=PageForms.off_page()
    )
    for count in range(21)
)

#: What stands in for a figure key once prose is read for counts: no word character, so it bounds the words beside it.
_KEY_MARK = "\x00"

#: The count word that, before ``of``, picks one item rather than counting (``the only one of``, ``one of them``).
_PICKS_ONE = _COUNT_WORDS[1]

#: A count written ``<count> of [the] <count>``, either side a count word or a key, longest words first; ``one`` is no
#: count before ``of``.
_RATIO = re.compile(
    r"(?<![\w-])(?P<first>{first}|{mark}) of (?:the )?(?P<second>{words}|{mark})(?![\w-])".format(
        first="|".join(sorted(set(_COUNT_WORDS) - {_PICKS_ONE}, key=len, reverse=True)),
        words="|".join(sorted(_COUNT_WORDS, key=len, reverse=True)),
        mark=_KEY_MARK,
    ),
    re.IGNORECASE,
)


def _count_facts(doc: ReportDoc) -> Iterator[EditorFact]:
    for path, text in report_doc_prose(doc):
        masked = _KEY.sub(_KEY_MARK, text)
        for match in _RATIO.finditer(masked):
            if match.group("first") == _KEY_MARK and match.group("second") == _KEY_MARK:
                continue
            written = match.group(0).replace(_KEY_MARK, "{…}")
            yield EditorFact(
                kind="count_in_words",
                path=path,
                fact=f'The text writes the count "{written}" in words, with no figure key for it.',
                figures=[],
            )


def _condition_facts(doc: ReportDoc) -> Iterator[EditorFact]:
    for index, caveat in enumerate(doc.confidence.caveats):
        if caveat.material_if is not None and not reads_as_condition(caveat.material_if):
            yield EditorFact(
                kind="condition_no_clause",
                path=f"confidence.caveats[{index}].material_if",
                fact=f'What the document writes as the condition of {caveat.id} does not finish "which matters if", so the '
                f'page prints it as a remark beside the caveat, and "{STRIP_TITLES["change"]}" passes it over.',
                figures=[],
            )


def _whose_facts(doc: ReportDoc, report_input: ReportInput) -> Iterator[EditorFact]:
    names = page_arm_names(report_input)
    several = len(_compared(doc)[0]) > 1
    for index, entry in enumerate(doc.decision):
        cited: dict[str, None] = {}
        # prose-canary: allow — reads the typed figure keys an entry holds; the editor, told of it, judges the words
        for match in _KEY.finditer(entry.text):
            if _resolves(match.group(1), report_input):
                cited.update(dict.fromkeys(key_subjects(match.group(1), report_input).arms))
        said = f"{entry.title or ''} {entry.text}"
        # A key's path holds its arm's id, which is no name a reader sees.
        typed = _KEY.sub("", said)
        if any(f"{{arm:{arm}}}" in said or names[arm] in typed for arm in cited):
            continue
        if len(cited) > 1 or (cited and several):
            whose = [part for arm in cited for part in (" and ", _arm(arm))][1:]
            parts = ["The entry gives figures of ", *whose, ", and names no arm by the page's name for it."]
            yield _fact("arm_not_named", f"decision[{index}].text", parts, report_input)


# --- a caveat code attaches to a contrast a claim reads ------------------------------------------------------------


def _block_reads(query: ChartQuery, contrast: Contrast) -> bool:
    """Whether a block's query reads a contrast's measure for its arm, on its aspect or none."""
    measure = contrast.measure in query.measures or (query.source == "contrasts" and not query.measures)
    arm = not query.arms or contrast.arm in query.arms
    aspect = not query.aspect or query.aspect == contrast.aspect
    return measure and arm and aspect


def _claim_reads(claim: Claim, contrast: Contrast) -> bool:
    """Whether a claim's evidence reads a contrast: a block reading it, or a key in its text or a caption naming its
    arm and measure."""
    if any(_block_reads(evidence.query, contrast) for evidence in claim.evidence):
        return True
    texts = [claim.text, *(evidence.caption for evidence in claim.evidence)]
    keys = [match.group(1) for text in texts for match in _KEY.finditer(text)]
    return any(_bounded(contrast.arm, key) and _bounded(contrast.measure, key) for key in keys)


def _measure_said(report_input: ReportInput, measure: str) -> str:
    """A contrast's measure, for a sentence: its reader name where the input holds the measure or judged dimension,
    else its key."""
    if measure in report_input.measures:
        return reader_name("measure", measure, report_input)
    if measure in report_input.judged:
        return reader_name("judged", measure, report_input)
    return f"`{measure}`"


def _resolves(path: str, report_input: ReportInput) -> bool:
    """Whether a key the fact would cite reads on the input; one that does not is left out of the sentence."""
    try:
        cite(path, report_input)
    except UnresolvableReference:
        # NOSILENT: an expected condition, not a fault: a contrast's measure the key grammar cannot name (or a figure
        # the input leaves unstated) is written in words, never as a key, so the fact still never refuses.
        return False
    return True


def _contrast_said(report_input: ReportInput, contrast: Contrast) -> list[_Part]:
    """A contrast as a sentence cites it: its arm and measure, then its change and interval by key where both read."""
    said: list[_Part] = [_arm(contrast.arm), f"'s contrast on {_measure_said(report_input, contrast.measure)}"]
    prefix = contrast_key(report_input, contrast)
    delta, interval = _Key(f"{prefix}.delta"), _Key(f"{prefix}.interval")
    if all(_resolves(key.path, report_input) for key in (delta, interval)):
        said += [", ", delta, " (", interval, ")"]
    return said


def _caveat_facts(doc: ReportDoc, report_input: ReportInput) -> Iterator[EditorFact]:
    assigned = report_caveats(report_input)
    method_reach = {caveat.id for caveat in assigned if caveat.reach == "method"}
    in_method = {caveat for item in doc.method for caveat in item.caveats if caveat in method_reach}
    carried_anywhere = {caveat.id for caveat in doc.confidence.caveats} | in_method
    ids = {caveat.id for caveat in assigned}
    for index, claim in enumerate(doc.claims):
        carried = carried_anywhere | set(claim.caveats)
        for contrast in report_input.contrasts:
            if not contrast.confounds or not _claim_reads(claim, contrast):
                continue
            for dimension in dict.fromkeys(contrast.confounds):
                caveat = confound_caveat_id(assigned, dimension)
                if caveat not in ids or caveat in carried:
                    continue
                parts: list[_Part] = [
                    f"The evidence of claim {claim.id} reads ",
                    *_contrast_said(report_input, contrast),
                    f", and code attaches caveat `{caveat}` to that contrast; neither the claim nor the confidence "
                    "carries it.",
                ]
                yield _fact("caveat_not_carried", f"claims[{index}].caveats", parts, report_input)


# --- who served the model calls of an arm whose cost the text cites ------------------------------------------------


def _cost_arms(text: str, report_input: ReportInput) -> list[str]:
    """The arms whose cost a prose field's keys read (:func:`~threetears.evals.analysis.report.figure_keys.cost_arms`:
    a money figure's arms, a ratio of costs' with the control it is on), in the input's order."""
    named: set[str] = set()
    for match in _KEY.finditer(text):
        try:
            named.update(cost_arms(match.group(1), report_input))
        except UnresolvableReference:
            # NOSILENT: an expected condition, not a fault: a key that does not read is invariant 1's to refuse; this
            # fact reads only what resolves, and never refuses.
            continue
    return [arm.id for arm in report_input.arms if arm.id in named]


def _served_said(report_input: ReportInput, arm: str) -> list[_Part]:
    """An arm, then who served its model calls as its pricing names them, and the tools its cost spent on apart from
    them: ``A (B), its model calls served by DeepInfra, with tool spend at searxng``."""
    row = report_input.scoreboard.get(arm)
    pricing = row.pricing if row is not None else None
    if pricing is None:
        return [_arm(arm), ", whose pricing the input does not state"]
    served = ", ".join(pricing.providers)
    if not served:
        routing = ", the provider of its model calls not recorded"
    elif pricing.providers_in_part:
        routing = f", its model calls served by {served} in part, the rest not recorded"
    else:
        routing = f", its model calls served by {served}"
    said: list[_Part] = [_arm(arm), routing]
    if pricing.tool_providers:
        said.append(f", with tool spend at {', '.join(pricing.tool_providers)}")
    return said


def _served_facts(doc: ReportDoc, report_input: ReportInput) -> Iterator[EditorFact]:
    compared: dict[str, None] = {}
    where: list[str] = []
    for path, text in report_doc_prose(doc):
        arms = _cost_arms(text, report_input)
        if len(arms) < 2:
            # One arm's cost alone compares nothing; an uplift reads the control's too, which makes two.
            continue
        where.append(path)
        compared.update(dict.fromkeys(arms))
    if not compared:
        return
    order = [arm.id for arm in report_input.arms if arm.id in compared]
    parts: list[_Part] = [f"The document compares costs ({', '.join(where)}) of "]
    for index, arm in enumerate(order):
        parts += ["; and of " if index else "", *_served_said(report_input, arm)]
    parts.append(".")
    yield _fact("cost_served_by", "", parts, report_input)


# --- a cost gap with no word on what it is made of -----------------------------------------------------------------


def _compared(doc: ReportDoc) -> tuple[list[str], list[str]]:
    """The arms and the measures page one's table compares with the control; none of either where it compares none."""
    compare = doc.compare
    return ([], []) if compare is None else (list(compare.arms), list(compare.measures))


def _gap_arms(text: str, report_input: ReportInput, control: str) -> set[str]:
    """The arms whose cost gap against the control a prose field reads: every arm whose cost it reads beside another's,
    and the arm of each key reading a change in cost."""
    arms = _cost_arms(text, report_input)
    named = set(arms) if len(arms) > 1 else set()
    for match in _KEY.finditer(text):
        try:
            figure = resolve(match.group(1), report_input)
            if figure.change and figure.scale in PER_THOUSAND_FACTORS:
                named.update(cost_arms(match.group(1), report_input))
        except UnresolvableReference:
            # NOSILENT: an expected condition, not a fault: a key that does not read is invariant 1's to refuse.
            continue
    return named - {control}


def _cost_apart(report_input: ReportInput, arm: str) -> bool:
    """Whether an arm's cost is apart from the control's by more than luck easily gives, on some aspect or on one where
    the input states no luck."""
    lucks = [c.luck for c in report_input.every_contrast if (c.arm, c.measure) == (arm, FLOOR_COST_MEASURE)]
    return not lucks or any(luck is None or not could_be_chance(luck) for luck in lucks)


def _made_of(report_input: ReportInput, arm: str) -> list[_Part]:
    """What an arm's cost gap is made of on each aspect holding it: its tools' share, then its own calls'; each one's
    change, with its luck, where the gap has no shares."""
    said: list[_Part] = []
    for aspect, arms in report_input.cost_sources.items():
        tools, own = (f"aspects.{aspect}.cost_source.{arm}.{source}" for source in ("tools", "candidate"))
        if arm not in arms:
            continue
        shares = [_Key(f"{tools}.gap_share"), _Key(f"{own}.gap_share")]
        changes = [_Key(f"{tools}.change"), _Key(f"{own}.change")]
        parts: list[_Part]
        if all(_resolves(key.path, report_input) for key in shares):
            parts = [
                " its tools, and the models they call, are ",
                shares[0],
                " of the gap and its own calls ",
                shares[1],
            ]
        elif all(_resolves(key.path, report_input) for key in changes):
            parts = [" no share of the gap can be stated; its tools, and the models they call, changed by ", changes[0]]
            parts += [*_luck_beside(f"{tools}.luck", report_input), " and its own calls by ", changes[1]]
            parts += _luck_beside(f"{own}.luck", report_input)
        else:
            continue
        said += ["; " if said else "", f"on {_aspect_name(report_input, aspect)}", *parts]
    return said


def _luck_beside(path: str, report_input: ReportInput) -> list[_Part]:
    return [" (luck ", _Key(path), ")"] if _resolves(path, report_input) else []


def _cost_facts(doc: ReportDoc, report_input: ReportInput, keys: Sequence[str]) -> Iterator[EditorFact]:
    base = report_input.base_arm
    if base is None:
        return
    control = base.id
    compared, measures = _compared(doc)
    where: dict[str, list[str]] = {}
    for path, text in report_doc_prose(doc):
        for arm in _gap_arms(text, report_input, control):
            where.setdefault(arm, []).append(path)
    for arm in compared if FLOOR_COST_MEASURE in measures else []:
        where.setdefault(arm, []).append("compare")
    sourced = [key for key in keys if _bounded("cost_source", key)]
    apart = [arm.id for arm in report_input.arms if arm.id in where and _cost_apart(report_input, arm.id)]
    cited = [arm for arm in apart if any(_bounded(arm, key) for key in sourced)]
    unsourced = [arm for arm in apart if arm not in cited]
    if unsourced:
        ending = ", and cites no figure of what the gap is made of"
        yield _cost_fact("cost_unexplained", unsourced, ending, where, report_input, control)
    if cited:
        yield _cost_fact("cost_split", cited, ", whose gap is made of this", where, report_input, control)


def _cost_fact(
    kind: EditorFactKind,
    arms: Sequence[str],
    ending: str,
    where: Mapping[str, Sequence[str]],
    report_input: ReportInput,
    control: str,
) -> EditorFact:
    paths = ", ".join(dict.fromkeys(path for arm in arms for path in where[arm]))
    parts: list[_Part] = [f"The document compares costs ({paths}) with what ", _arm(control), f" costs{ending}"]
    unheld: list[str] = []
    for arm in arms:
        made = _made_of(report_input, arm)
        if made:
            parts += ["; for ", _arm(arm), ", ", *made]
        else:
            unheld.append(arm)
    if unheld:
        parts += ["; the input holds no split of it for ", *_arms_said(unheld, set(unheld)), ", so it is not known"]
    return _fact(kind, "", [*parts, "."], report_input)


# --- a multiple resting on a rate the team set ---------------------------------------------------------------------

#: Where page one's prose sits in a document.
_PAGE_ONE = ("headline", "lede", "decision", "confidence", "flag", "also_tested")


def _set_rate_facts(doc: ReportDoc, report_input: ReportInput) -> Iterator[EditorFact]:
    said = [(path, text) for path, text in report_doc_prose(doc) if path.startswith(_PAGE_ONE)]
    keys = [(path, match.group(1)) for path, text in said for match in _KEY.finditer(text)]
    if any(key.endswith(".times_without") for _, key in keys):
        return
    compared, measures = _compared(doc)
    for arm in (held.id for held in report_input.arms):
        multiples = (f"multiples.{arm}.{FLOOR_COST_MEASURE}", f".contrast.{arm}.{FLOOR_COST_MEASURE}.multiple")
        cited = list(dict.fromkeys(path for path, key in keys if key.endswith(multiples)))
        # The comparison table prints each compared arm's cost as a multiple wherever it compares production cost.
        cited += ["compare"] if arm in compared and FLOOR_COST_MEASURE in measures else []
        on = {aspect: set_rate_tools(report_input, aspect, arm) for aspect in report_input.cost_sources}
        tools = sorted({tool for held in on.values() for tool in held})
        if not cited or not tools:
            continue
        parts: list[_Part] = [
            f"Page one ({', '.join(cited)}) says how many times the control's cost ",
            _arm(arm),
            f" costs, and cites no multiple without the paid tools in it ({', '.join(tools)}), which are priced at a rate "
            "the team set, not at what a provider charged",
        ]
        without = [
            (aspect, f"aspects.{aspect}.cost_source.{arm}.external.times_without") for aspect in on if on[aspect]
        ]
        held = [(aspect, key) for aspect, key in without if _resolves(key, report_input)]
        for index, (aspect, key) in enumerate(held):
            parts += [
                ", " if index else "; without them it is ",
                _Key(key),
                f" on {_aspect_name(report_input, aspect)}",
            ]
        yield _fact("cost_at_set_rate", "", [*parts, "."], report_input)


# --- a difference beyond luck the document says nothing of ----------------------------------------------------------

#: The luck at or under which a gap on what decides nothing is worth telling the editor of: a lead counts every measure read,
#: so at the 5% a gap is shown at some would come up on any campaign.
_RARELY: Final = 0.01
_RARELY_SAID: Final = FixedForms().share(_RARELY).text

#: The most differences one fact names; the rest are counted.
_UNSAID_NAMED = 3
#: What such differences are where a campaign is decided on others: worth citing, by the number, and as leads.
_LEADS_SAID = " Each is a lead: the campaign is not decided on it, and its luck is its own."


def _queries(doc: ReportDoc) -> list[ChartQuery]:
    return [evidence.query for claim in doc.claims for evidence in claim.evidence]


def _says(doc: ReportDoc, report_input: ReportInput, keys: Sequence[str], contrast: Contrast) -> bool:
    """Whether the document says anything of a contrast's measure on its aspect: a key naming it (on that aspect, or on
    none), or a block or page one's table drawing it. What an arm costs is said by any key reading its cost, whatever
    the key reads it from. Its name in ``omitted`` says it was seen, not what it was (:func:`_left_out`)."""
    if contrast.measure in _compared(doc)[1]:
        return True
    if contrast.measure == FLOOR_COST_MEASURE and any(
        contrast.arm in _cost_arms(text, report_input) for _, text in report_doc_prose(doc)
    ):
        return True
    others = [aspect.id for aspect in report_input.aspects if aspect.id != contrast.aspect]
    if any(
        _bounded(contrast.measure, key) and not any(key.startswith(f"aspects.{other}.") for other in others)
        for key in keys
    ):
        return True
    return any(contrast.measure in query.measures and _block_reads(query, contrast) for query in _queries(doc))


def _left_out(doc: ReportDoc, report_input: ReportInput, contrast: Contrast) -> int | None:
    """Which entry of ``omitted`` names a contrast's measure, by its place; None where none does."""
    names = {contrast.measure.casefold(), _measure_said(report_input, contrast.measure).casefold()}
    named = re.compile("|".join(rf"(?<!\w){re.escape(name)}(?!\w)" for name in sorted(names)))
    return next(
        (at for at, entry in enumerate(doc.omitted) if named.search(f"{entry.what} {entry.why}".casefold())), None
    )


def _unsaid(
    doc: ReportDoc, report_input: ReportInput, keys: Sequence[str], arm: str, base: str, asked: Collection[str]
) -> list[Contrast]:
    """An arm's differences from ``base`` that luck would rarely give (:data:`_RARELY`) and the document says nothing of, an
    asked aspect's first, then the least likely by luck.
    A difference said under one measure is said under every measure that moved exactly as it did."""
    decided = read_from(report_input, report_input.contrasts, base)
    leads = read_from(report_input, [*report_input.exploratory, *report_input.descriptive], base)
    held = [contrast for contrast in (*decided, *leads) if contrast.arm == arm]
    said = [contrast for contrast in held if _says(doc, report_input, keys, contrast)]
    rare = [
        contrast
        for contrast in leads
        if contrast.arm == arm
        and contrast.luck is not None
        and contrast.luck <= _RARELY
        and contrast.measure not in MEASURING_SPEND_MEASURES
        and not any(contrast is one or _same_move(contrast, one) for one in said)
    ]
    return sorted(rare, key=lambda contrast: (contrast.aspect not in asked, contrast.luck))


def _alike(contrasts: Sequence[Contrast]) -> list[list[Contrast]]:
    """One arm's contrasts, grouped by the difference they show: a measure's on every aspect together, with any measure
    that moved exactly as far, as unlikely by luck, on an aspect one of them is on. In the order given."""
    groups: list[list[Contrast]] = []
    for contrast in contrasts:
        same = next(
            (
                group
                for group in groups
                if any(contrast.measure == held.measure or _same_move(contrast, held) for held in group)
            ),
            None,
        )
        if same is None:
            groups.append([contrast])
        else:
            same.append(contrast)
    return groups


def _same_move(one: Contrast, other: Contrast) -> bool:
    """Whether two measures show one difference: on one aspect, exactly as far either way and exactly as unlikely by
    luck, as a check and its complement are. A lead's luck is its own and a decided row's covers every row decided with
    it, so between those two it is the cases they were read on that match, and how closely the arms moved together."""
    if one.aspect != other.aspect or one.delta is None or other.delta is None:
        return False
    if one.lead == other.lead:
        alike = one.luck == other.luck
    else:
        apart = [0.0 if held.pairing_r is None else held.pairing_r for held in (one, other)]
        alike = one.n_cases == other.n_cases and abs(apart[0] - apart[1]) <= 1e-9
    return alike and abs(abs(one.delta) - abs(other.delta)) <= 1e-9


def _way(report_input: ReportInput, contrast: Contrast) -> str:
    """Which way a contrast went for the arm, in words: better or worse, or higher or lower where neither is better. The
    direction is the one every table reads, so the editor is never told the opposite of the page."""
    up = (contrast.delta or 0.0) > 0
    higher = higher_is_better(report_input, contrast.measure, kind=contrast.kind)
    if higher is None:
        return "higher" if up else "lower"
    return "better" if up is higher else "worse"


def _unsaid_said(report_input: ReportInput, contrast: Contrast) -> list[_Part]:
    """One difference, in a sentence: its measure and aspect, its change where the grammar can name it, which way
    that is and its luck."""
    on = "" if contrast.aspect is None else f" on {_aspect_name(report_input, contrast.aspect)}"
    name = "pass rate" if contrast.kind == "trial" else _measure_said(report_input, contrast.measure)
    said: list[_Part] = [f"{name}{on}"]
    prefix = contrast_key(report_input, contrast)
    delta, luck = _Key(f"{prefix}.delta"), _Key(f"{prefix}.luck")
    if not _resolves(delta.path, report_input):
        return [*said, f" ({_way(report_input, contrast)})"]
    points = " points" if resolve(delta.path, report_input).scale in ("share", "percent", "points") else ""
    held: list[_Part] = [", luck ", luck] if _resolves(luck.path, report_input) else [", no luck figure held"]
    return [*said, " (", delta, f"{points}, {_way(report_input, contrast)}", *held, ")"]


def _named(contrasts: Sequence[Contrast], report_input: ReportInput) -> list[_Part]:
    """The first few differences of an arm, each said once, and how many more there are."""
    groups = _alike(contrasts)
    parts: list[_Part] = []
    for index, group in enumerate(groups[:_UNSAID_NAMED]):
        parts += ["; "] if index else []
        parts += _unsaid_said(report_input, group[0])
    more = len(groups) - _UNSAID_NAMED
    return [*parts, f"; and {more} more" if more > 0 else ""]


def _unsaid_facts(doc: ReportDoc, report_input: ReportInput, keys: Sequence[str]) -> Iterator[EditorFact]:
    named = _compared(doc)[0] or [a.id for a in report_input.arms if any(_bounded(a.id, key) for key in keys)]
    compared = {*named, *doc.recommends}
    asked = {aspect.id for aspect in report_input.aspects if aspect.asked}
    base = compared_with(report_input, doc.compare)
    if base is None:
        return
    control = control_arm(report_input)
    against: list[_Part] = ["the control"] if control is not None else [_arm(base)]
    for arm in (held.id for held in report_input.arms if held.id in compared and held.id != base):
        silent: list[Contrast] = []
        left_out: dict[int, list[Contrast]] = {}
        for contrast in _unsaid(doc, report_input, keys, arm, base, asked):
            at = _left_out(doc, report_input, contrast)
            (silent if at is None else left_out.setdefault(at, [])).append(contrast)
        if silent:
            head = f", with luck of {_RARELY_SAID} or less, on what the document does not mention: "
            named_as = _LEADS_SAID if any(one.lead for one in silent) else ""
            parts = [_arm(arm), " differs from ", *against, head, *_named(silent, report_input), f".{named_as}"]
            yield _fact("clear_difference_unsaid", "", parts, report_input)
        for at, contrasts in sorted(left_out.items()):
            head = f", with luck of {_RARELY_SAID} or less, on what the document only lists as left out: "
            # prose-canary: allow — takes the typed figure keys out of a quoted reason; it judges none of its words
            reason = _KEY.sub("{…}", doc.omitted[at].why)
            parts = [
                _arm(arm),
                " differs from ",
                *against,
                head,
                *_named(contrasts, report_input),
                f'.{_LEADS_SAID if any(one.lead for one in contrasts) else ""} The reason given: "{reason}"',
            ]
            yield _fact("clear_difference_unsaid", f"omitted[{at}]", parts, report_input)


# --- what the campaign was run to learn --------------------------------------------------------------------------

#: The most measures recorded and not compared a fact names; the rest are counted.
_NOT_COMPARED_NAMED = 20


def _aim_facts(doc: ReportDoc, report_input: ReportInput) -> Iterator[EditorFact]:
    held = report_input.caveats.not_compared
    cited = [
        key.group(1)
        for path, text in report_doc_prose(doc)
        if path.startswith(_PAGE_ONE)
        for key in _KEY.finditer(text)
    ]
    aim = next((key for key in ("meta.question", "meta.behavior") if _resolves(key, report_input)), None)
    if not held or aim is None or any(key.startswith("not_compared.") for key in cited):
        return
    parts: list[_Part] = [
        "The campaign was run to learn this: ",
        _Key(aim),
        ". Its runs recorded measures no arm is compared on, and page one cites none of them: ",
    ]
    for index, one in enumerate(held[:_NOT_COMPARED_NAMED]):
        # A measure's own name may hold a comma.
        parts += ["; "] if index else []
        parts.append(_Key(f"not_compared.{one.measure}"))
    more = len(held) - _NOT_COMPARED_NAMED
    parts.append(f"; and {more} more." if more > 0 else ".")
    shown = [
        PASS_RATE_NAME if one == TRIAL_PASS_NAME else _measure_said(report_input, one) for one in _compared(doc)[1]
    ]
    if shown:
        parts.append(
            f" Its table compares {listed(shown)}: where one of those measures what was asked, none is missing."
        )
    yield _fact("aim_not_compared", "", parts, report_input)


# --- the luck of what the prose says, where it does not print it ---------------------------------------------------

#: The prose that claims nothing of the arms on the page: the appendix, the conditions a caveat would matter on, and the
#: steps proposed next.
_NO_CLAIM = ("omitted[", "method[", "confidence.", "next[")


def _claims(path: str) -> bool:
    """Whether a prose field states something a reader takes from the page."""
    return not path.startswith(_NO_CLAIM)


def _reads_contrast(key: str, contrast: Contrast, report_input: ReportInput) -> bool:
    """Whether a key reads a contrast's arm on its measure and aspect: the contrast itself, or the arm's own figure
    there, which a sentence sets against the control's; or its multiple, which spans every aspect."""
    if key.startswith("multiples."):
        return _bounded(contrast.arm, key) and _bounded(contrast.measure, key)
    lead = contrast.aspect in (None, lead_aspect(report_input))
    on = key.startswith(f"aspects.{contrast.aspect}.") or (lead and not key.startswith("aspects."))
    if not on or not _bounded(contrast.arm, key) or _bounded("cost_source", key):
        return False
    if contrast.measure == FLOOR_COST_MEASURE and _resolves(key, report_input):
        return contrast.arm in cost_arms(key, report_input)
    if contrast.kind == "trial" and re.search(r"(?:^|\.)(?:reading|pass_rate)\.", key):
        return True
    return _bounded(contrast.measure, key)


def _luck_said(report_input: ReportInput, contrast: Contrast) -> list[_Part]:
    """A comparison in a line: its arm, measure and aspect, what its luck makes of it, and the luck."""
    name = "pass rate" if contrast.kind == "trial" else _measure_said(report_input, contrast.measure)
    on = "" if contrast.aspect is None else f" on {_aspect_name(report_input, contrast.aspect)}"
    stem = contrast_key(report_input, contrast)
    if contrast.luck is None:
        return [_arm(contrast.arm), f", {name}{on}: {_way(report_input, contrast)}, no luck figure held"]
    said: list[_Part] = [_arm(contrast.arm), f", {name}{on}: ", _Key(f"{stem}.verdict")]
    # A ceiling that rules nothing out is held and never printed.
    return [*said, ", luck ", _Key(f"{stem}.luck")] if _resolves(f"{stem}.luck", report_input) else said


def _joined(lines: Sequence[list[_Part]]) -> list[_Part]:
    return [part for index, line in enumerate(lines) for part in (["; "] if index else []) + line]


#: The most comparisons one field is set beside; the rest are counted.
_LUCKS_NAMED = 4


def _untagged_facts(doc: ReportDoc, report_input: ReportInput) -> Iterator[EditorFact]:
    arms, measures = _compared(doc)
    base = compared_with(report_input, doc.compare)
    if base is None:
        return
    held = [one for one in report_input.every_contrast if base in (one.arm, read_against(report_input, one))]
    # The pass rate with them, whether or not the document compares it: a page that leaves it out may still speak of it.
    opening = {TRIAL_PASS_NAME, *measures} if measures else set()
    rows = [one for one in held if one.measure in opening and {one.arm, read_against(report_input, one)} & set(arms)]
    cited: list[list[_Part]] = []
    silent: list[str] = []
    for path, text in report_doc_prose(doc):
        if not _claims(path) or path == "headline":
            continue
        keys = [match.group(1) for match in _KEY.finditer(text)]
        read = [one for one in held if any(_reads_contrast(key, one, report_input) for key in keys)]
        if not read and not path.endswith((".caption", ".title")):
            silent.append(path)
        stems = {id(one): contrast_key(report_input, one) for one in read}
        # One that is shown is stated flatly: untagged, it claims no more than its luck supports. A lead is called nothing,
        # however small its luck, so a field says it with its luck or its verdict.
        bare = [
            one
            for one in read
            if not {f"{stems[id(one)]}.luck", f"{stems[id(one)]}.verdict"} & set(keys)
            and ((luck := contrast_luck(report_input, one)) is None or not luck.shown)
        ]
        if bare:
            more = len(bare) - _LUCKS_NAMED
            lucks = _joined([_luck_said(report_input, one) for one in bare[:_LUCKS_NAMED]])
            cited.append([f"{path} (", *lucks, f"; and {more} more)" if more > 0 else ")"])
    parts: list[_Part] = []
    if rows:
        parts += ["What page one's rows come to, for the headline: "]
        parts += [*_joined([_luck_said(report_input, one) for one in rows]), ". "]
    if cited:
        named = (
            "a difference that is not shown, or a lead"
            if any(one.lead for one in held)
            else "a difference that is not shown"
        )
        parts += [f"Fields that cite {named}, and not its luck: ", *_joined(cited), ". "]
    if silent and rows:
        parts += [
            f"Fields that cite no comparison, so the page shows no luck for what they say: {', '.join(silent)}",
            ". ",
        ]
    if parts:
        yield _fact("untagged_difference", "", [*parts[:-1], "."], report_input)


# --- a high confidence over caveats it leaves open -----------------------------------------------------------------


def _high_facts(doc: ReportDoc, report_input: ReportInput) -> Iterator[EditorFact]:
    if doc.confidence.form != "high_if_immaterial":
        return
    left = [caveat.id for caveat in doc.confidence.caveats if caveat.material_if is not None]
    if not left:
        return  # invariant 4's fault, not a fact: the form rests on no open caveat
    named = ", ".join(f"`{caveat}`" for caveat in left)
    count = "1 open caveat" if len(left) == 1 else f"{len(left)} open caveats"
    parts: list[_Part] = [
        f"The confidence reads high, if the caveats aren't material, over {count}, none of which code proves "
        f"immaterial: {named}."
    ]
    yield _fact("high_over_open", "confidence", parts, report_input)
