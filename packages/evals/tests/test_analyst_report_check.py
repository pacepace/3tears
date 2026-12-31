"""``report_check``: a draft report document read on its snapshot as the store and the editor read it.

Contracts held here (``ops.analyst.report_check``, ``actions.analyst_write``):

- **a clean draft** (each converted document of the second and third prototypes, and a plain draft on every fixture
  snapshot) comes back with no verdict, and its page, read page by page, is the editor's page text
  (``doc_page_text(build(doc, input, strict=True))``) line for line: the same function, never a second rendering;
- **each invariant's planted negative** comes back as a verdict under its number, and a page that does not build is
  one more verdict with no page to read; a draft with no Method item is no ``report-doc/1`` document, so invariant 6
  is the call's refusal;
- **a draft that does not read** (not JSON, or not a document) is refused as the call, naming the field at fault,
  with a recovery line that carries a draft that validates;
- **paging**: a result stays within one result's budget whatever its verdicts: they come first, grouped so each remedy
  is stated once, as many as fit, and those that do not are read by ``verdict_offset``, so every verdict is reachable
  and none is cut unsaid; the page's lines are paged by ``offset``, never by a next call that writes the draft back;
- **read-only and idempotent**: the same draft twice is byte-identical, a draft that differs only in ``story`` reads
  the same, and nothing is written to the store;
- **the cut**: the action is the analyst tool's, in the blocks workflow; the editor's cut does not carry it, and the
  ``evals`` tool, the editor's cut and the analyst tool's other actions serve the bytes they served before it.
"""

from __future__ import annotations

import json
from hashlib import sha256
from typing import Any

import pytest

from packages.evals.tests.analyst_support import KAIRO, TEXT_BUDGET, action_calls, fixture_inputs, fixture_snapshots
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import OpsFixture, ops_fixture
from packages.evals.tests.report_doc_support import LATER_DOCS, converted_doc, snapshot_of
from threetears.evals.actions import ActionOutcome, Caller, MountedTool, analyst_tools, eval_catalogue, standard_tools
from threetears.evals.actions.analyst import analyst_actions
from threetears.evals.actions.catalogue import catalogue_primer
from threetears.evals.analysis.analyst.snapshot import frozen_input
from threetears.evals.analysis.report.doc_page.build import build
from threetears.evals.analysis.report.doc_page.text import doc_page_text
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.analysis.report.doc_page.checks import check_report_doc
from threetears.evals.analysis.report.doc_page.store import doc_verdicts
from threetears.evals.kernel.report_doc import ReportDoc, report_doc_prose
from threetears.evals.storage import InMemoryDocumentStore

#: The scope the converted documents' snapshots are frozen in, and a caller in it.
_SCOPE = "uni-1"
_CALLER = Caller(scope_id=_SCOPE, identity="agent:test")

#: The Kairo document of the third prototype, which the negatives are planted in.
_KAIRO = "prototype3/kairo"
#: Where Kairo's recommendation reads.
_RECOMMENDATION = ("decision", 0, "text")


class _WritesCounted(InMemoryDocumentStore):
    """The in-memory store, counting every write it is asked to make."""

    def __init__(self) -> None:
        """Start with no write counted."""
        super().__init__()
        self.writes = 0

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Count, then store."""
        self.writes += 1
        super().upsert(document, if_match=if_match, create_only=create_only)

    def merge_fields(self, doc_id: str, scope_id: str, fields: dict[str, Any]) -> bool:
        """Count, then merge."""
        self.writes += 1
        return super().merge_fields(doc_id, scope_id, fields)

    def delete(self, doc_id: str, scope_id: str) -> bool:
        """Count, then delete."""
        self.writes += 1
        return super().delete(doc_id, scope_id)


def _seeded(store: InMemoryDocumentStore | None = None) -> OpsFixture:
    """The toy host, with the snapshot of every later converted document stored in its scope."""
    fixture = ops_fixture(store=store)
    for name in LATER_DOCS:
        fixture.host.eval_host.storage.save_report_snapshot(snapshot_of(name))
    return fixture


def _analyst() -> MountedTool:
    (spec,) = analyst_tools()
    return eval_catalogue().mount(spec)


def _editor() -> MountedTool:
    (spec,) = analyst_tools(role="editor")
    return eval_catalogue().mount(spec)


def _input(name: str) -> ReportInput:
    return ReportInput.model_validate(snapshot_of(name).report_input)


async def _check(fixture: OpsFixture, name: str, doc: Any, **more: Any) -> ActionOutcome:
    arguments = {"action": "report_check", "snapshot_id": snapshot_of(name).id, "doc": doc, **more}
    return await _analyst().call(arguments, host=fixture.host, caller=_CALLER)


async def _read_whole(fixture: OpsFixture, name: str, doc: Any, **more: Any) -> tuple[list[ActionOutcome], list[str]]:
    """Every result of a check, following ``unread_from`` from the first, and the page's lines they hold."""
    results: list[ActionOutcome] = []
    lines: list[str] = []
    offset: int | None = 0
    while offset is not None:
        outcome = await _check(fixture, name, doc, offset=offset, **more)
        assert outcome.ending == "ok" and outcome.structured is not None, outcome.text
        results.append(outcome)
        structured = outcome.structured
        offset = structured["unread_from"]
        count = (offset if offset is not None else structured["total"]) - structured["offset"]
        lines += structured["page"].split("\n") if count > 0 else []
    return results, lines


def _flat(structured: dict[str, Any]) -> list[tuple[int, str, str, str]]:
    """A result's verdicts, out of their groups: each as its invariant, path, fault and remedy, in order."""
    return [
        (group["invariant"], fault["path"], fault["fault"], group["remedy"])
        for group in structured["verdicts"]
        for fault in group["faults"]
    ]


def _change(doc: dict[str, Any], where: tuple[str | int, ...], value: Any) -> dict[str, Any]:
    node: Any = doc
    for step in where[:-1]:
        node = node[step]
    node[where[-1]] = value
    return doc


# --- a clean draft ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", LATER_DOCS)
async def test_a_clean_converted_draft_has_no_verdict_and_its_page_is_the_editors_page_text(name: str) -> None:
    """Read page by page, the page is ``doc_page_text`` of the strict build, line for line, and nothing more."""
    fixture = off_loop(_seeded)
    raw = converted_doc(name)
    results, lines = await _read_whole(fixture, name, raw)
    expected = doc_page_text(build(ReportDoc.model_validate(raw), _input(name), strict=True)).splitlines()

    assert lines == expected
    for outcome in results:
        assert outcome.structured is not None
        assert outcome.structured["verdicts"] == [] and outcome.structured["passes"] is True
        assert outcome.structured["total"] == len(expected)
        assert len(outcome.text) <= TEXT_BUDGET, len(outcome.text)


@pytest.mark.parametrize("name", [*fixture_inputs(), KAIRO])
async def test_a_plain_draft_reads_cleanly_on_every_fixture_snapshot(name: str) -> None:
    """The contract walk's draft (no call, every caveat open, one block drawn whole) passes on every snapshot."""
    store = InMemoryDocumentStore()
    fixture = off_loop(ops_fixture, store=store)
    snapshot = fixture_snapshots(_SCOPE)[name]
    off_loop(fixture.host.eval_host.storage.save_report_snapshot, snapshot)
    (action,) = [action for action in analyst_actions() if action.name == "report_check"]
    calls = action_calls(action, frozen_input(snapshot), snapshot.id)
    assert calls, "the control: every fixture draws a block"
    for arguments in calls:
        outcome = await _analyst().call(arguments, host=fixture.host, caller=_CALLER)
        assert outcome.ending == "ok" and outcome.structured is not None, outcome.text
        assert outcome.structured["verdicts"] == [], outcome.text
        assert outcome.structured["page"], outcome.text
    first = await _analyst().call(calls[0], host=fixture.host, caller=_CALLER)
    assert first.structured is not None
    total, unread = first.structured["total"], first.structured["unread_from"]
    assert first.structured["progress"] == (
        f"all {total} lines of the page shown"
        if unread is None
        else f"lines 1 to {unread} of {total} of the page shown; {total - unread} unread: send the same draft again "
        f"with offset={unread}"
    )


# --- the invariants' verdicts ------------------------------------------------------------------------------------


def _unknown_arm(doc: dict[str, Any]) -> dict[str, Any]:
    return _change(doc, ("recommends",), ["no-such-arm"])


def _typed_digit(doc: dict[str, Any]) -> dict[str, Any]:
    return _change(doc, _RECOMMENDATION, doc["decision"][0]["text"] + " It is 12 percent cheaper.")


def _query_naming_nothing(doc: dict[str, Any]) -> dict[str, Any]:
    return _change(doc, ("claims", 0, "evidence", 0, "query", "measures"), ["nope"])


def _caveat_left_out(doc: dict[str, Any]) -> dict[str, Any]:
    caveats = doc["confidence"]["caveats"]
    return _change(doc, ("confidence", "caveats"), [entry for entry in caveats if entry["id"] != "judge_uncalibrated"])


def _plain_high(doc: dict[str, Any]) -> dict[str, Any]:
    return _change(doc, ("confidence", "form"), "high")


def _slot_word(doc: dict[str, Any]) -> dict[str, Any]:
    return _change(doc, _RECOMMENDATION, doc["decision"][0]["text"] + " See why_not.")


@pytest.mark.parametrize(
    ("invariant", "plant", "builds"),
    [
        (0, _unknown_arm, False),
        (1, _typed_digit, True),
        (2, _query_naming_nothing, False),
        (3, _caveat_left_out, True),
        (4, _plain_high, True),
        (5, _slot_word, True),
    ],
    ids=["validity", "a typed digit", "a block that does not draw", "a caveat left out", "a plain high", "a slot word"],
)
async def test_each_invariants_planted_negative_comes_back_as_its_verdict(
    invariant: int, plant: Any, builds: bool
) -> None:
    """The verdict is the one checker's (``doc_verdicts``), whole, ahead of the page; a page that does not build is one
    more verdict, at the field the strict build stopped at, and leaves no page to read."""
    fixture = off_loop(_seeded)
    doc = plant(converted_doc(_KAIRO))
    outcome = await _check(fixture, _KAIRO, doc)
    draft = ReportDoc.model_validate(doc)
    checked = [(v.invariant, v.path, v.fault, v.remedy) for v in doc_verdicts(draft, _input(_KAIRO))]
    checks = [(v.invariant, v.path, v.fault, v.remedy) for v in check_report_doc(draft, _input(_KAIRO))]

    assert outcome.ending == "ok" and outcome.structured is not None, outcome.text
    verdicts = _flat(outcome.structured)
    assert invariant in {verdict[0] for verdict in verdicts}, outcome.text
    assert invariant in {check[0] for check in checks}, (
        "the plant is found by its own check, not only by the page build"
    )
    assert outcome.structured["passes"] is False
    assert outcome.structured["verdicts_total"] == len(verdicts)
    assert outcome.structured["verdicts_unread_from"] is None
    assert sorted(verdicts) == sorted(checked), "every verdict the one checker finds, and no other"
    if builds:
        assert outcome.structured["page"] and outcome.structured["total"] > 0
    else:
        unbuilt = checked[len(checks) :]
        assert checked[: len(checks)] == checks and len(unbuilt) == 1, "a page that does not build is one more verdict"
        assert verdicts[-1] == unbuilt[0], "the page's verdict follows the checks'"
        assert outcome.structured["page"] == "" and outcome.structured["total"] == 0
        assert outcome.structured["unread_from"] is None
        assert outcome.structured["progress"].startswith("no page: the draft does not build")
    assert outcome.text.index("verdicts (") < outcome.text.index("progress: "), "verdicts come first"


async def test_a_draft_with_no_method_item_is_refused_as_the_call_since_it_is_no_document() -> None:
    """Invariant 6 holds a document built without validation; a draft sent to the tool is validated first."""
    fixture = off_loop(_seeded)
    outcome = await _check(fixture, _KAIRO, _change(converted_doc(_KAIRO), ("method",), []))

    assert outcome.ending == "refused" and outcome.is_error
    assert "doc is not a report-doc/1 document: method: List should have at least 1 item" in outcome.text


# --- a draft that does not read ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("doc", "fault"),
    [
        ('{"schema": "report-doc/1", "story": ', "doc is not JSON (Expecting value, line 1 column 37): "),
        ({"schema": "report-doc/1"}, "doc is not a report-doc/1 document: story: Field required; headline: "),
        (
            _change(converted_doc(_KAIRO), ("claims", 0, "evidence"), []),
            "doc is not a report-doc/1 document: claims[0].evidence: List should have at least 1 item",
        ),
    ],
    ids=["not JSON", "not a document", "a field out of bounds"],
)
async def test_a_draft_that_does_not_read_is_refused_naming_the_field_with_a_recovery_that_validates(
    doc: Any, fault: str
) -> None:
    fixture = off_loop(_seeded)
    outcome = await _check(fixture, _KAIRO, doc)

    assert outcome.ending == "refused" and outcome.is_error and outcome.structured is None
    lines = outcome.text.splitlines()
    assert lines[0] == "refused: report_check was called with values it cannot take:"
    assert lines[1].startswith("- doc: Value error, " + fault), lines[1]
    assert "send the draft as one report-doc/1 object (or its JSON text whole)" in lines[1]
    assert outcome.recovery is not None
    recovery = outcome.recovery.as_data()
    assert lines[-1] == "recovery: " + json.dumps(recovery, separators=(",", ":"), ensure_ascii=False)
    assert recovery["parameters"] == ["doc"]
    assert recovery["accepted"] == ["snapshot_id", "doc", "limit", "offset", "verdict_offset"]
    assert recovery["see"] == {"action": "help", "topic": "report_check"}
    example = recovery["example"]
    assert example["action"] == "report_check"
    ReportDoc.model_validate(example["doc"])


async def test_a_draft_sent_as_its_json_text_reads_as_the_object() -> None:
    fixture = off_loop(_seeded)
    raw = converted_doc(_KAIRO)
    as_object = await _check(fixture, _KAIRO, raw, limit=4)
    as_text = await _check(fixture, _KAIRO, json.dumps(raw), limit=4)

    assert (as_text.text, as_text.structured) == (as_object.text, as_object.structured)


# --- paging ------------------------------------------------------------------------------------------------------


async def test_every_result_of_a_few_verdicts_carries_them_all_and_pages_by_offset_never_the_draft_written_back() -> (
    None
):
    fixture = off_loop(_seeded)
    doc = _plain_high(converted_doc(_KAIRO))
    results, lines = await _read_whole(fixture, _KAIRO, doc, limit=5)
    whole = await _check(fixture, _KAIRO, doc, limit=200)
    assert whole.structured is not None

    assert len(results) > 2, "the control: more than two pages"
    assert lines == doc_page_text(build(ReportDoc.model_validate(doc), _input(_KAIRO), strict=True)).splitlines()
    total = whole.structured["total"]
    assert total == len(lines)
    for index, outcome in enumerate(results):
        structured = outcome.structured
        assert structured is not None
        assert structured["verdicts"] == whole.structured["verdicts"] != []
        assert structured["offset"] == index * 5
        assert "next" not in structured and "\nnext: " not in outcome.text
        assert doc["headline"] not in outcome.text, "the draft is never written back"
    assert results[0].structured is not None
    assert results[0].structured["progress"] == (
        f"lines 1 to 5 of {total} of the page shown; {total - 5} unread: send the same draft again with offset=5"
    )
    last = results[-1].structured
    assert last is not None and last["unread_from"] is None and last["progress"].endswith(", the last of them")
    past = await _check(fixture, _KAIRO, doc, offset=total)
    assert past.structured is not None and past.structured["page"] == ""
    assert past.structured["progress"] == f"no line from offset={total}: the page has {total} lines, read from offset=0"


async def test_a_default_result_is_sized_to_one_result_and_its_progress_names_the_next_offset() -> None:
    fixture = off_loop(_seeded)
    first = await _check(fixture, _KAIRO, converted_doc(_KAIRO))
    assert first.structured is not None

    assert len(first.text) <= TEXT_BUDGET, len(first.text)
    unread = first.structured["unread_from"]
    assert unread is not None, "the control: Kairo's page runs past one result"
    assert first.structured["progress"].endswith(f"send the same draft again with offset={unread}")


# --- read-only and idempotent -------------------------------------------------------------------------------------


async def test_the_same_draft_twice_is_byte_identical_and_nothing_is_written() -> None:
    store = _WritesCounted()
    fixture = off_loop(_seeded, store)
    before = store.writes
    for doc in (converted_doc(_KAIRO), _plain_high(converted_doc(_KAIRO)), _unknown_arm(converted_doc(_KAIRO))):
        first = await _check(fixture, _KAIRO, doc)
        second = await _check(fixture, _KAIRO, doc)
        assert (first.text, first.structured) == (second.text, second.structured)

    assert store.writes == before


async def test_a_draft_that_differs_only_in_its_story_reads_the_same() -> None:
    fixture = off_loop(_seeded)
    for doc in (converted_doc(_KAIRO), _plain_high(converted_doc(_KAIRO))):
        told = await _check(fixture, _KAIRO, doc, limit=200)
        other = "decision" if doc["story"] != "decision" else "exploratory"
        retold = await _check(fixture, _KAIRO, _change(dict(doc), ("story",), other), limit=200)
        assert doc["story"] != other, "the control"
        assert (told.text, told.structured) == (retold.text, retold.structured)


# --- the cut -------------------------------------------------------------------------------------------------------


def _digest(texts: list[str]) -> str:
    return sha256("\n\x00\n".join(texts).encode()).hexdigest()


def _served(tool: MountedTool) -> list[str]:
    """Every text a tool serves without a call to an action: its description, input, help, topics and primer."""
    texts = [tool.description, json.dumps(tool.input_schema(), sort_keys=True), tool.help_index()]
    texts += [tool.help_page(action.name) for action in tool.actions]
    for topic in tool.spec.topics:
        texts.append(topic.text())
        texts += list((topic.pages() if topic.pages is not None else {}).values())
    return [*texts, catalogue_primer([tool])]


#: What the ``evals`` tool and the editor's cut of the analyst tool served before ``report_check``, as digested by
#: :func:`_digest` over :func:`_served`. The ``evals`` digest moved once since, at the develop merge that brought in the
#: read bounds (#1000: narrowed-read disclosures in pivot, history and frontier, and an export paged inside a run), and
#: again when a run's summary gained ``cap_checked_on_estimates`` (W4 PRICE), the one field its help page now lists,
#: and again when ``analysis_generate`` moved to the report writer (W4 GEN): its summary and detail, and
#: ``analysis_estimate``'s, describe the report budget, and the estimate gains ``bound`` and ``unchecked``; and again
#: when the report view read the stored report document (W4 VIEW): ``report_read`` takes ``report_doc_id`` and
#: ``include_sessions``, its result carries ``doc`` and ``needs_regeneration``, and it and ``analyses_list`` drop the
#: planner's wording.
#: The editor's cut and the analyst tool moved at #993: the figure-key grammar they teach words its ``usd`` filter for
#: money's one form per family (and its ``usd_per_1k`` filter its ruler moved per 1,000,000 under a cent), and its
#: examples render money in it. All three moved again when the evals tool gained ``analyst_gaps_list`` (and its
#: ``since``, its bounded read and its issue text's safeguards), and both analyst cuts' ``capability_gap`` gained
#: ``kind``, ``figure_keys`` and ``calls``, their bounds, and says who stores the gap. The editor's moved again when a
#: tool whose only write is an appended note came to say why it is not marked read-only (its description). The evals
#: tool's moved again when campaign_create's and campaign_update's name came to state its cap and where the detail goes,
#: and when a campaign's line came to carry its title, outcome_short and the rest a list page shows, and again when a
#: report stored with its editor's findings open became a draft: analyses_list's line and report_read's result gained draft.
#: The evals tool's moved again when a campaign's line gained aspect_runs (its runs by aspect), and
#: analyses_list's needs_regeneration came to say report_read renders a memo over another shape's bundle code-only.
#: The editor's moved again when the weakest margin's keys gained `weakest.interval`, the interval its worst case is
#: read on (the figure-key grammar it serves).
#: The evals tool moved again when the campaign name's cap came into its parameters' schema (maxLength) and the
#: campaign line's report gained draft.
#: The editor's moved again when an aspect's keys gained its pass rule (`graded_by`, `pass_rule`, `pass_threshold`,
#: `no_criterion`) and a contrast's what its test counted (`n_cases`, `control_n_cases`, `paired`, `pairing_r`), in the
#: figure-key grammar it serves.
#: The evals tool moved again when the report writer's actions joined it (writer_template_create, writer_case_mint,
#: writer_case_archive, writer_promotion).
#: The evals tool moved again when writer_case_mint gained stratum (the kind of case it is).
#: The evals tool moved again when writer_pairwise joined it (the pairwise pass over a writer campaign, as a job).
#: The evals tool moved again when writer_promotion gained pairwise_job (the pass whose report is its primary reading)
#: and its help came to state the decision rule that reads it.
#: The evals tool moved again when writer_promotion's help came to say a regressed reading keeps on too few cases, that
#: order consistency below 0.7 voids the primary, and that it reports the finished-only reading and the cases to settle.
#: The evals tool moved again when writer_case_mint gained skill (the skill its withheld notes are checked against),
#: and withhold came to name that skill rather than the shipped one.
#: The evals tool moved again when the three reporter actions left it (reporter_case_freeze, reporter_cases_list,
#: reporter_case_archive), campaign_record's help and the report format's description stopped naming the memo, and
#: the archive reason's description stopped naming a reporter case.
#: The evals tool moved again when a memo analysis came to read code-only, as a plan's does: analyses_list's and
#: report_read's help, and the listing line's basis, findings, verdict and needs_regeneration, stopped saying a memo
#: is laid out as written.
#: The evals tool moved again when analysis_generate's and analysis_estimate's model argument came to be described as
#: the report writer's model, not the analysis generator's.
#: The evals tool moved again when campaign_create's and campaign_update's aspects description stopped saying a question
#: of a control needs a margin (owner, 2026-11-06): the margin is optional, a question without one a superiority one.
#: The evals tool moved again when writer_promotion's result gained stopping_line (the declared stopping rule's line),
#: and when scope_export's help and export_run_ids' description came to say named runs past the ceiling page as the
#: scope does, where two or more were refused.
#: The evals tool moved again when campaign_export joined it: a read action that pages a campaign's closure, the
#: documents, profile and manifest the writer-case mint reads.
#: The evals tool moved again when campaign_export's help came to say a closure past the host's ceiling
#: (OpsHost.campaign_export_max_bytes) is refused, naming the bytes reached, and is exported once with the command line.
#: The evals tool moved again when writer_promotion's result gained one_editor (whether the two arms ran one editor, so
#: the promotion sentence names only readings the comparison counts).
#: The evals tool moved again when campaign_export's built_by description came to say it is provenance the mint never
#: imports (its operator names the factory with --host).
#: The evals tool moved again when campaign_create's and campaign_update's floors description came to say a floor never
#: blocks or removes an option and, read broken on an asked aspect, caps the candidate's standing in the dominance read.
#: The evals tool moved again when campaign_create's and campaign_update's aspects description gained an axis's
#: reader_name (what every page calls the lever; omitted, the name the host declares for it).
#: The evals tool's help names JobsStarted's notices on every action that starts a job: what admitting the work found
#: and did not refuse it for, such as a served-model check that could not be made. EvalSummary's fields include
#: n_not_judged: the cases a run's cost cap left unjudged.
#: The evals tool moved again when runs_list and campaigns_list came to page by default (#1145; owner ruling
#: 2026-11-14, a cursor with a default): each gained cursor and limit, its help a paging line, and its result next
#: (and runs_list's filtered). Nothing else it serves moved.
#: The evals tool moved again when judge_case_author and judge_cases_freeze came to write a judge template's next
#: revision for a case added to one that holds cases: each one's help says so, and their result gained revision,
#: superseded_template_id, carried and stranded_case_sets. Nothing else it serves moved.
#: The evals tool moved again when it gained two actions (#1160): run_remeasure and runs_attest_definitions, a host's
#: doors to re-read a stored run's measures and to state the measure definitions stored runs ran under. Each adds
#: its line to the tool's description and its help page; no other action's text moved.
#: The evals tool moved again when the out-of-run ledger gained the purpose ``reviewer`` (a model's reading of a blind
#: read's sheet; core v15.19): spend_list's purpose filter lists it. Nothing else it serves moved.
#: The evals tool moved again when runs_attest replaced runs_attest_definitions (#1187): one action states either
#: coordinate of stored runs, their measure definitions or their served model, with a ``coordinate`` and a
#: ``served_model`` parameter and one result shape. No other action's text moved.
#: The evals tool moved again when runs_attest's ``coordinate`` came to be the closed set of attestable coordinates
#: (``AttestableCoordinate``: measure_definition, served_model), where its schema had listed template and rig too
#: (#1187). No other action's text moved.
#: The evals tool moved again when runs_attest's help came to say what a served-model statement does (#1187): it is
#: recorded on the run with the results whose candidate rows named no model, read through, and rewrites no row; the
#: help had said it was written to each such row. No other action's text moved.
#: The evals tool moved again when a frontier came to store that its contestants' definitions differ (#1187): the
#: frontier lens's help lists ``definitions_apart`` among the fields ``FrontierResult`` returns. No other text moved.
#: The evals tool moved again when it gained the blind read's host door (#1178, chunk A2): seven actions
#: (blind_read_create, _sheet, _answer, _review, _close, _get, blind_reads_list), each a help page and a help-index line
#: with its parameters in the input schema; and campaign_record says who made the call (made_by, person, call_model,
#: on_behalf_of: its summary, detail, parameters and example). Nothing else it serves moved.
#: The evals tool moved again when blind_read_close's help page gained one sentence, the recovery a caller can find
#: from the door: "A close whose ratings were not all written (the store refused one) is completed by closing again,
#: which writes the ones missing." Diffed against the text served before: nothing else moved.
#: Taken again over runs_attest's text (#1187) when both met: diffed against the text served without the door, the
#: only lines that moved are the door's and campaign_record's above.
#: result_regrade reports and settles claim criteria (#1287 S4)
#: The evals tool moved again when it gained the claim read's host door (#1287): seven actions (claim_read_create,
#: _sheet, _answer, _close, _repeat, _get, claim_reads_list), each a help page and a help-index line with its
#: parameters in the input schema. Diffed against the text served before: nothing else moved (the description, the
#: topics and the primer are as they were).
#: The evals tool moved again when it gained the label queue (label_queue_list and label_queue_rate, each a help page
#: and a help-index line, their parameters in the input schema: handle, draft_by) and scheduled runs gave a launch its
#: spend mode and its own metered-call ceiling: run_launch's and launch_estimate's spend_mode and max_metered_calls, and
#: the RunLine run_archive and run_label return gained spend_mode. Diffed against the text served before: nothing else
#: moved (the description, the topics and the primer are as they were).
#: The evals tool moved again when runs_list gained spend_mode_filter: its parameter in the input schema and on its
#: help page, its detail naming it, and RunListing's spend_mode in what it returns. Diffed against the text served
#: before: nothing else moved.
#: The evals tool moved again when it gained judge_repeat and judge_repeat_estimate: each a help page and a help-index
#: line, and their names in the input schema's action list (their parameters, run_id and result_ids, were there
#: already). Diffed against the text served before: nothing else moved.
#: The evals tool moved again when it gained judge_repeat_agreement (a help page, a help-index line, its name in the
#: input schema's action list). Diffed against the text served before: nothing else moved.
#: The evals tool moved again when bars_propose came to propose on judged dimensions: its help page's detail names
#: them. Diffed against the text served before: nothing else moved.
#: The evals tool moved again when bars_propose came to take a schedule as its baseline: its summary (in the help index
#: too), detail, parameters and result fields, and the input schema's ``schedule``. Diffed against the text served
#: before: nothing else moved.
#: The evals tool moved again when an exploratory campaign came to name its arms and a reference (#1438): the arms,
#: exploratory and control-run descriptions, campaign_create's and campaign_update's details, campaign_update's new
#: ``campaign_arms`` parameter, and blind_read_create's detail. Diffed against the text served before: nothing else
#: moved.
#: The evals tool moved again when a campaign came to record what was decided about each arm (#1437): the new
#: campaign_disposition action (its help page, its line in help and its parameters), and the descriptions of arm,
#: made_by, call_model and on_behalf_of, which it shares with campaign_record and which now say "decision" where they
#: said "call". Diffed against the text served before: nothing else moved.
#: The evals tool moved again when a re-measure came to hold claim tallies to the host's current cuts (#1439): the
#: Remeasure that run_remeasure returns gained cuts_recorded and recut on its help page. Diffed against the text served
#: before: nothing else moved.
#: The evals tool moved again when a campaign read came to name one aspect and several pair reads to share one sitting
#: (#1397): blind_read_create's and claim_read_create's new ``read_aspect`` and details, and the new
#: blind_read_sitting_create, blind_read_sitting and blind_read_sitting_answer actions (their help pages, their lines in
#: help and their parameters). Diffed against the text served before: nothing else moved.
#: The evals tool moved again when a result's claim criteria came to be graded again under today's definition: the new
#: result_regrade_claims action (its help page, its line in help, its name and ``max_regrade_cost_usd`` in the input
#: schema), and result_regrade's ``claims_definition`` (its parameter, in the input schema too, its detail naming the
#: price ceiling and the action that applies it, and its Regrade's claims_definition, claims_redefined and
#: claim_ceiling_usd). Diffed against the text served before: nothing else moved.
#: The evals tool moved again with the claims re-grade's boundary fixes: result_regrade_claims's detail says a second
#: call grades again what the first lost, and that re-graded web readings pool apart from a live search's. Diffed
#: against the text served before: nothing else moved.
#: The evals tool moved again when a re-grade report came to list a criterion lost under today's definition apart from
#: the redefined ones (#1479): result_regrade's ``claims_definition`` detail names ``claims_lost`` (in the input schema
#: and its help page), result_regrade's and result_regrade_claims's details name the lost criteria beside the redefined
#: ones, and its Regrade's fields gain ``claims_lost``. Diffed against the text served before: nothing else moved.
#: The evals tool moved again when one re-grade of a result came to apply at a time, in any process (#1475):
#: result_regrade_claims's detail names the result's re-grade guard and the refusal a second applier meets. Diffed
#: against the text served before: nothing else moved.
#: The evals tool moved again when sweep_launch came to take a spend mode (#1487): its help page lists `spend_mode`.
#: Diffed against the text served before: nothing else moved.
#: The evals tool moved again when unverifiable claims came to be re-checked on the web after the run (#1553): the
#: action list, the input schema (its ``recheck_*`` and ``max_recheck_cost_usd`` parameters), the help index and a help
#: page gain ``claim_recheck``. Diffed against the text served before: nothing else moved.
#: The evals tool moved again when an aspect's design came to declare its primary readings (#1551): the campaign
#: actions' ``aspects`` description names ``primary_readings``, and campaign_create takes ``primary_readings`` for the
#: aspects it adopts (its help page and input schema list it). With each of those as it was, the digest is the one
#: before: nothing else moved. The two landed together for discodon-search-extract.25, the digest serving both.
#: The evals tool moved again when unit dimensions came to be summarized, read blind and labelled (#1566): run_get's help
#: page lists the summary's ``unit_dimensions``, and blind_read_create's and label_queue_list's details say how a unit
#: dimension is asked and listed. Diffed against the text served before: nothing else moved.
#: The evals tool moved again when label_queue_list came to serve one person's queue of a blind read: its ``rater``
#: parameter and its detail, and that parameter's one wording on the sheets that already took it (blind_read_sheet,
#: blind_read_sitting, claim_read_sheet) and in the input schema; and label_queue_rate's help page lists the ``rater``
#: it returns. Diffed against the text served before: nothing else moved.
#: The evals tool moved again when campaign_export came to read a page's documents alone (#1328): its help says a page
#: call reads the closure's links and its own page's documents, so a page holds at most the host's ceiling and one
#: document past it is refused, where a closure past it was. Nothing else it serves moved.
#: The evals tool moved again when an estimate came to carry the launch's spend mode and what its kind disclosed (#1618):
#: launch_estimate's help page lists ``spend_mode`` and ``notices`` among what it returns. Diffed against the text served
#: before: nothing else moved.
#: The evals tool moved again when blind_reads_list came to page (#1233) and a closed blind read's line to name the
#: ratings it lacks (#1234): blind_reads_list's help gains ``cursor`` and ``limit``, a paging line and ``next`` in what it
#: returns, blind_read_get's gains a sentence, and each action returning a read's line lists ``ratings_stored`` and
#: ``ratings_missing``; and when result_regrade's ``claims_definition`` came to say it reads the run's own template
#: revision (#1627; its help page and the input schema); and when a job's status came to say why a report was refused
#: and when a cancel was asked (``refusals``, ``cancel_requested_at``, in what each action returning one lists; #1633,
#: #1274); and when the input schema came to say ``control_from_run_id`` accepts null (#1256). Diffed against the text
#: served before: nothing else moved.
#: The evals tool moved again when analyses_list, insights_list and claim_reads_list came to page (#1171): each help page
#: gains ``cursor`` and ``limit``, a paging line and ``next`` in what it returns; and when analyses_undescribable's
#: detail stopped saying it reads each analysis's variant index on every call (#1385). Diffed against the text served
#: before: nothing else moved.
#: The evals tool moved again when a campaign came to declare its arms before any run (#1517): campaign_create's detail and
#: example, campaign_update's and campaign_runs_add's details. Diffed against the text served before: nothing else moved.
#: The evals tool moved again when an aspect came to declare what its pass is made of: ``pass_checks`` in campaign_create,
#: and in the aspects' description there and in campaign_update. Diffed against the text served before: nothing else moved.
#: The evals tool moved again when campaign_create and campaign_update came to take ``volume_per_month`` (#1126).
#: The evals tool moved again when analyst_gaps_list's detail came to name code's own suspect gaps: a tool that broke, and
#: an internal id printed on a page.
#: The evals tool moved again when campaign_runs_add came to put a run already in an aspect on its arm where it was on
#: none. Diffed against the text served before: that action's detail alone.
#: It moved again when a campaign came to be decided on what it named (owner ruling, 2026-12-24). Diffed against the text
#: served before: ``primary_readings`` alone, in the input and in ``campaign_create`` and ``campaign_update``.
#: Moved again when a margin came to be said as the drop you accept. Diffed against the text served before: the sentence on
#: what a margin is, in ``campaign_create``'s detail and in its and ``campaign_update``'s ``aspects``.
#: The evals tool moved again when an action's parameters came to refuse what its operation refuses of the arguments
#: alone: the rule sentences written into parameter descriptions (claim_items and per_stratum "Not with" the other,
#: schedule "Name exactly one of the two", cursor read "with the filters that page was read with",
#: second_judge_config_ids naming each dim ``<context>.<dim>``), in the input schema and on each help page listing them,
#: and the two patterns the schema states (bars_overridden's items, built_by). And campaign_create's example declares a
#: floor and campaign_update's names the control, beside a description, the values a remedy step leaves to its taker.
#: Diffed against the text served before: nothing else moved.
#: The evals tool moved again when the ``aspects`` of campaign_create and campaign_update came to say what ``planned_looks``
#: is, and analyses_undescribable's result gained ``unreadable``. Diffed against the text served before: nothing else moved.
#: The evals tool moved again when a judge campaign came to ask the scope's prompts. Diffed against the text served before:
#: judge_cases_freeze's detail, which says what asks a criterion the launch names no config for, and the fields run_get
#: returns, which gained ``judge_config_ids`` and ``judge_prompts_text``.
_EVALS_BYTES = "14ef216b4bfe54e0063337647f9cce6b37890a8dafdbbeb081b9174fd3da1ebd"
#: The editor's and the analyst's moved again when arms_compare's help came to say a paired row cites the cases its
#: contrast's test read (``cases``), and when the figure-key grammar's line on money per reply came to say a bare key
#: reads per 1,000 replies under a cent and in plain dollars from a cent up (one money form per figure type).
#: The editor's and the analyst's moved again when money came to read to two significant figures per amount, cents at
#: least whatever its size (owner ruling, 2026-11-07): the `usd` filter's line says so, and the grammar's
#: `cost_per_month` example reads "$1,892.00".
#: The editor's and the analyst's moved again when each measure came to one form per page, in the figure-key grammar
#: they serve: the key
#: grammar's `signed` line (a criterion's gap and the weakest margin read as a bare distance, signed only when a writer
#: asks, ``{criteria.p95.fast.v2.gap|signed}`` reading "+520 ms"), and, in the editor's, the stratum, aspect-stratum,
#: cell and criterion examples read at their measure's one precision on the page ("-15.0", "55.0%", "90.0%").
#: The editor's and the analyst's moved again when ``count.failures`` came to count the trials the pass rule failed, the
#: scoreboard's ``failed``: the counts family's line reads "the examples kept and the trials the pass rule failed", and,
#: in the editor's, the count and scoreboard keys say the two count the same trials.
#: The editor's and the analyst's moved again when the grammar came to teach how likely luck is (a contrast's `luck`,
#: `range` and `verdict`, the `said` and `tag` filters), an arm's key to print its name alone, and ``contrasts_list`` and
#: ``arms_compare`` to say which question the luck answers and which the interval.
#: The editor's and the analyst's moved again when the grammar came to teach what an arm's cost is made of, a cost as a
#: multiple of the control's, a contrast's likely `range` and its A/A check, and ``contrasts_list`` to list the
#: exploratory comparisons beside the corrected ones.
#: The editor's and the analyst's moved again when the grammar came to name a measure recorded and compared on no arm
#: (``not_compared.<measure>``).
#: The editor's alone moved again when a cost source's luck and share of the gap came to be withheld with the luck of the
#: whole cost: the grammar's line on them says a share is stated only where luck "is measured and" would not easily give
#: the gap. Diffed against the text served before: nothing else moved.
#: The editor's and the analyst's moved again when a reading's rerun came to be sized for the test that decides it,
#: with its cost: ``settle_cases``'s page says a margin's and a paired pass-rate row's sizes are the strict test's,
#: from the spread of one case's change, and that such a row prices each size; and, in the editor's, the grammar's
#: ``settle.margin.``, ``settle.floor.`` and ``settle.passed.`` lines say the same and list ``cases``, the
#: ``cost_needed`` fields and the detectable gaps, and ``cost.unreported.``'s says a missing cost is not counted, never
#: "reported none". Diffed against the text served before: those five lines in the editor's, the one in the analyst's.
#: The editor's and the analyst's moved again when money came to read cents under $100 and whole dollars from it (owner
#: ruling, 2026-12-24): the `usd` and `usd_whole` lines. The editor's moved too when one cost gap came to be read over the
#: cases both arms ran, and a monthly cost over several aspects as a range over them (#1126).
#: The editor's moved again when two arms with no control came to be sized as paired where their pair reading states
#: the spread of their case differences: the grammar's ``settle.passed.`` line says which basis a row is, and that the
#: size is the same with a control or without. Diffed against the text served at 7f95a5103: that line alone. That
#: commit's own text had already left its pin by two money lines, which this pin takes with it and which are the money
#: rule's to answer for: ``usd_whole``'s example reads "$1,892" (was "$1,900"), in the analyst's too, and
#: ``cost_per_month.``'s line no longer says "two significant figures from $100".
#: Moved again when a cost gap over several aspects came to read from the least to the most, and a price to name the
#: aspect it is read on (#1126): the `cost.gap.` and `price.` lines; and when the cost page came to say
#: "a substituted delivery", the engine's own term, for a host's.
#: The editor's moved again when a rerun came to be levelled by the claim it would be read as, and a size to have one
#: account: the note every separation family carries (``spread.``, ``compare.`` and the six ``settle.`` families) says
#: which sizes are a normal approximation and which the strict test's; ``settle.margin.``'s line says its sizes are at
#: the one level the rerun is judged at; ``settle.passed.``'s says why two candidates beside a control are not paired.
#: Diffed against the text served before: those eight lines.
#: The editor's and the analyst's moved again when ``caveats_list`` came to name a check a pass is made of that was read
#: on no trial of one arm (``pass_check_unread``), and when every size of a pass rate came to be the strict test's:
#: ``settle_cases``'s detail says two arms nothing pairs are sized for it too, as if they ran different cases. In the
#: editor's, the grammar's ``settle.margin.``, ``settle.floor.`` and ``settle.passed.`` lines say the same, that
#: ``cases`` counts the cases both arms ran, and that a floor with several rates open is sized on the one that needs
#: most. Diffed against the text served before: those five lines, and in the analyst's the two actions' details.
#: The editor's moved again when a bar on a pass rate came to be sized for the interval a rate is read on:
#: ``settle.criteria.``'s line says so, and the note every separation family carries says a size is a normal
#: approximation except where its line says otherwise. Diffed against the text served before: those eight lines.
#: Both moved again when a cost came to read per 1,000,000 wherever cents cannot tell its family apart, and when
#: ``pass_check_unread`` came to be said of any share of an arm's trials, not of none alone. Diffed against the text
#: served before: the three money lines and that kind's words.
#: Both moved again when better and worse came to mean more than luck over the whole campaign (owner ruling, 2026-12-24).
#: Diffed against the text served before: what ``contrasts_list`` says its interval is, and, in the editor's, what the
#: grammar's ``contrast.`` line says it is and what its ``settle.passed.`` line says ``detectable_gap_strict`` reads.
#: The editor's moved again when two arms' pass rates came to be sized for the test that calls one better or worse, at the
#: level of the look that would read the rerun, and once more when that line was cut to fit its help page. Diffed
#: against the text served before: the grammar's ``settle.passed.`` line alone.
#: The editor's moved again when a quick comparison's range came to be the interval its call is read on, which holds zero up
#: to a luck of 5%, never 10%. Diffed against the text served before: the ``contrast.`` line, which no longer says that
#: a range holds zero exactly where luck is over 10%.
#: The editor's moved again when a claim that a drop stays inside its margin came to pay for its looks. Diffed against the
#: text served before: the grammar's ``settle.margin.`` line, on the level a rerun is judged at.
#: The editor's and the analyst's moved again when a called gap came to be said in one word (owner ruling, 2026-12-25).
#: Diffed against the text served before: the grammar's ``tag`` line, whose tags are "shown", "likely, not shown", "could be
#: chance" and "a lead", and, in the editor's cut alone, the ``contrast.`` line, whose example verdict reads "shown worse".
#: The editor's and the analyst's moved again when arm_ids came to refuse an arm named twice: its description says
#: "none named twice" (the editor's input schema, and arms_compare's and settle_cases's help pages in both). Diffed
#: against the text served before: nothing else moved.
_EDITOR_BYTES = "91bae5f86cbed393b39df21d4e86f9b13f1f4b46ec7aa55030700d06330559b1"

#: The analyst tool's actions before ``report_check``, in help's order, and the digest of their help pages, the tool's
#: description and its topics.
_ANALYST_ACTIONS_BEFORE = [
    "report_snapshot_freeze",
    "campaign_overview",
    "readings_list",
    "contrasts_list",
    "measure_read",
    "examples_list",
    "caveats_list",
    "figure_keys_check",
    "options_dominance",
    "decision_sensitivity",
    "measure_breakdown",
    "arms_compare",
    "settle_cases",
    "price_tradeoff",
    "levers_effects",
    "block_catalog",
    "block_render",
    "capability_gap",
]
#: Moved when each measure came to one form per page: the figure-key grammar's `signed` line, a criterion's gap and the weakest margin signed
#: only when a writer asks (``{criteria.p95.fast.v2.gap|signed}`` reads "+520 ms").
#: Moved again when ``count.failures`` came to count the trials the pass rule failed: the counts family's line reads
#: "the examples kept and the trials the pass rule failed".
#: Moved again when the grammar and the two contrast actions came to say how likely luck is, and again for
#: the keys of cost sources, multiples and likely ranges, and a contrast between two arms where neither is the control
#: (see _EDITOR_BYTES), and again for money's one rule (see there too).
#: Moved again for the sizes and cost of a reading's rerun (see _EDITOR_BYTES): ``settle_cases``'s page alone.
#: Moved again by ``usd_whole``'s example alone, "$1,892" for "$1,900" (see _EDITOR_BYTES): the text served at
#: 7f95a5103 had left the pin by that line.
#: Moved again for the `cost.gap.` and `price.` lines (see _EDITOR_BYTES).
#: Moved again for ``caveats_list``'s and ``settle_cases``'s details (see _EDITOR_BYTES).
#: Moved again for ``contrasts_list``'s interval (see _EDITOR_BYTES).
#: Moved again for the ``tag`` line (see _EDITOR_BYTES).
#: Moved again when arm_ids came to refuse an arm named twice: arms_compare's and settle_cases's help pages say "none
#: named twice".
_ANALYST_BYTES = "e19352e8c23331af9130e342caf6e518e98376e795c4fca14087d6bc497a1d82"


def test_the_evals_tool_serves_the_bytes_it_served_before() -> None:
    assert _digest(_served(eval_catalogue().mount(standard_tools()[0]))) == _EVALS_BYTES


def test_the_editors_cut_lacks_report_check_and_serves_the_bytes_it_served_before() -> None:
    editor = _editor()
    assert "report_check" not in {action.name for action in editor.actions}
    assert _digest(_served(editor)) == _EDITOR_BYTES


def test_report_check_is_an_action_of_the_analyst_tool_in_the_blocks_workflow_and_the_others_are_unchanged() -> None:
    analyst = _analyst()
    names = [action.name for action in analyst.actions]
    assert names == [*_ANALYST_ACTIONS_BEFORE[:-1], "report_check", _ANALYST_ACTIONS_BEFORE[-1]]
    assert [spec.name for spec in analyst_tools()] == ["evals_analyst"], "an action, not a new tool"
    action = analyst.action("report_check")
    assert action is not None and action.workflow == "Investigate: blocks" and action.permission == "read"
    texts = [analyst.description, *(analyst.help_page(name) for name in _ANALYST_ACTIONS_BEFORE)]
    texts += [topic.text() for topic in analyst.spec.topics]
    assert _digest(texts) == _ANALYST_BYTES


async def test_the_editor_calling_report_check_is_refused_as_an_action_its_cut_goes_without() -> None:
    fixture = off_loop(_seeded)
    arguments = {"action": "report_check", "snapshot_id": snapshot_of(_KAIRO).id, "doc": converted_doc(_KAIRO)}
    outcome = await _editor().call(arguments, host=fixture.host, caller=_CALLER)

    assert outcome.ending == "refused"
    assert outcome.text.startswith("refused: report_check is not on tool evals_analyst: ")


# --- many verdicts -----------------------------------------------------------------------------------------------


def _steps(path: str) -> list[str | int]:
    """A prose field's path as the steps into the document: ``claims[2].text`` is ``claims``, ``2``, ``text``."""
    steps: list[str | int] = []
    for part in path.split("."):
        name, _, rest = part.partition("[")
        steps.append(name)
        steps += [int(index.rstrip("]")) for index in rest.split("[") if index] if rest else []
    return steps


#: The prose fields with a tight length bound, which a planted sentence could push out of shape.
_BOUNDED = frozenset({"headline", "lede", "flag"})


#: What is planted in every prose field: a typed number, and a key naming nothing, which also stops the page building.
_UNBUILT_PLANT = " It is 12 percent off {scoreboard.no-such-arm.reply_cost_usd}."
#: A typed number alone and a longer sentence, so the page still builds and follows the verdicts.
_BUILT_PLANT = " It is 12 percent cheaper, and 3 of 4 tasks agree, by 7 points at the 95th percentile."


def _faulted_everywhere(doc: dict[str, Any], plant: str = _UNBUILT_PLANT) -> dict[str, Any]:
    """The draft with ``plant`` added to every prose field but the bounded ones."""
    for path, _text in report_doc_prose(ReportDoc.model_validate(doc)):
        steps = _steps(path)
        if steps[0] in _BOUNDED:
            continue
        node: Any = doc
        for step in steps[:-1]:
            node = node[step]
        node[steps[-1]] += plant
    return doc


async def test_many_verdicts_stay_within_the_budget_and_every_one_is_reached_by_verdict_offset() -> None:
    """A draft faulted in every prose field: each result fits one result's budget, the verdicts are grouped under their
    remedies, the ones that do not fit are read by ``verdict_offset`` until every one is read, and the page follows
    the last of them."""
    fixture = off_loop(_seeded)
    doc = _faulted_everywhere(converted_doc(_KAIRO))
    whole = check_report_doc(ReportDoc.model_validate(doc), _input(_KAIRO))
    assert len(whole) >= 40, f"the control: {len(whole)} verdicts"
    checked = doc_verdicts(ReportDoc.model_validate(doc), _input(_KAIRO))
    assert checked[:-1] == whole, "the control: the one checker adds the page's refusal to the checks'"

    read: list[tuple[int, str, str, str]] = []
    results: list[dict[str, Any]] = []
    verdict_offset: int | None = 0
    while verdict_offset is not None:
        outcome = await _check(fixture, _KAIRO, doc, verdict_offset=verdict_offset)
        assert outcome.ending == "ok" and outcome.structured is not None, outcome.text
        assert len(outcome.text) <= TEXT_BUDGET, len(outcome.text)
        structured = outcome.structured
        results.append(structured)
        flat = _flat(structured)
        read += flat
        remedies = [(group["invariant"], group["remedy"]) for group in structured["verdicts"]]
        assert len(remedies) == len(set(remedies)), "each remedy is stated once in a result"
        verdict_offset = structured["verdicts_unread_from"]
        if verdict_offset is not None:
            assert structured["page"] == "", "no line of the page while verdicts are unread"
            assert f"unread: send the same draft again with verdict_offset={verdict_offset}" in structured["progress"]
            assert outcome.text.index("verdicts (") < outcome.text.index("progress: ")

    assert len(results) > 1, "the control: the verdicts run past one result"
    # The checks' verdicts, in order, then the one a page that does not build adds, at the field it stopped at: its
    # keys name nothing.
    assert [verdict[:3] for verdict in read[:-1]] == [(v.invariant, v.path, v.fault) for v in whole]
    refused = checked[-1]
    assert read[-1] == (refused.invariant, refused.path, refused.fault, refused.remedy)
    assert all(structured["verdicts_total"] == len(whole) + 1 for structured in results)
    assert results[-1]["progress"].endswith(
        "no page: the draft does not build, so there is none to read (the "
        "last verdict names the field it stopped at); mend the verdicts and "
        "check the draft again"
    )
    typed = [group for group in results[0]["verdicts"] if group["invariant"] == 1]
    assert typed and len(typed[0]["faults"]) > 1, "the control: verdicts share a remedy"


async def test_many_verdicts_on_a_page_that_builds_are_followed_by_the_page() -> None:
    """Typed numbers in every prose field, the page still building: each result fits, every verdict is reached, and
    the page's lines follow the last verdict, read from where the verdicts end."""
    fixture = off_loop(_seeded)
    doc = _faulted_everywhere(converted_doc(_KAIRO), _BUILT_PLANT)
    whole = check_report_doc(ReportDoc.model_validate(doc), _input(_KAIRO))
    assert len(whole) >= 40, f"the control: {len(whole)} verdicts"

    read: list[tuple[int, str, str, str]] = []
    verdict_offset: int | None = 0
    last: dict[str, Any] = {}
    while verdict_offset is not None:
        outcome = await _check(fixture, _KAIRO, doc, verdict_offset=verdict_offset)
        assert outcome.ending == "ok" and outcome.structured is not None, outcome.text
        assert len(outcome.text) <= TEXT_BUDGET, len(outcome.text)
        last = outcome.structured
        read += _flat(last)
        verdict_offset = last["verdicts_unread_from"]

    assert [verdict[:3] for verdict in read] == [(v.invariant, v.path, v.fault) for v in whole]
    expected = doc_page_text(build(ReportDoc.model_validate(doc), _input(_KAIRO), strict=True)).splitlines()
    if not last["page"]:
        assert "the page follows the last verdict" in last["progress"], last["progress"]
    following = await _check(fixture, _KAIRO, doc, verdict_offset=len(whole))
    assert following.structured is not None and len(following.text) <= TEXT_BUDGET
    assert following.structured["verdicts"] == [] and following.structured["page"]
    held = following.structured["unread_from"] or following.structured["total"]
    assert following.structured["page"].split("\n") == expected[:held]
    assert following.structured["progress"].startswith(
        f"verdicts 1 to {len(whole)} of {len(whole)} passed over (verdict_offset={len(whole)})"
    )
