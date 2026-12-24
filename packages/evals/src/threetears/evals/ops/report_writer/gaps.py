"""The gaps a report write noted: each ``capability_gap`` call its sessions made, and code's own notices.

A write's sessions call ``capability_gap`` through the report writer's own mount, which stores nothing
(``analyst_actions(gaps_kept_by="write")``), so the write stores them itself when it ends, whatever the ending, from
what it already holds (:func:`write_gaps`):

- **each call** a session made whose result was not a refusal, read off the session's stored value (the tool call's
  arguments exactly as the model sent them, its result's error flag), with the session's role and name, the model and
  the session's transcript digest as the tally holds it; it is linked to a ``must_fix`` finding when any review's
  ``must_fix`` finding names one of the claims it touches;
- **a tool that broke** (``suspect``): each tool call the package's own code raised on, as the tally holds it
  (``tool_failures``), with what was raised and where, and the call as the model sent it, which reproduces it; a call
  whose arguments are longer than a gap keeps is named by its action alone, its arguments in the session;
- **an id code printed on the stored page** (``suspect``): each internal id above its appendix that no prose typed
  (:func:`~threetears.evals.analysis.report.doc_page.store.page_faults`), with the part that printed it;
- **an unresolved key** (``unresolved_key``): each figure key a checked draft wrote that does not resolve on the
  snapshot, at a field where that draft's check found a verdict, with the key and those verdicts. The drafts and
  their verdicts are the write's own checker's (:class:`CheckedDrafts`, wrapping the checker the write hands the loop),
  and each key is read by the renderer the check reads it by (``figure_keys.render``);
- **a low score** (``editor_score``): each rubric item a review scored 0 or 1, with its score and reason, and whether
  that review held a ``must_fix`` finding. That is evidence, not a link: a finding names a claim and never a rubric
  item, so no finding can be shown to be about the item, and the notice is not ranked as ``must_fix``-linked.

**Keys live in prose.** Every field a report document cites a figure key in is a prose field
(``kernel.report_doc.report_doc_prose``), so a key is read there and nowhere else. A verdict at any other field (a
block's query, a strict build's refusal of a block) is about the block, whose query names arms and measures, never a
key, and writes no ``unresolved_key`` notice.

A notice's need is code's words (``_NOTICE_NEEDS``), so notices of one item, or of any key, group exactly. Nothing
here reads a need, a reason or a finding's words, or chooses anything by them: the records hold what was said.

**A crash mid-write loses that write's gaps**, as it loses the write: they are stored at its end.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from threetears.evals.analysis.errors import UnresolvableReference
from threetears.evals.analysis.report.keys.resolve import keys_in, render
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.doc_page.checks import DocVerdict
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.kernel.analyst_gap import (
    GAP_TEXT_MAX_CHARS,
    EvalAnalystGap,
    GapBounce,
    GapEditorItem,
    GapToolCall,
    GapVerdict,
    analyst_gap_id,
    call_gap_id,
)
from threetears.evals.kernel.report_doc import ReportDoc, report_doc_prose
from threetears.evals.ops.report_writer.analyst import ANALYST_SESSION
from threetears.evals.ops.report_writer.editor import Review, editor_session
from threetears.evals.ops.report_writer.loop import WritingOutcome

__all__ = ["CheckedDrafts", "write_gaps"]

#: The action a gap call names.
_GAP_ACTION: Final = "capability_gap"

#: Each notice's need, in code's words: what the digest groups notices by. ``{action}``, ``{key}`` and ``{n}`` /
#: ``{name}`` are filled from the notice, so a tool's failures are one group; the digest reads a key as a key, so every key notice is one group, and each rubric item's
#: low scores another.
_NOTICE_NEEDS: Final[Mapping[str, str]] = {
    "suspect": "the analyst tool's {action} action broke while a report was written",
    "unresolved_key": "a draft cited a figure key that does not resolve on its snapshot: {key}",
    "editor_score": "the editor scored rubric item {n}, {name}, below 2",
}

#: What a page that prints an internal id is noted as, so every such notice is one group.
_PAGE_NEED: Final = "code printed an internal id on a report's page, above its appendix"

#: What a low score's ``why`` reads when the editor gave no reason.
_NO_REASON: Final = "the editor gave no reason"


@dataclass
class CheckedDrafts:
    """The write's checker, keeping every draft it checked and the verdicts it found, in order.

    :ivar check: The checker the drafts are checked by.
    :ivar checked: Each checked draft and its verdicts, oldest first.
    """

    check: Callable[[ReportDoc], list[DocVerdict]]
    checked: list[tuple[ReportDoc, tuple[DocVerdict, ...]]] = field(default_factory=list)

    def __call__(self, doc: ReportDoc) -> list[DocVerdict]:
        """Check ``doc`` and keep it with what was found.

        :param doc: A draft.
        :return: The checker's verdicts.
        """
        verdicts = self.check(doc)
        self.checked.append((doc, tuple(verdicts)))
        return verdicts


@dataclass(frozen=True, slots=True, kw_only=True)
class _Provenance:
    """Where a write's records come from, the same for each but its session."""

    scope_id: str
    snapshot_id: str
    report_doc_id: str | None
    model: str
    created_by: str
    transcripts: Mapping[str, str]

    def of(self, session: str, role: str) -> dict[str, Any]:  # Any: model fields
        return {
            "scope_id": self.scope_id,
            "snapshot_id": self.snapshot_id,
            "report_doc_id": self.report_doc_id,
            "role": role,
            "session": session,
            "model": self.model,
            "transcript_digest": self.transcripts.get(session),
            "created_by": self.created_by,
        }


def write_gaps(
    *,
    scope_id: str,
    snapshot_id: str,
    report_doc_id: str | None,
    model: str,
    created_by: str,
    outcome: WritingOutcome,
    tally: Mapping[str, Any],  # Any: the tally's JSON
    drafts: CheckedDrafts,
    report_input: ReportInput,
    page_faults: Sequence[DocVerdict] = (),
) -> list[EvalAnalystGap]:
    """Every gap and notice a write noted (the module docstring), ready to store.

    :param scope_id: The scope the report was written in.
    :param snapshot_id: The snapshot it was written from.
    :param report_doc_id: The report the write stored; ``None`` for a write that stored none.
    :param model: The model every session ran on.
    :param created_by: Who asked for the report, as the host names the caller.
    :param outcome: The writing loop's outcome: its sessions and its reviews.
    :param tally: The write's tally as JSON, whose ``transcripts`` hold each session's digest.
    :param drafts: The write's checker, holding every draft it checked.
    :param report_input: The snapshot's report input, which a key is read against.
    :param page_faults: What code itself printed wrong on the stored page; empty for a write that stored none.
    :return: The records, the calls first (session by session, in call order), then the tools that broke, what the page
        printed wrong, the key notices and the low scores; each id once.
    """
    provenance = _Provenance(
        scope_id=scope_id,
        snapshot_id=snapshot_id,
        report_doc_id=report_doc_id,
        model=model,
        created_by=created_by,
        transcripts=tally.get("transcripts", {}),
    )
    records = [
        *_calls(outcome.sessions, outcome.reviews, provenance),
        *_broken_tools(tally.get("tool_failures", ()), outcome.sessions, provenance),
        *_printed_ids(page_faults, provenance),
        *_unresolved_keys(drafts, report_input, provenance),
        *_low_scores(outcome.reviews, provenance),
    ]
    first: dict[str, EvalAnalystGap] = {}
    for record in records:
        first.setdefault(record.id, record)
    return list(first.values())


def _calls(
    sessions: Mapping[str, Mapping[str, Any]],  # Any: each session's JSON
    reviews: Sequence[Review],
    provenance: _Provenance,
) -> Iterator[EvalAnalystGap]:
    """Each ``capability_gap`` call a session made that its tool answered, in session and call order."""
    must_fix_claims = {
        finding.claim for review in reviews for finding in review.findings if finding.severity == "must_fix"
    }
    for name in sessions:
        session, messages = _session(name, sessions)
        refused = {
            block["tool_use_id"]
            for message in messages
            for block in message["content"]
            if block.get("type") == "tool_result" and block.get("is_error")
        }
        answered = {
            block["tool_use_id"]
            for message in messages
            for block in message["content"]
            if block.get("type") == "tool_result"
        }
        for message in messages:
            for block in message["content"]:
                if block.get("type") != "tool_use" or block["id"] in refused or block["id"] not in answered:
                    continue
                arguments = block["input"]
                if arguments.get("action") != _GAP_ACTION:
                    continue
                yield _called(arguments, must_fix_claims, provenance.of(name, str(session["role"])))


def _session(
    name: str,
    sessions: Mapping[str, Mapping[str, Any]],  # Any: each session's JSON
) -> tuple[Mapping[str, Any], list[dict[str, Any]]]:  # Any: JSON objects
    """One session's stored value and its messages, read back from their text."""
    session = sessions[name]["session"] if name == ANALYST_SESSION else sessions[name]
    return session, [json.loads(text) for text in session["messages"]]


def _broken_tools(
    failures: Sequence[Mapping[str, Any]],  # Any: the tally's JSON
    sessions: Mapping[str, Mapping[str, Any]],  # Any: each session's JSON
    provenance: _Provenance,
) -> Iterator[EvalAnalystGap]:
    """Each tool call the package's own code broke on, in the order they broke, with the call that reproduces it."""
    kind = "suspect"
    for failure in failures:
        session, action = failure["session"], failure["action"]
        sent: dict[str, Any] = next(  # Any: the call's JSON arguments
            block["input"]
            for message in _session(session, sessions)[1]
            for block in message["content"]
            if block.get("type") == "tool_use" and block["id"] == failure["call"]
        )
        arguments = {key: value for key, value in sent.items() if key != "action"}
        why = f"{failure['error']} raised in {failure['raised_in']}, in round {failure['round']}"
        if len(json.dumps(arguments, ensure_ascii=False)) > GAP_TEXT_MAX_CHARS:
            arguments, why = {}, f"{why}; the call's arguments are in its session, call {failure['call']}"
        yield EvalAnalystGap(
            id=analyst_gap_id(
                provenance.snapshot_id, kind, session, provenance.transcripts.get(session, ""), failure["call"]
            ),
            kind=kind,
            need=_NOTICE_NEEDS[kind].format(action=action),
            why=why,
            calls=[GapToolCall(action=action, arguments=arguments)],
            **provenance.of(session, failure["role"]),
        )


def _printed_ids(faults: Sequence[DocVerdict], provenance: _Provenance) -> Iterator[EvalAnalystGap]:
    """Each internal id code printed on the stored page, by the analyst's session, whose document the page is."""
    kind = "suspect"
    transcript = provenance.transcripts.get(ANALYST_SESSION, "")
    for fault in faults:
        yield EvalAnalystGap(
            id=analyst_gap_id(provenance.snapshot_id, kind, ANALYST_SESSION, transcript, fault.fault),
            kind=kind,
            need=_PAGE_NEED,
            why=f"{fault.path}: {fault.fault}",
            **provenance.of(ANALYST_SESSION, "analyst"),
        )


def _called(
    arguments: Mapping[str, Any],  # Any: the call's JSON arguments, which the action validated
    must_fix_claims: set[str],
    where: dict[str, Any],  # Any: model fields
) -> EvalAnalystGap:
    """One answered gap call as its record: its arguments read as the action read them, whitespace trimmed."""
    kind = str(arguments.get("kind", "missing")).strip()
    need, why = str(arguments["need"]).strip(), str(arguments["why"]).strip()
    snapshot_id = str(arguments["snapshot_id"]).strip()
    claims = [str(claim).strip() for claim in arguments.get("claim_ids", [])]
    return EvalAnalystGap(
        id=call_gap_id(snapshot_id, kind, need, why),
        kind=kind,
        need=need,
        why=why,
        workaround=str(arguments["workaround"]).strip(),
        claim_ids=claims,
        figure_keys=[str(key).strip() for key in arguments.get("figure_keys", [])],
        calls=[
            GapToolCall(
                action=str(call["action"]).strip(),
                arguments={key: value for key, value in call.items() if key != "action"},
            )
            for call in arguments.get("calls", [])
        ],
        must_fix=bool(must_fix_claims & set(claims)),
        **{**where, "snapshot_id": snapshot_id},
    )


def _unresolved_keys(
    drafts: CheckedDrafts, report_input: ReportInput, provenance: _Provenance
) -> Iterator[EvalAnalystGap]:
    """Each figure key a checked draft wrote that does not resolve, at a field its check found a verdict at."""
    names = {arm.id: arm.name for arm in fact_arms(report_input)}
    # A key is read as the check read it: off the page, which is not built here, so in forms of its own, built once
    # from its input as its page builds them.
    forms = PageForms.of(report_input)
    for submission, (doc, verdicts) in enumerate(drafts.checked, start=1):
        if not verdicts:
            continue
        for path, text in report_doc_prose(doc):
            at = [verdict for verdict in verdicts if verdict.path == path]
            if not at:
                continue
            try:
                keys = keys_in(text)
            except UnresolvableReference:
                # NOSILENT: the field's braces name no key at all; its own verdict says so, and there is no key to note
                continue
            for key in keys:
                assert key.span is not None
                written = text[key.span[0] : key.span[1]]
                try:
                    render(written, names, forms=forms)
                except UnresolvableReference as refused:
                    yield _unresolved(submission, path, written, str(refused), at, provenance)


def _unresolved(
    submission: int, path: str, key: str, refused: str, at: Sequence[DocVerdict], provenance: _Provenance
) -> EvalAnalystGap:
    kind = "unresolved_key"
    return EvalAnalystGap(
        id=analyst_gap_id(
            provenance.snapshot_id,
            kind,
            ANALYST_SESSION,
            provenance.transcripts.get(ANALYST_SESSION, ""),
            str(submission),
            path,
            key,
        ),
        kind=kind,
        need=_NOTICE_NEEDS[kind].format(key=key),
        why=refused,
        figure_keys=[key],
        bounce=GapBounce(
            submission=submission,
            path=path,
            key=key,
            verdicts=[
                GapVerdict(invariant=verdict.invariant, path=verdict.path, fault=verdict.fault) for verdict in at
            ],
        ),
        **provenance.of(ANALYST_SESSION, "analyst"),
    )


def _low_scores(reviews: Sequence[Review], provenance: _Provenance) -> Iterator[EvalAnalystGap]:
    """Each rubric item a review scored below 2, in round and rubric order."""
    kind = "editor_score"
    for review in reviews:
        session = editor_session(review.round)
        for item in review.items:
            if item.score >= 2:
                continue
            yield EvalAnalystGap(
                id=analyst_gap_id(
                    provenance.snapshot_id, kind, session, provenance.transcripts.get(session, ""), str(item.n)
                ),
                kind=kind,
                need=_NOTICE_NEEDS[kind].format(n=item.n, name=item.name),
                why=item.reason.strip() or _NO_REASON,
                editor_item=GapEditorItem(
                    round=review.round,
                    n=item.n,
                    name=item.name,
                    score=item.score,
                    reason=item.reason,
                    must_fix=review.must_fix,
                ),
                # A finding names a claim, never a rubric item, so no must_fix finding can be shown to be about this
                # item: the review's must_fix is evidence on the item, and the notice ranks with the rest.
                must_fix=False,
                **provenance.of(session, "editor"),
            )
