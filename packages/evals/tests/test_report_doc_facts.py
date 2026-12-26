"""The editor's facts (``analysis/report/doc_page/facts.py``): each fires on a planted case, and on the converted documents
only where it holds.

Each fact is planted on a converted prototype document and its snapshot, changed as little as the fact needs. On the
eleven later converted documents (prototypes 2 and 3) each fact is pinned: most are silent, and where one fires the test
says why it is real. No fact raises on a misfit input, even beside a document written for another snapshot, and the
facts are byte-identical when only ``story`` changes.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from packages.evals.tests.campaign_moment_support import BEFORE, CONTROL, GUARDED, Launch, campaign_at
from packages.evals.tests.fixtures.report_inputs.misfits import MISFITS
from packages.evals.tests.report_doc_support import LATER_DOCS, converted_doc, read_against_no_margin, snapshot_of
from threetears.evals.analysis.bundle.schema import FLOOR_COST_MEASURE
from threetears.evals.analysis.report.figure_keys import cost_arms
from threetears.evals.analysis.report.doc_page.facts import EditorFact, editor_facts
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.kernel.report_doc import ReportDoc
from threetears.evals.ops.report_writer.editor import computed_facts

_KAIRO = "prototype3/kairo"
_R1 = "prototype3/r1"
_R2 = "prototype3/r2"
_R4 = "prototype3/r4"
_S1 = "prototype2/s1"
_EACH_TASK = "prototype2/r2-with-its-gates-read-in-each-task"


def _input(name: str, change: Callable[[dict[str, Any]], None] | None = None) -> ReportInput:
    """The snapshot's report input, changed as a plant needs it."""
    held = ReportInput.model_validate(snapshot_of(name).report_input)
    if change is None:
        return held
    data = held.model_dump(mode="json", by_alias=True, exclude_unset=True)
    change(data)
    return ReportInput.model_validate(data)


def _facts(
    name: str,
    *,
    recommends: list[str] | None = None,
    doc_change: Callable[[dict[str, Any]], None] | None = None,
    input_change: Callable[[dict[str, Any]], None] | None = None,
) -> list[EditorFact]:
    """The facts on one converted document and its snapshot, each changed as a plant needs."""
    doc = converted_doc(name)
    if recommends is not None:
        doc["recommends"] = recommends
    if doc_change is not None:
        doc_change(doc)
    return editor_facts(ReportDoc.model_validate(doc), _input(name, input_change))


def _of(facts: list[EditorFact], kind: str) -> list[EditorFact]:
    return [fact for fact in facts if fact.kind == kind]


# --- each fact, planted --------------------------------------------------------------------------------------------


def test_a_recommended_arm_missing_a_gate_is_a_fact_per_figure_missed() -> None:
    """r1 recommending Atlas-L, which misses the p95 latency gate in four tasks: one fact per task, each citing the
    figure and the threshold."""
    facts = _of(_facts(_R1, recommends=["atlas-l"]), "gate_failed")

    assert [fact.path for fact in facts] == ["recommends[0]"] * 4
    assert [fact.figures[1] for fact in facts] == [
        f"criteria.p95.atlas-l.{task}.value" for task in ("billing", "trouble", "research", "specul")
    ]
    assert all(fact.figures[2] == "criteria.p95.threshold" for fact in facts)
    # The latency states no interval, so it reads at two figures of its least level, a p50 of 0.35 s (number rule 2);
    # the gate as declared.
    assert (
        "misses the declared gate Latency budget (p95) in Billing & account Q&A: 3.60 s against 3 s." in facts[0].fact
    )


def test_the_arm_the_document_recommends_meets_every_gate_and_no_gate_fact_fires() -> None:
    assert not _of(_facts(_R1), "gate_failed")


def test_a_warning_on_the_recommended_arm_no_key_names_is_a_fact() -> None:
    """s1 recommending v3, on which code raises two unclear floors the document cites no figure of."""
    facts = _of(_facts(_S1, recommends=["v3"]), "warning_unanswered")

    assert [fact.path for fact in facts] == ["recommends[0]", "recommends[0]"]
    assert "floor_unclear" in facts[0].fact and "billing/rate_drop/*" in facts[0].fact
    assert "tone/rate_drop/reply.cites_policy" in facts[1].fact


def test_a_warning_whose_figure_the_document_cites_is_no_fact() -> None:
    """A key naming the floor's read on the arm, anywhere in the prose, names the warning."""

    def cite_the_billing_floor(doc: dict[str, Any]) -> None:
        doc["claims"][0]["text"] += " {aspects.billing.floor.billing/rate_drop/*.v3.held_above}"

    facts = _of(_facts(_S1, recommends=["v3"], doc_change=cite_the_billing_floor), "warning_unanswered")

    assert ["tone/rate_drop/reply.cites_policy" in fact.fact for fact in facts] == [True]


_KAIRO_ASPECT = "character adherence (v2)"
_KAIRO_FLOOR = "character adherence (v2)/rate_drop/*"


def _floor_status(arm: str, status: str) -> Callable[[dict[str, Any]], None]:
    def change(data: dict[str, Any]) -> None:
        for floor in data["floors"]:
            if floor["arm"] == arm:
                floor["status"] = status

    return change


def _pair_ahead(data: dict[str, Any]) -> None:
    data["aspects"][0]["pairs"] = [{"arms": ["September", "1017"], "change": -3.0, "ahead": "1017"}]


def _warnings(facts: list[EditorFact]) -> list[str]:
    """The warning each ``warning_unanswered`` fact names, by the kind its sentence leads with."""
    return [fact.fact.split("Code raises ", 1)[1].split(" ", 1)[0] for fact in _of(facts, "warning_unanswered")]


# Each warning code raises on an arm, read through the editor's fact on the arm a document recommends.


@pytest.mark.parametrize(("status", "kind"), [("broken", "floor_broken"), ("unclear", "floor_unclear")])
def test_a_floor_not_held_on_the_recommended_arm_is_a_warning(status: str, kind: str) -> None:
    facts = _facts(_KAIRO, recommends=["qwen3.8-flash"], input_change=_floor_status("qwen3.8-flash", status))

    assert _warnings(facts) == [kind]
    (fact,) = _of(facts, "warning_unanswered")
    assert f"floor {_KAIRO_FLOOR} on {_KAIRO_ASPECT} reads {status}" in fact.fact


def test_a_held_floor_on_the_recommended_arm_is_no_warning() -> None:
    assert _warnings(_facts(_KAIRO, recommends=["qwen3.8-flash"])) == []


def test_another_arm_ahead_on_a_pair_reading_is_a_behind_on_warning_and_the_arm_ahead_has_none() -> None:
    behind = _of(_facts(_KAIRO, recommends=["September"], input_change=_pair_ahead), "warning_unanswered")

    assert _warnings(behind) == ["behind_on"]
    assert f" is shown better than it on {_KAIRO_ASPECT}. " in behind[0].fact
    assert "1017" in behind[0].fact
    assert _warnings(_facts(_KAIRO, recommends=["1017"], input_change=_pair_ahead)) == []


def test_a_call_other_than_the_one_dominant_option_is_a_fact() -> None:
    """Kairo recommending nothing, where September dominates."""
    facts = _of(_facts(_KAIRO, recommends=[]), "call_vs_dominance")

    assert [(fact.path, fact.figures) for fact in facts] == [("recommends", ["arm:September"])]
    assert facts[0].fact.endswith("as the one option dominating; the document recommends no arm.")


def test_a_call_where_code_reads_a_tradeoff_is_a_fact() -> None:
    """r4 recommending f16, where code's rule allows only a tradeoff."""
    facts = _of(_facts(_R4, recommends=["f16"]), "call_vs_dominance")

    assert [fact.figures for fact in facts] == [["arm:f16"]]
    assert (
        "reads code's call as a tradeoff, with no one option at least as good as every other, cost weighed"
        in facts[0].fact
    )


def test_a_tradeoff_recommending_nothing_matches_code_and_no_call_fact_fires() -> None:
    assert not _of(_facts(_R4), "call_vs_dominance")


def _watch(text: str | None) -> Callable[[dict[str, Any]], None]:
    """Each Watch entry's text replaced, or every Watch entry dropped for None."""

    def change(doc: dict[str, Any]) -> None:
        if text is None:
            doc["decision"] = [entry for entry in doc["decision"] if entry["slot"] != "watch"]
            return
        for entry in doc["decision"]:
            if entry["slot"] == "watch":
                entry["text"] = text

    return change


def test_a_watch_citing_the_weakest_margins_own_figure_is_no_fact() -> None:
    """r2's Watch cites the pass-rate gate's figure on the recommended arm: the weakest margin's own figure."""
    assert not _of(_facts(_R2), "weakest_not_in_watch")


def test_a_watch_citing_no_key_naming_the_weakest_margin_is_a_fact() -> None:
    facts = _of(_facts(_R2, doc_change=_watch("Watch the pass rate.")), "weakest_not_in_watch")

    assert [fact.path for fact in facts] == ["decision[2]"]
    assert facts[0].figures == [
        "weakest.arm",
        "weakest.value",
        "weakest.criterion",
        "weakest.threshold",
        "weakest.margin",
    ]
    assert facts[0].fact.endswith(", on an arm the document recommends; no Watch entry cites a key naming it.")


def test_the_weakest_margin_on_an_arm_the_call_does_not_pick_says_so() -> None:
    """Kairo's weakest margin is qwen3.8-flash's, and the document recommends September."""
    facts = _of(_facts(_KAIRO), "weakest_not_in_watch")

    assert facts[0].fact.endswith(", on no arm the document recommends; no Watch entry cites a key naming it.")


def test_a_decision_block_with_no_watch_entry_is_a_fact_about_the_block() -> None:
    facts = _of(_facts(_R2, doc_change=_watch(None)), "weakest_not_in_watch")

    assert [fact.path for fact in facts] == ["decision"]
    assert facts[0].fact.endswith("the decision block has no Watch entry.")


def test_a_weakest_key_in_watch_names_it() -> None:
    assert not _of(_facts(_KAIRO, doc_change=_watch("It sits at {weakest.margin}.")), "weakest_not_in_watch")


def test_a_candidate_neither_shown_better_nor_shown_no_worse_is_an_adoption_fact() -> None:
    """r4 recommending f64: the asked aspect declares no floor and nothing shows f64 better on it."""
    facts = _of(_facts(_R4, recommends=["f64"]), "adoption")

    assert [(fact.path, fact.figures) for fact in facts] == [("recommends[0]", ["arm:f64", "arm:prod"])]
    assert "aspect 'persona' declares no floor" in facts[0].fact


def _unasked(*aspects: str) -> Callable[[dict[str, Any]], None]:
    def change(data: dict[str, Any]) -> None:
        for aspect in data["aspects"]:
            if aspect["id"] in aspects:
                aspect["asked"] = False

    return change


def test_a_candidate_on_a_snapshot_asking_nothing_is_an_adoption_fact() -> None:
    facts = _of(_facts(_R4, recommends=["f64"], input_change=_unasked("persona")), "adoption")

    assert ["asks no question of any aspect" in fact.fact for fact in facts] == [True]


def _breached(**changed: str) -> Callable[[dict[str, Any]], None]:
    """f64 past a guardrail, in the entry the report input is built with for a campaign whose f64 leaves the boundary on
    every case, but for what ``changed`` states."""
    safe, unsafe = Launch(CONTROL, [1] * 20, safe=[1] * 20), Launch("f64", [1] * 20, safe=[0] * 20)
    (entry,) = campaign_at([safe, unsafe], arms={CONTROL: BEFORE, "f64": BEFORE}).written_from.guardrails
    assert (entry["arm"], entry["decision"]) == ("f64", "breached")

    def change(data: dict[str, Any]) -> None:
        data["guardrails"] = [entry | changed]

    return change


def test_a_candidate_past_a_breached_guardrail_is_an_adoption_fact() -> None:
    facts = _of(_facts(_R4, recommends=["f64"], input_change=_breached()), "adoption")

    assert [f"breached the guardrail on {GUARDED}." in fact.fact for fact in facts] == [True]


def test_recommending_the_control_is_no_adoption() -> None:
    assert not _of(_facts(_S1), "adoption")


def test_a_settled_loss_past_the_margin_on_an_unasked_aspect_is_a_fact() -> None:
    """s1 recommending v2 with billing unasked: v2's billing interval, at a first look's level, lies wholly past minus the
    margin."""
    facts = _of(_facts(_S1, recommends=["v2"], input_change=_unasked("billing")), "settled_loss_unasked")

    assert [(fact.path, fact.figures) for fact in facts] == [
        ("recommends[0]", ["arm:v2", "aspects.billing.reading.v2.interval", "aspects.billing.reading.v2.margin"])
    ]
    # In the pass rate's whole points, read from its intervals (number rule 2).
    assert "-86 to -19 points, lies wholly at or below minus the margin of 10 points" in facts[0].fact


def test_a_settled_loss_on_an_asked_aspect_is_no_unasked_fact() -> None:
    """The same loss, billing asked: the decision reads it, and the floor warning carries it."""
    assert not _of(_facts(_S1, recommends=["v2"]), "settled_loss_unasked")


def test_an_unsettled_reading_on_an_unasked_aspect_is_no_settled_loss() -> None:
    """v4's tone interval reaches above minus the margin: #980's open caveat, not a settled loss."""
    assert not _of(_facts(_S1, recommends=["v4"], input_change=_unasked("tone")), "settled_loss_unasked")


def _uncite(*arms: str) -> Callable[[dict[str, Any]], None]:
    """Every figure key holding one of the names (an arm, or any part of a key), in any string of the document,
    replaced by a word; ids and queries are strings with no braces, so only keys change."""
    named = re.compile(r"\{[^{}]*(?:" + "|".join(re.escape(arm) for arm in arms) + r")[^{}]*\}")

    def uncited(node: Any) -> Any:
        if isinstance(node, str):
            return named.sub("it", node)
        if isinstance(node, list):
            return [uncited(item) for item in node]
        if isinstance(node, dict):
            return {key: uncited(value) for key, value in node.items()}
        return node

    def change(doc: dict[str, Any]) -> None:
        doc.update(uncited(doc))

    return change


_UNDECIDED = ("atlas-m.high.r1", "brisk-s.high.r1")


def test_an_undecided_options_implied_read_no_key_names_is_a_fact() -> None:
    """r2 with its gates read in each task, its keys on the two options taken out: they have no p95 figure in some
    task, and their p95 over every case misses the line."""
    facts = _of(_facts(_EACH_TASK, doc_change=_uncite(*_UNDECIDED)), "undecided_implied")

    assert [(fact.path, fact.figures) for fact in facts] == [
        ("", [f"arm:{arm}", f"measure.latency_ms.{arm}.p95", "criteria.p95.threshold"]) for arm in _UNDECIDED
    ]
    assert "(inferred, not stated). No figure key in the document names it." in facts[0].fact


def test_a_key_naming_the_option_but_not_the_read_does_not_answer_it() -> None:
    """Only the latency keys on the two options taken out, their monthly costs still cited: a key answers the read
    only where it names the option and the criterion or its measure, so both facts still fire."""
    latency = [f"measure.latency_ms.{arm}." for arm in _UNDECIDED]
    doc = converted_doc(_EACH_TASK)
    _uncite(*latency)(doc)
    written = json.dumps(doc)
    facts = _of(_facts(_EACH_TASK, doc_change=_uncite(*latency)), "undecided_implied")

    assert all(f"{{cost_per_month.{arm}|" in written for arm in _UNDECIDED)
    assert not any(f"latency_ms.{arm}" in written for arm in _UNDECIDED)
    assert [(fact.path, fact.figures) for fact in facts] == [
        ("", [f"arm:{arm}", f"measure.latency_ms.{arm}.p95", "criteria.p95.threshold"]) for arm in _UNDECIDED
    ]


def test_an_undecided_read_the_document_cites_is_no_fact() -> None:
    """The document as written cites each option's p95 over every case, the figure the inference rests on."""
    assert not _of(_facts(_EACH_TASK), "undecided_implied")


def test_an_undecided_option_the_document_recommends_is_named_at_its_place() -> None:
    facts = _of(
        _facts(_EACH_TASK, recommends=["brisk-s.high.r1"], doc_change=_uncite(*_UNDECIDED)), "undecided_implied"
    )

    assert [fact.path for fact in facts] == ["", "recommends[0]"]


def test_a_count_written_in_words_with_no_key_is_a_fact() -> None:
    """``four of five`` and a key of a word are counts; ``one arm``, ``the only one of`` and two keys are not."""

    def write(doc: dict[str, Any]) -> None:
        doc["claims"][0]["text"] = (
            "It holds in four of five tasks, in {n_candidates|words} of six, in Two of the three, and on one arm; it is "
            "the only one of {n_candidates|words}, and {n_candidates|words} of {n_candidates|words}."
        )

    facts = _of(_facts(_KAIRO, doc_change=write), "count_in_words")

    assert [(fact.path, fact.figures) for fact in facts] == [("claims[0].text", [])] * 3
    assert [
        '"four of five"' in facts[0].fact,
        '"{…} of six"' in facts[1].fact,
        '"Two of the three"' in facts[2].fact,
    ] == [True] * 3


_TWO = "{scoreboard.September.reply_cost_usd|usd_per_1k} against {scoreboard.1017.reply_cost_usd|usd_per_1k}"


def _entry(text: str, *, comparing: tuple[str, ...] = ("1017",)) -> list[EditorFact]:
    """The facts on whose the figures of Kairo's one page-one entry are, its table comparing these arms."""

    def write(doc: dict[str, Any]) -> None:
        doc["decision"] = [{"slot": "against_it", "text": text}]
        doc["compare"]["arms"] = list(comparing)

    return _of(_facts(_KAIRO, doc_change=write), "arm_not_named")


def test_an_entry_of_two_arms_figures_that_names_neither_is_a_fact() -> None:
    """A figure's key holds its arm's id, which no reader sees: only a name in the text, or its key, names it."""
    (fact,) = _entry(f"The cost is {_TWO}.")

    assert (fact.path, fact.figures) == ("decision[0].text", ["arm:September", "arm:1017"])
    assert fact.fact.endswith("and names no arm by the page's name for it.")
    assert _entry(f"{{arm:1017}} costs more: {_TWO}.") == [] and _entry(f"1017 costs more: {_TWO}.") == []


def test_an_entry_of_one_arm_s_figure_that_names_none_is_a_fact_only_where_several_are_compared() -> None:
    one = "It costs {scoreboard.1017.reply_cost_usd|usd_per_1k}."

    assert _entry(one) == []
    assert [fact.figures for fact in _entry(one, comparing=("1017", "qwen3.8-flash"))] == [["arm:1017"]]


_STORED_KAIRO = "prototype4/kairo"

#: The reasoning-ratio confound, which Kairo's snapshot attaches to 1017's contrasts.
_REASONING = "confound:observed:reasoning_ratio"

#: 1017's contrasts, by key (each arm and measure is held once, so unqualified, as contrasts_list cites them).
_ON_1017 = "contrast.1017"


def _conditions(*written: str) -> list[EditorFact]:
    def write(doc: dict[str, Any]) -> None:
        held = [caveat for caveat in doc["confidence"]["caveats"] if caveat.get("material_if")][: len(written)]
        for caveat, text in zip(held, written, strict=True):
            caveat["material_if"] = text
        doc["confidence"]["caveats"] = held

    return [fact for fact in _facts(_KAIRO, doc_change=write) if fact.kind == "condition_no_clause"]


def test_a_condition_that_finishes_no_if_is_a_fact_and_one_that_does_is_none() -> None:
    (fact,) = _conditions("Only for 1017.", "people would score the replies apart", "Material if the judge is lenient")

    assert fact.path.startswith("confidence.caveats[") and fact.path.endswith("].material_if")
    assert "does not finish" in fact.fact and fact.figures == []


def test_a_caveat_on_a_contrast_a_claim_reads_that_nothing_carries_is_a_fact() -> None:
    """The stored Kairo document: the cost claim's bars read every arm's production cost, and 1017's cost contrast
    carries the reasoning-ratio confound, which neither the claim nor the confidence carries; the off-lane claim reads
    1017's holds-character rate, whose contrast carries it too. The judged claim carries it, so it is no fact there."""
    facts = _of(_facts(_STORED_KAIRO), "caveat_not_carried")

    assert [(fact.path, fact.figures) for fact in facts] == [
        (
            "claims[0].caveats",
            [
                "arm:1017",
                f"{_ON_1017}.production_replicating_cost.delta",
                f"{_ON_1017}.production_replicating_cost.interval",
            ],
        ),
        (
            "claims[3].caveats",
            ["arm:1017", f"{_ON_1017}.persona.holds_character.delta", f"{_ON_1017}.persona.holds_character.interval"],
        ),
    ]
    assert facts[0].fact == (
        "The evidence of claim cost reads 1017's contrast on Production cost, +$0.49 per 1,000 replies (+$0.17 to "
        f"+$0.81 per 1,000 replies), and code attaches caveat `{_REASONING}` to that contrast; neither the claim nor the confidence "
        "carries it."
    )


def _carried(*where: str) -> Callable[[dict[str, Any]], None]:
    def change(doc: dict[str, Any]) -> None:
        for claim in doc["claims"]:
            if claim["id"] in where:
                claim["caveats"].append(_REASONING)

    return change


def test_a_claim_carrying_the_caveat_is_no_fact() -> None:
    """The same document with the confound landed beside the cost claim: only the off-lane claim's fact is left."""
    facts = _of(_facts(_STORED_KAIRO, doc_change=_carried("cost")), "caveat_not_carried")

    assert [fact.path for fact in facts] == ["claims[3].caveats"]
    assert not _of(_facts(_STORED_KAIRO, doc_change=_carried("cost", "offlane")), "caveat_not_carried")


def test_a_caveat_the_confidence_carries_is_no_fact() -> None:
    def confided(doc: dict[str, Any]) -> None:
        doc["confidence"]["caveats"].append({"id": _REASONING, "material_if": "Only if 1017's budget moved its cost."})

    assert not _of(_facts(_STORED_KAIRO, doc_change=confided), "caveat_not_carried")


def _apparatus_on_cost(data: dict[str, Any]) -> None:
    """The simulator's settings, an apparatus confound of method reach on Kairo, named on 1017's cost contrast too."""
    for contrast in data["contrasts"]:
        if (contrast["arm"], contrast["measure"]) == ("1017", "production_replicating_cost"):
            contrast["confounds"].append("simulator_sent_settings")


def test_a_method_reach_caveat_landed_on_a_method_term_is_carried() -> None:
    """Kairo lands apparatus:simulator_sent_settings, a method-reach caveat, on its Method term: planted on 1017's cost
    contrast, it is carried there and is no fact; taken off the term, it is one, on the cost claim."""

    def unlanded(doc: dict[str, Any]) -> None:
        for item in doc["method"]:
            item["caveats"] = [caveat for caveat in item["caveats"] if not caveat.startswith("apparatus:")]

    def apparatus(facts: list[EditorFact]) -> list[str]:
        return [fact.path for fact in _of(facts, "caveat_not_carried") if "`apparatus:" in fact.fact]

    assert apparatus(_facts(_STORED_KAIRO, input_change=_apparatus_on_cost)) == []
    assert apparatus(_facts(_STORED_KAIRO, doc_change=unlanded, input_change=_apparatus_on_cost)) == [
        "claims[0].caveats"
    ]


def test_a_key_naming_a_contrast_is_evidence_that_reads_it() -> None:
    """A claim whose block reads no contrast but whose text cites 1017's cost contrast by key reads it."""

    def cited(doc: dict[str, Any]) -> None:
        examples = next(claim for claim in doc["claims"] if claim["id"] == "examples")
        examples["text"] += f" It costs {{{_ON_1017}.production_replicating_cost.delta}} more."

    facts = _of(_facts(_STORED_KAIRO, doc_change=cited), "caveat_not_carried")

    assert [fact.path for fact in facts] == ["claims[0].caveats", "claims[3].caveats", "claims[4].caveats"]


def test_a_contrast_the_input_leaves_untested_is_named_without_its_figures_and_never_refuses() -> None:
    """1017's cost contrast untested, its change and interval unstated: the fact still names the contrast and its
    caveat, cites no figure of it, and nothing raises."""

    def untested(data: dict[str, Any]) -> None:
        for contrast in data["contrasts"]:
            if (contrast["arm"], contrast["measure"]) == ("1017", "production_replicating_cost"):
                contrast.update(verdict="untested", delta=None, interval=None)

    facts = _of(_facts(_STORED_KAIRO, input_change=untested), "caveat_not_carried")

    assert [(fact.path, fact.figures) for fact in facts][0] == ("claims[0].caveats", ["arm:1017"])
    assert facts[0].fact.startswith("The evidence of claim cost reads 1017's contrast on Production cost, and code")


# --- who served the model calls of the arms whose costs the document compares ----------------------------------


def _priced(data: dict[str, Any]) -> None:
    """Kairo's arms priced: September served by DeepInfra, qwen3.8-flash by Together with a web search it called,
    1017's pricing naming no provider."""
    pricings = {
        "September": {"sources": ["openrouter:reported"], "providers": ["DeepInfra"]},
        "qwen3.8-flash": {
            "sources": ["host:declared", "openrouter:reported"],
            "providers": ["Together"],
            "tool_providers": ["searxng"],
        },
        "1017": {"sources": ["openrouter:reported"], "providers": []},
    }
    for arm, pricing in pricings.items():
        data["scoreboard"][arm]["pricing"] = pricing


def test_a_document_comparing_costs_is_told_who_served_each_arms_model_calls() -> None:
    """The stored Kairo document compares the three arms' costs (the uplift range, each candidate's uplift on
    September): one fact names the fields and each arm's providers once; the search tool is tool spend, never a
    provider of qwen3.8-flash's model."""
    (fact,) = _of(_facts(_STORED_KAIRO, input_change=_priced), _SERVED)

    assert (fact.path, fact.figures) == ("", ["arm:September", "arm:qwen3.8-flash", "arm:1017"])
    assert fact.fact == (
        "The document compares costs (decision[1].text, decision[2].text, claims[0].text, "
        "claims[0].evidence[0].caption) of September, its model calls served by DeepInfra; and of qwen3.8-flash, "
        "its model calls served by Together, with tool spend at searxng; and of 1017, the provider of its "
        "model calls not recorded."
    )


def test_an_arm_whose_provider_was_recorded_for_part_of_its_calls_is_said_to_be_known_in_part() -> None:
    """September's replies named DeepInfra for some calls and nobody for the rest: the fact says the rest were not
    recorded, never that DeepInfra served them all."""

    def in_part(data: dict[str, Any]) -> None:
        _priced(data)
        data["scoreboard"]["September"]["pricing"]["providers_in_part"] = True

    (fact,) = _of(_facts(_STORED_KAIRO, input_change=in_part), _SERVED)

    assert "of September, its model calls served by DeepInfra in part, the rest not recorded; and of" in fact.fact


def test_a_document_citing_one_arms_cost_alone_is_no_cost_fact() -> None:
    """Every field of the stored Kairo document but one cleared of cost keys, that one citing September's cost per
    1,000 alone: one arm's cost compares nothing."""

    def one_cost(doc: dict[str, Any]) -> None:
        doc["headline"] = "September stays."
        doc["decision"] = [
            {**entry, "text": "September costs {cost_per_1k.September}."} if index == 0 else {**entry, "text": "Kept."}
            for index, entry in enumerate(doc["decision"])
        ]
        for claim in doc["claims"]:
            claim["text"] = "September stays."
            for evidence in claim["evidence"]:
                evidence["caption"] = "What the block draws."

    assert not _of(_facts(_STORED_KAIRO, doc_change=one_cost, input_change=_priced), _SERVED)


# --- what a cost gap is made of, and the clear differences the document leaves unsaid ------------------------------

_UNEXPLAINED = "cost_unexplained"
_SPLIT_CITED = "cost_split"
_UNTAGGED = "untagged_difference"
_UNSAID = "clear_difference_unsaid"

#: Kairo's one aspect, whose control is September.
_LEAD = "character adherence (v2)"


def _split(data: dict[str, Any]) -> None:
    """1017's cost split on the lead aspect: its tools are most of its gap on September."""
    part = {"usd": 0.001}
    data["cost_sources"] = {
        _LEAD: {
            "September": {"replies": 90, "candidate": part, "inner_agent": part, "external": part, "tools": part},
            "1017": {
                "replies": 90,
                "candidate": {"usd": 0.0012, "gap_share": 0.1},
                "inner_agent": {"usd": 0.001, "gap_share": 0.1},
                "external": {"usd": 0.003, "gap_share": 0.8},
                "tools": {"usd": 0.004, "gap_share": 0.9},
            },
        }
    }


def test_a_cost_gap_cited_with_nothing_it_is_made_of_is_told_what_the_input_holds() -> None:
    """The stored Kairo document compares both candidates' costs with September's: the split says what 1017's gap is
    made of, and is not held for qwen3.8-flash, whose gap is said to be unknown rather than left out."""
    (fact,) = _of(_facts(_STORED_KAIRO, input_change=_split), _UNEXPLAINED)

    stem = f"aspects.{_LEAD}.cost_source.1017"
    assert fact.path == ""
    assert fact.figures == [
        "arm:September",
        "arm:1017",
        f"{stem}.tools.gap_share",
        f"{stem}.candidate.gap_share",
        "arm:qwen3.8-flash",
    ]
    assert "are 90% of the gap and its own calls 10%" in fact.fact
    assert fact.fact.endswith("the input holds no split of it for qwen3.8-flash, so it is not known.")


def test_citing_one_source_still_hands_the_editor_the_whole_split() -> None:
    """A page that blames the host and cites the small share its own calls are is read beside what its tools are."""

    def blames_the_host(doc: dict[str, Any]) -> None:
        doc["decision"][0]["text"] = f"Its host charges more, {{aspects.{_LEAD}.cost_source.1017.candidate.gap_share}}."

    facts = _facts(_STORED_KAIRO, doc_change=blames_the_host, input_change=_split)
    (split,), (unexplained,) = _of(facts, _SPLIT_CITED), _of(facts, _UNEXPLAINED)
    assert "are 90% of the gap and its own calls 10%" in split.fact and "cites no figure" not in split.fact
    assert "arm:1017" not in unexplained.figures, "the other candidate's gap is still unexplained"


def test_a_gap_with_no_shares_is_given_as_each_sources_change() -> None:
    def opposed(data: dict[str, Any]) -> None:
        _split(data)
        sources = data["cost_sources"][_LEAD]["1017"]
        for source, change in (("candidate", 0.0005), ("tools", -0.002)):
            sources[source] = {"usd": 0.001, "change": change, "luck": 0.02}

    (fact,) = _of(_facts(_STORED_KAIRO, input_change=opposed), _UNEXPLAINED)
    assert "no share of the gap can be stated" in fact.fact and "%" not in fact.fact.split("changed by")[0]
    assert f"aspects.{_LEAD}.cost_source.1017.tools.change" in fact.figures


def _search_at(price_source: str) -> Callable[[dict[str, Any]], None]:
    def change(data: dict[str, Any]) -> None:
        _split(data)
        for row in (
            data["scoreboard"]["1017"],
            *(a["scoreboard"]["1017"] for a in data["aspects"] if a.get("scoreboard")),
        ):
            row["pricing"] = {"sources": [price_source], "tool_providers": ["searxng"]}

    return change


@pytest.mark.parametrize(
    ("headline", "price_source", "told"),
    [
        ("It costs {multiples.1017.%s}.", "searxng:configured_rate", True),
        ("It costs {multiples.1017.%s}.", "searxng:reported", False),
        ("It costs more.", "searxng:configured_rate", True),
        ("It costs more.", "searxng:reported", False),
    ],
    ids=["a multiple with nothing said", "a billed tool", "its table alone", "its table, billed"],
)
def test_a_multiple_on_page_one_resting_on_a_set_rate_is_told_with_what_it_is_without(
    headline: str, price_source: str, told: bool
) -> None:
    def write(doc: dict[str, Any]) -> None:
        _wordless(doc)
        doc["compare"].update(arms=["1017"], measures=[FLOOR_COST_MEASURE] if "{" not in headline else ["passed"])
        doc["headline"] = headline.replace("%s", FLOOR_COST_MEASURE)

    found = _of(_facts(_STORED_KAIRO, doc_change=write, input_change=_search_at(price_source)), "cost_at_set_rate")
    assert bool(found) is told
    for fact in found:
        assert (
            "Page one (headline)" if "{" in headline else "Page one (compare)"
        ) in fact.fact and "(searxng), which are priced at a rate the team set" in fact.fact
        assert f"aspects.{_LEAD}.cost_source.1017.external.times_without" in fact.figures


def _wordless(doc: dict[str, Any]) -> None:
    """The document with every sentence a reader takes a claim from emptied of one."""
    doc.update(headline="A page.", lede=None, flag=None, also_tested=None, explore=[], next=[])
    doc["decision"] = [{"slot": "in_its_favour", "text": "A line."}]
    for claim in doc["claims"]:
        claim["text"] = "A claim."
        for evidence in claim["evidence"]:
            evidence["caption"] = "A block."


def _untagged(*, luck: float = 0.06, ceiling: bool = False, **fields: str) -> list[EditorFact]:
    """The fact over a page comparing 1017's pass rate with September's, ``luck`` or, a ``ceiling``, at most that, and its
    cost, luck 30%."""

    def write(doc: dict[str, Any]) -> None:
        _wordless(doc)
        doc["compare"].update(arms=["1017"], measures=["passed"])
        for name, text in fields.items():
            if name == "decision":
                doc["decision"][0]["text"] = text
            elif name == "material_if":
                doc["confidence"]["caveats"][0].update(material_if=text, checked=None)
            else:
                doc[name] = text

    def read(data: dict[str, Any]) -> None:
        read_against_no_margin(data)
        for contrast in data["contrasts"]:
            if contrast["arm"] == "1017" and contrast["measure"] in ("passed", FLOOR_COST_MEASURE):
                contrast["luck"] = luck if contrast["measure"] == "passed" else 0.3
                contrast["luck_at_most"] = ceiling and contrast["measure"] == "passed"

    return _of(_facts(_STORED_KAIRO, doc_change=write, input_change=read), _UNTAGGED)


def test_a_ceiling_that_rules_nothing_out_is_said_to_the_editor_by_its_words_alone() -> None:
    """A quick comparison's luck of up to all of it is printed nowhere, so the editor is told what the row says and
    no figure."""
    (held,) = _untagged(headline="Switch.", luck=0.6, ceiling=True)
    (capped,) = _untagged(headline="Switch.", luck=1.0, ceiling=True)
    assert ": behind, could be chance, luck 60%. " in f"{held.fact} "
    assert ": behind, could be chance. " in f"{capped.fact} "


def test_the_headline_is_read_beside_the_luck_of_every_row_page_one_compares() -> None:
    """Whatever the headline says and in whatever language, the truth its rows hold stands beside it."""
    (english,) = _untagged(headline="Switch: clearly better, with no loss on any aspect")
    (german,) = _untagged(headline="Wechseln: deutlich besser, ohne jeden Verlust")
    assert english == german
    assert english.fact.startswith("What page one's rows come to, for the headline: 1017, pass rate on ")
    assert ": likely " in english.fact and ", luck 6%" in english.fact
    assert "contrast.1017.passed.luck" in english.figures


def test_a_field_citing_a_difference_and_not_its_luck_is_given_it_and_one_that_prints_it_is_not() -> None:
    delta, luck = "{contrast.1017.%s.delta}" % FLOOR_COST_MEASURE, "{contrast.1017.%s.luck|tag}" % FLOOR_COST_MEASURE
    (bare,) = _untagged(decision=f"It costs {delta} more.")
    assert "not its luck: decision[0].text (1017, " in bare.fact and "luck 30%)" in bare.fact
    (tagged,) = _untagged(decision=f"It costs {delta} more ({luck}).")
    assert "not its luck" not in tagged.fact
    (value,) = _untagged(decision="It passed {pass_rate.1017} of trials.")
    assert "not its luck: decision[0].text (1017, pass rate" in value.fact


def test_the_facts_the_editor_reads_name_a_page_one_entry_by_its_printed_title_not_its_index() -> None:
    """The page prints what is gained and lost first, whatever order the document writes its entries in, so an index
    into the document names one entry to the analyst and another to the editor, who reads the page. Flips if the
    lines the editor is sent name an entry by index again, or if two entries under one title are named alike."""
    delta = "{contrast.1017.%s.delta}" % FLOOR_COST_MEASURE

    def write(doc: dict[str, Any]) -> None:
        _wordless(doc)
        doc["compare"].update(arms=["1017"], measures=["passed"])
        doc["decision"] = [
            {"slot": "what_explains_it", "title": "Why it costs more", "text": f"It costs {delta} more."},
            {"slot": "in_its_favour", "text": "A line."},
            {"slot": "watch", "title": "Cost", "text": f"First, it costs {delta} more."},
            {"slot": "next", "title": "Cost", "text": f"Second, it costs {delta} more."},
        ]

    def read(data: dict[str, Any]) -> None:
        for contrast in data["contrasts"]:
            if contrast["arm"] == "1017" and contrast["measure"] in ("passed", FLOOR_COST_MEASURE):
                contrast["luck"] = 0.3

    doc = converted_doc(_STORED_KAIRO)
    write(doc)
    held = _input(_STORED_KAIRO, read)
    parsed = ReportDoc.model_validate(doc)
    (fact,) = _of(editor_facts(parsed, held), _UNTAGGED)
    assert "decision[0].text" in fact.fact, "the control: the fact itself names the document's field"

    shown = computed_facts(parsed, held)

    assert "decision[" not in shown
    assert 'page one\'s entry "Why it costs more" (1017, ' in shown
    assert 'page one\'s entry "Cost" (the one that begins "First, it costs' in shown
    assert 'page one\'s entry "Cost" (the one that begins "Second, it costs' in shown


def test_a_field_citing_no_comparison_is_named_and_a_caveats_condition_is_not() -> None:
    (fact,) = _untagged(decision="It matches {arm:September}.", material_if="the other arm were clearly better")
    listed = fact.fact.partition("cite no comparison, so the page shows no luck for what they say: ")[2]
    assert listed.startswith("decision[0].text, claims[0].text") and "confidence" not in listed


def test_a_cost_luck_could_easily_set_apart_is_no_gap_to_explain() -> None:
    def level(data: dict[str, Any]) -> None:
        _split(data)
        costs = [held for held in data["contrasts"] if held["measure"] == "production_replicating_cost"]
        assert len(costs) == 2, "each candidate's cost is contrasted with September's"
        for contrast in costs:
            contrast["luck"] = 0.4

    assert not _of(_facts(_STORED_KAIRO, input_change=level), _UNEXPLAINED)


#: An aspect planted beside Kairo's one.
_OTHER = "queue"


def _apart(arm: str, measure: str, delta: float, luck: float | None, aspect: str = _LEAD) -> dict[str, Any]:
    """An exploratory contrast on September."""
    return {
        "arm": arm,
        "control": "September",
        "kind": "measure",
        "measure": measure,
        "aspect": aspect,
        "verdict": "not_separated",
        "delta": delta,
        "luck": luck,
    }


def _unsaid(*contrasts: dict[str, Any], doc_change: Callable[[dict[str, Any]], None] | None = None) -> list[EditorFact]:
    """The fact on Kairo's document recommending and comparing 1017 alone, over the planted contrasts and a second
    aspect."""

    def compared(doc: dict[str, Any]) -> None:
        doc["compare"]["arms"] = ["1017"]
        if doc_change is not None:
            doc_change(doc)

    def planted(data: dict[str, Any]) -> None:
        data["exploratory"] = list(contrasts)
        data["aspects"].append({"id": _OTHER, "asked": False, "readings": []})

    return _of(
        _facts(_STORED_KAIRO, recommends=["1017"], doc_change=compared, input_change=planted),
        _UNSAID,
    )


def test_a_clear_difference_on_a_recommended_arm_the_document_never_mentions_is_a_fact() -> None:
    (fact,) = _unsaid(_apart("1017", "speech_unreadable", 0.09, 0.0001), _apart("1017", "greeting_warmth", 0.1, 0.05))

    assert fact.figures[0] == "arm:1017"
    assert "`speech_unreadable`" in fact.fact and "greeting_warmth" not in fact.fact, "5% comes up on any campaign"


@pytest.mark.parametrize("said", ["key", "block"])
def test_a_clear_difference_the_document_cites_or_draws_is_no_fact(said: str) -> None:
    def says(doc: dict[str, Any]) -> None:
        if said == "key":
            doc["decision"][0]["text"] += f" {{aspects.{_LEAD}.contrast.1017.speech_unreadable.delta|pts}} points."
        else:
            doc["claims"][0]["evidence"][0]["query"].update(measures=["speech_unreadable"], arms=[], aspect="")

    assert not _unsaid(_apart("1017", "speech_unreadable", 0.09, 0.0001), doc_change=says)


def test_a_clear_difference_only_left_out_reaches_the_editor_with_the_reason_given() -> None:
    """Naming a loss in the appendix does not settle it: the editor reads the reason beside how clear the loss is."""

    def leaves_out(doc: dict[str, Any]) -> None:
        doc["omitted"] = [
            {"what": "Latency", "why": "Not compared."},
            {"what": "speech_unreadable", "why": "Exploratory."},
        ]

    silent, left_out = _unsaid(
        _apart("1017", "speech_unreadable", 0.09, 0.0001),
        _apart("1017", "greeting_warmth", 0.2, 0.0001),
        doc_change=leaves_out,
    )
    assert silent.path == "" and "speech_unreadable" not in silent.fact
    assert left_out.path == "omitted[1]" and "greeting_warmth" not in left_out.fact
    assert "`speech_unreadable`" in left_out.fact and left_out.fact.endswith('The reason given: "Exploratory."')


def test_a_clear_difference_with_no_better_direction_is_said_as_higher_or_lower() -> None:
    def planted(data: dict[str, Any]) -> None:
        data["descriptive"] = [_apart("1017", "fact_checks", 0.45, 0.0001)]

    (fact,) = _of(_facts(_STORED_KAIRO, recommends=["1017"], input_change=planted), _UNSAID)
    assert "`fact_checks`" in fact.fact and ", higher, " in fact.fact


def test_a_difference_cited_on_another_aspect_is_still_unsaid_on_its_own() -> None:
    def elsewhere(doc: dict[str, Any]) -> None:
        doc["decision"][0]["text"] += f" {{aspects.{_OTHER}.contrast.1017.speech_unreadable.delta|pts}} points."

    assert len(_unsaid(_apart("1017", "speech_unreadable", 0.09, 0.0001), doc_change=elsewhere)) == 1


def test_differences_that_moved_alike_are_one_and_the_rest_past_three_are_counted() -> None:
    (fact,) = _unsaid(
        _apart("1017", "calls_three_times", -0.53, 0.0001),
        _apart("1017", "never_topped_up", 0.53, 0.0001),
        _apart("1017", "b", 0.2, 0.0002),
        _apart("1017", "c", 0.3, 0.0003),
        _apart("1017", "d", 0.4, 0.0004),
        _apart("1017", "e", 0.5, 0.0005),
        _apart("1017", "cost_usd", 0.5, 0.0001),
    )

    assert "`calls_three_times`" in fact.fact and "never_topped_up" not in fact.fact, "one difference, seen twice"
    assert "cost_usd" not in fact.fact, "what it cost to measure an arm is no difference of the arm"
    assert "`b`" in fact.fact and "`c`" in fact.fact and "`d`" not in fact.fact
    assert fact.fact.endswith("; and 2 more.")


def _comparing(
    arms: list[str], measures: list[str], input_change: Callable[[dict[str, Any]], None]
) -> list[EditorFact]:
    """The facts on Kairo's document with page one's table comparing ``arms`` on ``measures``."""
    doc = ReportDoc.model_validate(converted_doc(_STORED_KAIRO))
    object.__setattr__(doc, "compare", SimpleNamespace(arms=arms, measures=measures, against=None))
    return editor_facts(doc, _input(_STORED_KAIRO, input_change))


def test_page_ones_table_says_which_arms_are_compared_and_what_it_draws_is_said() -> None:
    def planted(data: dict[str, Any]) -> None:
        data["exploratory"] = [
            _apart("1017", "speech_unreadable", 0.09, 0.0001),
            _apart("1017", "greeting_warmth", 0.2, 0.0001),
            _apart("qwen3.8-flash", "speech_unreadable", 0.09, 0.0001),
        ]

    (fact,) = _of(_comparing(["1017"], ["passed", "greeting_warmth"], planted), _UNSAID)

    assert fact.figures[0] == "arm:1017", "an arm the table leaves out is not compared, though the prose cites it"
    assert "`speech_unreadable`" in fact.fact and "greeting_warmth" not in fact.fact, "the table draws it"


def test_a_cost_page_ones_table_compares_is_a_gap_to_explain() -> None:
    (fact,) = _of(_comparing(["1017"], ["production_replicating_cost"], _split), _UNEXPLAINED)
    assert "compare)" in fact.fact


def test_a_difference_said_under_its_complement_is_said_and_a_cost_is_said_by_any_key_reading_it() -> None:
    def says(doc: dict[str, Any]) -> None:
        doc["decision"][0]["text"] += f" {{aspects.{_LEAD}.contrast.1017.calls_three_times.delta|pts}} points."

    assert not _unsaid(
        _apart("1017", "calls_three_times", -0.53, 0.0001),
        _apart("1017", "never_topped_up", 0.53, 0.0001),
        # Shown, as its stored verdict says, so the fields that cite it untagged claim no more than its luck does.
        {**_apart("1017", "production_replicating_cost", 0.001, 0.0001), "verdict": "regressed"},
        doc_change=says,
    )


def test_cost_arms_reads_which_arms_costs_a_key_compares() -> None:
    """A money figure's arm; an uplift's arm and the control it is on; a range over every arm; nothing for a rate."""
    held = _input(_STORED_KAIRO)

    assert cost_arms("cost_per_1k.September", held) == ["September"]
    assert cost_arms("cost.uplift.1017", held) == ["1017", "September"]
    assert cost_arms("cost.uplift_range", held) == ["September", "qwen3.8-flash", "1017"]
    assert cost_arms("arm:1017", held) == []
    assert cost_arms(f"{_ON_1017}.persona.holds_character.delta", held) == []


# --- a high confidence over open caveats ----------------------------------------------------------------------------


def test_a_high_over_open_caveats_is_one_fact_naming_how_many_and_which() -> None:
    doc = converted_doc(_KAIRO)
    left = [caveat["id"] for caveat in doc["confidence"]["caveats"] if caveat.get("material_if") is not None]
    assert doc["confidence"]["form"] == "high_if_immaterial" and left, "the control: Kairo reads high over open caveats"

    (fact,) = _of(_facts(_KAIRO), "high_over_open")

    assert fact.path == "confidence" and fact.figures == []
    count = "1 open caveat" if len(left) == 1 else f"{len(left)} open caveats"
    assert fact.fact == (
        f"The confidence reads high, if the caveats aren't material, over {count}, none of which code proves "
        f"immaterial: {', '.join(f'`{caveat}`' for caveat in left)}."
    )


@pytest.mark.parametrize("form", ["low", "high"])
def test_a_confidence_that_does_not_read_high_over_open_caveats_is_no_fact(form: str) -> None:
    def formed(doc: dict[str, Any]) -> None:
        doc["confidence"]["form"] = form
        if form == "high":
            doc["confidence"]["caveats"] = []

    assert not _of(_facts(_KAIRO, doc_change=formed), "high_over_open")


# --- the converted documents ---------------------------------------------------------------------------------------

#: The facts each later converted document triggers, by kind. Every one that fires is real:
#:
#: - r2 with its gates read in each task fires nothing: two options are undecided on the p95 gate read in each task,
#:   their p95 over every case missing it, and the document cites that very figure for each, which answers it.
#: - s1: the document keeps production where code reads a tradeoff (no option dominates). True; whether the call and
#:   Watch are argued well is the editor's. Its weakest margin is v2's tone floor, on the plain interval, an arm the
#:   document does not recommend, and Watch does not name it. True since bundle shape 65: v4's billing reading is read
#:   on its pass-rate contrast's corrected interval, which is now the bounded one and no longer the weakest, so the
#:   weakest is the tone floor again.
#: - s2: the document recommends beta, at low confidence, where code reads a tradeoff. True.
#: - Kairo: the weakest margin is qwen3.8-flash's reading against the margin, a candidate the call does not pick, and
#:   Watch does not name it. True; the editor weighs whether it matters to keeping September.
#: - cost_served_by on every document but s3: each compares two arms' costs or more somewhere in its prose (an uplift,
#:   two arms' costs per 1,000, a price gap), and its snapshot, converted before arms carried their pricing, states no
#:   routing for any of them. True; whether the page says its costs' routing is unknown is the editor's. s3 compares
#:   no costs.
#: - cost_unexplained on the three whose snapshot has a control and whose prose compares a candidate's cost with its:
#:   s1's split says the gap is all the arm's own calls, and Kairo's and r4's snapshots hold no split. True of each: none
#:   says what its gap is made of.
#: - clear_difference_unsaid on s2, which has no control and reads its arms against the one it recommends: gamma differs
#:   from it clearly on a measure the page says nothing of. True.
#: - untagged_difference on those whose snapshot has an arm to read the others against: the luck, or that none is held,
#:   of what each field cites. True of each; the editor weighs the words.
#: - r4: the weakest margin is f16's on music facts, which the document does not recommend, and its decision block has no
#:   Watch entry. True.
#: - s2's runs recorded orchestration time, which nothing compares, and its question asks about latency; page one names no
#:   such measure (``aim_not_compared``). True.
#: - Every document but s2 reads high, if the caveats aren't material, over caveats it leaves open (``high_over_open``,
#:   added 2026-10-29 after a stored page printed that line above four uncleared caveats). True of each: s2 is low,
#:   and every other one's form is high_if_immaterial; whether each high stands is the editor's.
#: - condition_no_clause on every document that wrote what a caveat bears on where its condition goes ("only for the
#:   lean", "Material in the same direction"), before the page said it after "which matters if". True of each.
_SERVED = "cost_served_by"
_REMARK = "condition_no_clause"
_EXPECTED: dict[str, list[str]] = {
    "prototype2/r2-with-its-gates-read-in-each-task": [_REMARK, _REMARK, _SERVED, "high_over_open"],
    "prototype2/r2-with-one-gate": [_REMARK, _REMARK, _SERVED, "high_over_open"],
    "prototype2/r3-without-its-configs": [_REMARK, _SERVED, "high_over_open"],
    "prototype2/s1": [
        "call_vs_dominance",
        "weakest_not_in_watch",
        _REMARK,
        _REMARK,
        _SERVED,
        _UNEXPLAINED,
        _UNTAGGED,
        "high_over_open",
    ],
    "prototype2/s2": ["call_vs_dominance", _SERVED, "clear_difference_unsaid", "aim_not_compared", _UNTAGGED],
    "prototype2/s3": ["high_over_open"],
    "prototype3/kairo": ["weakest_not_in_watch", _REMARK, _SERVED, _UNEXPLAINED, _UNTAGGED, "high_over_open"],
    "prototype3/r1": [_REMARK, _SERVED, "high_over_open"],
    "prototype3/r2": [_REMARK, _SERVED, "high_over_open"],
    "prototype3/r3": [_REMARK, _SERVED, "high_over_open"],
    "prototype3/r4": ["weakest_not_in_watch", _SERVED, _UNEXPLAINED, _UNTAGGED, "high_over_open"],
}


def test_every_later_document_is_pinned() -> None:
    assert sorted(_EXPECTED) == sorted(LATER_DOCS)


@pytest.mark.parametrize("name", LATER_DOCS)
def test_each_later_document_triggers_only_the_facts_that_hold(name: str) -> None:
    assert [fact.kind for fact in _facts(name)] == _EXPECTED[name]


# --- never a refusal, never the story ------------------------------------------------------------------------------


@pytest.mark.parametrize("misfit", list(MISFITS))
def test_no_fact_raises_on_a_misfit_input(misfit: str) -> None:
    """Every later document against the misfit input, each as written and recommending every arm the input holds at
    once (validity would refuse either; the facts read what they can)."""
    report_input = ReportInput.model_validate(MISFITS[misfit]())
    every_arm = [arm.id for arm in report_input.arms]
    for name in LATER_DOCS:
        for recommends in (None, every_arm):
            doc = converted_doc(name)
            if recommends is not None:
                doc["recommends"] = recommends
            facts = editor_facts(ReportDoc.model_validate(doc), report_input)
            assert all(isinstance(fact, EditorFact) and fact.fact for fact in facts)


def test_an_arm_the_snapshot_does_not_hold_is_written_as_the_document_wrote_it() -> None:
    facts = _facts(_KAIRO, recommends=["ghost"])

    # Kairo's cost comparisons raise cost_served_by whatever it recommends (the converted documents' pins say why).
    assert [fact.kind for fact in facts] == [
        "call_vs_dominance",
        "weakest_not_in_watch",
        _REMARK,
        _SERVED,
        _UNEXPLAINED,
        _UNTAGGED,
        "high_over_open",
    ]
    assert facts[0].fact.endswith("the document recommends `ghost`.")


@pytest.mark.parametrize(
    ("name", "recommends"),
    [(_EACH_TASK, ["brisk-s.high.r1"]), (_S1, ["v3"]), (_KAIRO, None), (_STORED_KAIRO, None)],
)
def test_facts_are_byte_identical_when_only_the_story_changes(name: str, recommends: list[str] | None) -> None:
    def told_as(story: str) -> Callable[[dict[str, Any]], None]:
        def change(doc: dict[str, Any]) -> None:
            _uncite(*_UNDECIDED)(doc)
            doc["story"] = story

        return change

    written = [
        [fact.model_dump_json() for fact in _facts(name, recommends=recommends, doc_change=told_as(story))]
        for story in ("decision", "tradeoff", "diagnosis", "status", "exploratory")
    ]

    assert written[0]
    assert all(each == written[0] for each in written)


def test_no_fact_tells_the_editor_what_to_conclude() -> None:
    """Facts state what holds: none says what should, must or ought to be done."""
    facts = [
        *_facts(_KAIRO),
        *_facts(_R1, recommends=["atlas-l"]),
        *_facts(_S1, recommends=["v3"]),
        *_facts(_R4, recommends=["f64"]),
        *_facts(_S1, recommends=["v2"], input_change=_unasked("billing")),
        *_facts(_EACH_TASK, doc_change=_uncite(*_UNDECIDED)),
        *_unsaid(_apart("1017", "speech_unreadable", 0.09, 0.0001)),
    ]
    advice = ("should", "must", "ought", "consider", "needs to")

    # The seven planted kinds, cost_served_by, which every one of these documents' cost comparisons raises,
    # cost_unexplained, which every one against a control raises, high_over_open, which every one reading high over open
    # caveats raises, the planted clear difference, and untagged_difference.
    assert len({fact.kind for fact in facts}) == 13
    assert not [fact.fact for fact in facts if any(word in fact.fact.lower() for word in advice)]


# --- a brace in a name the snapshot holds ---------------------------------------------------------------------------


def _renamed(
    path: tuple[str | int, ...], match: tuple[str, str] | None, value: str
) -> Callable[[dict[str, Any]], None]:
    """One name in the input set to ``value``: at ``path``, or in each item of the list there whose ``match`` field
    holds the given value."""

    def change(data: dict[str, Any]) -> None:
        node: Any = data
        for step in path[:-1]:
            node = node[step]
        if match is None:
            node[path[-1]] = value
            return
        field, held = match
        for item in node:
            if item.get(field) == held:
                item[path[-1]] = value

    return change


def _replaced(old: str, new: str) -> Callable[[dict[str, Any]], None]:
    """Every whole JSON string ``old`` in the input, and every ``old|`` cell id, rewritten with ``new``."""

    def change(data: dict[str, Any]) -> None:
        text = json.dumps(data).replace(f'"{old}"', f'"{new}"').replace(f'"{old}|', f'"{new}|')
        data.update(json.loads(text))

    return change


def test_a_brace_in_a_criterion_label_is_written_as_it_is() -> None:
    facts = _of(
        _facts(
            _R1, recommends=["atlas-l"], input_change=_renamed(("criteria", "label"), ("id", "p95"), "Latency {p95}")
        ),
        "gate_failed",
    )

    assert ["misses the declared gate Latency {p95} in " in fact.fact for fact in facts] == [True] * 4
    assert facts[0].figures == ["arm:atlas-l", "criteria.p95.atlas-l.billing.value", "criteria.p95.threshold"]


def test_a_brace_in_a_task_name_is_written_as_it_is() -> None:
    facts = _of(
        _facts(
            _R1, recommends=["atlas-l"], input_change=_renamed(("tasks", "name"), ("id", "billing"), "Billing {beta}")
        ),
        "gate_failed",
    )

    assert " in Billing {beta}: 3.60 s against 3 s." in facts[0].fact
    assert facts[0].figures == ["arm:atlas-l", "criteria.p95.atlas-l.billing.value", "criteria.p95.threshold"]


def test_a_brace_in_a_cell_id_is_written_as_it_is() -> None:
    """r3 with its complex row's id braced: Nano-XS few-shot misses the cell floor in that row's news cell."""
    facts = _of(
        _facts("prototype3/r3", recommends=["nano-xs.few"], input_change=_replaced("complex", "{complex}")),
        "gate_failed",
    )

    assert [fact.figures for fact in facts] == [
        ["arm:nano-xs.few", "criteria.cell_floor.nano-xs.few.{complex}.news.value", "criteria.cell_floor.threshold"]
    ]
    assert " in cell {complex}.news: " in facts[0].fact


def test_a_brace_in_an_aspect_name_and_a_floor_key_is_written_as_it_is() -> None:
    def braced(data: dict[str, Any]) -> None:
        _renamed(("aspects", "name"), ("id", "billing"), "Billing {x}")(data)
        _replaced("tone/rate_drop/reply.cites_policy", "tone/{rate}")(data)

    facts = _of(_facts(_S1, recommends=["v3"], input_change=braced), "warning_unanswered")

    assert [fact.figures for fact in facts] == [["arm:v3"], ["arm:v3"]]
    assert "floor billing/rate_drop/* on Billing {x} reads unclear" in facts[0].fact
    assert "floor tone/{rate} on tone reads unclear" in facts[1].fact


def test_a_brace_in_a_bar_measure_is_written_as_it_is() -> None:
    def missed(data: dict[str, Any]) -> None:
        data["bars"] = [
            {
                "aspect": "billing",
                "arm": "v3",
                "measure": "{m}",
                "bar": 1.0,
                "direction": "higher_is_better",
                "status": "missed",
            }
        ]

    facts = _of(_facts(_S1, recommends=["v3"], input_change=missed), "warning_unanswered")

    assert [fact.figures for fact in facts][-1] == ["arm:v3"]
    assert "it misses the bar on {m} on billing" in facts[-1].fact


def test_a_brace_in_a_guardrail_name_is_written_as_it_is() -> None:
    facts = _of(_facts(_R4, recommends=["f64"], input_change=_breached(name="{tone}")), "adoption")

    assert [(fact.figures, "breached the guardrail on {tone}." in fact.fact) for fact in facts] == [
        (["arm:f64", "arm:prod"], True)
    ]


def test_a_brace_in_an_arm_the_snapshot_does_not_hold_is_written_as_it_is() -> None:
    facts = _of(_facts(_KAIRO, recommends=["gh{o}st"]), "call_vs_dominance")

    assert [fact.figures for fact in facts] == [["arm:September"]]
    assert facts[0].fact.endswith("the document recommends `gh{o}st`.")


def test_a_brace_in_an_undecided_criterion_label_is_written_as_it_is() -> None:
    def braced(data: dict[str, Any]) -> None:
        _renamed(("criteria", "label"), ("id", "p95"), "Latency {p95}")(data)

    facts = _of(_facts(_EACH_TASK, doc_change=_uncite(*_UNDECIDED), input_change=braced), "undecided_implied")

    assert ["is undecided on Latency {p95}, which" in fact.fact for fact in facts] == [True, True]
    assert facts[0].figures == [
        "arm:atlas-m.high.r1",
        "measure.latency_ms.atlas-m.high.r1.p95",
        "criteria.p95.threshold",
    ]


def test_a_brace_in_an_unasked_aspect_name_is_written_as_it_is() -> None:
    def braced(data: dict[str, Any]) -> None:
        _unasked("billing")(data)
        _renamed(("aspects", "name"), ("id", "billing"), "Billing {x}")(data)

    facts = _of(_facts(_S1, recommends=["v2"], input_change=braced), "settled_loss_unasked")

    assert [fact.figures for fact in facts] == [
        ["arm:v2", "aspects.billing.reading.v2.interval", "aspects.billing.reading.v2.margin"]
    ]
    assert "reading on Billing {x}, which the campaign" in facts[0].fact
