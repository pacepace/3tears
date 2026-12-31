"""The report editor: one review of a report document, in a session of its own, so nothing the analyst said sways it.

Each review round is a fresh :class:`~threetears.evals.ops.report_writer.session.ToolSession`: its system text is
the skill's ``editor.md`` (``load_skill().editor()``), its tool the ``evals_analyst`` tool on the editor's cut, and its
one user message holds what :func:`review_report` builds from the document and the snapshot's report input alone:

- the page as a reader sees it, every block with its values table
  (:func:`~threetears.evals.analysis.report.doc_page.text.doc_page_text` over a strict
  :func:`~threetears.evals.analysis.report.doc_page.build.build`), a draft's page: no made line, which is written
  only for a stored page, so it is the page the analyst's ``report_check`` shows, line for line;
- the document's ``omitted``, what the analyst saw and left out, with why;
- the computed facts code finds for the editor to weigh
  (:func:`~threetears.evals.analysis.report.doc_page.facts.editor_facts`), labelled as facts and never as verdicts;
- from the second round, the editor's own earlier findings, each with code's stable id (``f<round>.<n>``): the
  previous review's, to check against the revised page, and the ones earlier reviews resolved, so it can see what it
  asked the analyst for.

**Nothing of the analyst's session reaches the editor.** :func:`review_report` takes the document, the snapshot's
report input and the earlier findings, and no message, thinking block or tool result of the analyst's: its signature
has no parameter that could carry one, so the editor judges the page as a reader would, not the reasoning behind it.

**A reversal is named, by structure.** A finding may name the resolved finding it reverses (``reverses``): the
analyst changed the page as that finding asked, and this one asks it to change it back or otherwise. Code checks only
that the id is one of the editor's own findings, no longer open, and that the finding naming it is new in this review
(one already open cannot become a reversal), and never reads what either says. A finding that reverses one blocks nothing (:attr:`Review.blocking`):
a report is not made a draft by its editor's change of mind. A continued finding keeps what it reverses, whatever
the answer leaves out or writes ``null`` for.

**Code scores the review.** The editor's answer is its last fenced JSON block (prose may come before it): every
rubric item, each keyed by ``n`` and named as the rubric names it, scored 0, 1 or 2 with a reason; and findings,
each ``{claim, severity, finding}``. :class:`Review` adds the scores up and says whether the review passes (no item
scores 0 and the total reaches the rubric's pass total); a total or a verdict the editor writes is never read. An
answer that cannot be read is asked for once more, saying what was wrong; a second ends the round ``review_failed``.

**The rubric is the session's own.** The items an answer is read against are the ones the ``editor.md`` the session
started from states (:func:`~threetears.evals.ops.report_writer.rubric.editor_rubric` over its system text), so an
arm under test whose ``editor.md`` renames, adds or reorders an item has its editor's reviews read on that rubric,
never refused against the shipped one. **The pass total keeps the shipped bar's share of the top score**: the shipped
seven items pass at 11 of 14, and a rubric of another size passes at the same share of its own top, rounded up
(:func:`_pass_total`). It is not read from the arm's text: the pass decides whether a report is stored finished, which
the promotion read counts, so an arm that adds an item is held to the bar the shipped rubric is, and rounding up never
lowers it.

**Carried or new, by structure, never by text.** From the second round each finding says which earlier finding it
continues (``continues``: that finding's id, or ``"new"``), and the review lists the earlier findings it finds
resolved (``resolved``). Every earlier finding is accounted for exactly once, continued or resolved, or the answer is
asked for again. A continued finding keeps its id, the round it was first raised (``ReportFinding.since``) and, where
this review gives it another severity, the one it was first raised with (``ReportFinding.raised_as``); a new one gets
an id of this round. Code reads which findings block clearance from those marks (:attr:`Review.blocking`, owner rulings
2026-10-29 and 2026-11-09), never by comparing what two findings say.

**A session is kept.** Every round's session comes back on its outcome as a stored value
(``ToolSession.to_json()``), whatever the ending, a client's failure included, so a later question can resume it.

**Budgets.** A review has :attr:`EditorLimits.calls` tool calls, held by the session before anything is sent, and
every turn is admitted by the report's budget; a turn it refuses ends the round ``over_budget``.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import Any, Final, Literal

from threetears.evals.analysis.analyst.skill import SkillText
from threetears.evals.analysis.report.doc_page.build import build, entry_names
from threetears.evals.analysis.report.doc_page.text import doc_page_text
from threetears.evals.analysis.report.md_parts import one_line
from threetears.evals.analysis.report.doc_page.facts import editor_facts
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.kernel.inner_ceilings import EDITOR_ANSWERS
from threetears.evals.kernel.report_doc import ReportDoc, ReportFinding
from threetears.evals.ops.report_writer.rubric import EditorRubric, editor_rubric, shipped_rubric
from threetears.evals.ops.report_writer.session import PackageDefect, SessionLimits, SessionStop, ToolMount, ToolSession
from threetears.evals.ops.report_writer.tally import ReportBudget, Tally
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.schema.turns import ToolTurnClient

__all__ = [
    "EditorLimits",
    "EditorOutcome",
    "Review",
    "RubricScore",
    "computed_facts",
    "editor_session",
    "review_report",
]

log = get_logger(__name__)

#: The highest score an item takes.
_TOP_SCORE: Final = 2

#: The least total the shipped rubric's items pass with, as the shipped ``editor.md`` states it, when no item scores 0.
_SHIPPED_PASS_TOTAL: Final = 11

#: The shipped bar's share of the shipped rubric's top score (11 of 14), which every rubric's pass total keeps.
_PASS_SHARE: Final = Fraction(_SHIPPED_PASS_TOTAL, len(shipped_rubric().items) * _TOP_SCORE)


def _pass_total(items: int) -> int:
    """The least total a review of a rubric of ``items`` items passes with: the shipped bar's share of its top score,
    rounded up (the module docstring), so 11 for the shipped seven.

    :param items: The rubric's item count.
    :return: The pass total.
    """
    return math.ceil(_PASS_SHARE * items * _TOP_SCORE)


#: What a finding about the page as a whole names in place of a claim id.
_REPORT: Final = "report"

#: How a finding says it was first raised in this review, where it names no earlier finding it continues.
_NEW: Final = "new"

#: A fact's path that names one of page one's entries, by its index in the document, and the part of it.
_ENTRY_PATH = re.compile(r"\bdecision\[(?P<index>\d+)\](?P<part>\.title|\.text)?")

#: A fenced block: three backticks, an optional language word, the body, three backticks.
_FENCE = re.compile(r"```[A-Za-z]*[ \t]*\n(?P<body>.*?)\n?```", re.DOTALL)


def editor_session(round: int) -> str:
    """The name of the editor's session for a round, which its tally entries and recorded turns are kept under.

    :param round: The round reviewed.
    :return: ``editor-<round>``.
    """
    return f"editor-{round}"


@dataclass(frozen=True, slots=True, kw_only=True)
class EditorLimits:
    """What each review round is held to, so every review ends within a bounded number of calls.

    :ivar calls: The tool calls a review may make.
    :ivar session: What every turn is held to.
    """

    calls: int = 40
    session: SessionLimits = field(default_factory=SessionLimits)

    def __post_init__(self) -> None:
        """Refuse a call budget below 1.

        :raises ValueError: The budget, named.
        """
        if isinstance(self.calls, bool) or not isinstance(self.calls, int) or self.calls < 1:
            raise ValueError(f"the editor's calls is a whole number of at least 1, not {self.calls!r}")


@dataclass(frozen=True, slots=True, kw_only=True)
class RubricScore:
    """One rubric item as the editor scored it.

    :ivar n: The item's number, from 1, in the rubric's order.
    :ivar name: Its name, as the rubric names it.
    :ivar score: 0, 1 or 2.
    :ivar reason: Why, in the editor's words.
    """

    n: int
    name: str
    score: int
    reason: str

    def to_json(self) -> dict[str, Any]:  # Any: a JSON object
        """The item as JSON.

        :return: ``{"n", "name", "score", "reason"}``.
        """
        return {"n": self.n, "name": self.name, "score": self.score, "reason": self.reason}


@dataclass(frozen=True, slots=True, kw_only=True)
class Review:
    """One review of a report document: the rubric's items as scored, and the findings; code adds the scores up.

    :ivar round: The round it reviewed.
    :ivar items: The rubric items, in rubric order.
    :ivar findings: What the editor found for the analyst to change, in its order, each with its id and the round it
        was first raised.
    :ivar resolved: The ids of the previous review's findings this one finds resolved; empty in round 1.
    :ivar pass_total: The least total the review passes with, for its rubric's item count (:func:`_pass_total`); the
        shipped rubric's by default.
    """

    round: int
    items: tuple[RubricScore, ...]
    findings: tuple[ReportFinding, ...]
    resolved: tuple[str, ...] = ()
    pass_total: int = _SHIPPED_PASS_TOTAL

    @property
    def total(self) -> int:
        """The items' scores added up, by code."""
        return sum(item.score for item in self.items)

    @property
    def passes(self) -> bool:
        """Whether the scores pass: no item scores 0 and the total is at least :attr:`pass_total`."""
        return all(item.score > 0 for item in self.items) and self.total >= self.pass_total

    @property
    def must_fix(self) -> bool:
        """Whether any finding is a ``must_fix``, which sends the report back however it scored."""
        return any(finding.severity == "must_fix" for finding in self.findings)

    @property
    def blocking(self) -> tuple[ReportFinding, ...]:
        """The findings that keep the report from being stored finished (owner rulings 2026-10-29, 2026-10-31 and
        2026-11-09): every ``must_fix``, whenever it was raised, and every finding first raised in round 1 as a
        ``must_fix`` that a review carries at ``should_fix``, since downgraded is not resolved. Any other
        ``should_fix`` blocks nothing, a round-1 one included: it sends the report back while revisions remain
        (:attr:`settles`), and then it is stored listed open, never a draft. Nor does a finding that reverses one of
        the editor's own (``ReportFinding.reverses``), at either severity (owner ruling 2026-12-31): the analyst did
        what the editor asked."""
        return tuple(
            finding
            for finding in self.findings
            if finding.reverses is None
            and (finding.severity == "must_fix" or (finding.since <= 1 and finding.raised_as == "must_fix"))
        )

    @property
    def clears(self) -> bool:
        """Whether the report may be stored as finished: the scores pass and no finding blocks (:attr:`blocking`)."""
        return self.passes and not self.blocking

    @property
    def settles(self) -> bool:
        """Whether the report is done with: it clears and no finding is open, so a revision has nothing to resolve.

        A review that clears with a finding open sends the report back while revisions remain, and stores it
        finished, its findings listed open, once they are used.
        """
        return self.clears and not self.findings

    def to_json(self) -> dict[str, Any]:  # Any: a JSON object
        """The review as the stored record keeps it, the total and the pass as code computed them.

        :return: ``{"round", "items", "findings", "resolved", "total", "passes", "must_fix", "blocking"}``,
            ``blocking`` the ids of the findings that block (:attr:`blocking`).
        """
        return {
            "round": self.round,
            "items": [item.to_json() for item in self.items],
            # raised_as is kept only where a review moved a finding's severity: one that kept it is stored as before.
            "findings": [finding.model_dump(mode="json", exclude_none=True) for finding in self.findings],
            "resolved": list(self.resolved),
            "total": self.total,
            "passes": self.passes,
            "must_fix": self.must_fix,
            "blocking": [finding.id for finding in self.blocking],
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class EditorOutcome:
    """How one review round ended.

    :ivar ending: ``reviewed``, a review was read; ``review_failed``, the answer could not be read twice;
        ``over_budget``, the report's budget refused a turn; ``failed``, the model refused, its reply stopped
        short for a cause other than the output cap, the client failed (the provider's failure, after its
        retries, or a reply the client refused after it was paid for), or the package's own code raised
        (:attr:`defect`).
    :ivar round: The round reviewed.
    :ivar review: The review; ``None`` unless ``reviewed``.
    :ivar faults: What kept the last answer from being read; empty unless ``review_failed``.
    :ivar reason: Why a round ended other than ``reviewed``, in a sentence.
    :ivar session: The round's session as a stored value (``ToolSession.to_json()``), whatever the ending: a session
        is resumable, never thrown away.
    :ivar failure: The client's failure a ``failed`` round ended on, when one did, so a caller that records it can
        ask the host what of it is safe to keep (its text may carry a provider's account); never stored.
    :ivar defect: The package's own failure a ``failed`` round ended on, when one did: an internal error, never the
        client's, so never handed to the host's describer; ``failure`` is then ``None``. Never stored.
    """

    ending: Literal["reviewed", "review_failed", "over_budget", "failed"]
    round: int
    review: Review | None = None
    faults: tuple[str, ...] = ()
    reason: str = ""
    session: dict[str, Any] = field(default_factory=dict)  # Any: a JSON object
    failure: Exception | None = field(default=None, compare=False, repr=False)
    defect: PackageDefect | None = field(default=None, compare=False, repr=False)


async def review_report(
    doc: ReportDoc,
    report_input: ReportInput,
    *,
    round: int,
    snapshot: str,
    earlier: Sequence[ReportFinding],
    model: str,
    client: ToolTurnClient,
    mount: ToolMount,
    skill: SkillText,
    tally: Tally,
    budget: ReportBudget,
    limits: EditorLimits | None = None,
    answered: Sequence[ReportFinding] = (),
) -> EditorOutcome:
    """Review a report document in a fresh editor session: the page, ``omitted``, the facts and earlier findings.

    The parameters are everything the editor is given; none carries the analyst's session (the module docstring).

    :param doc: The document, which passed validity and the invariants.
    :param report_input: The report input of the snapshot it was written from.
    :param round: The round reviewed: the analyst's round that submitted the document.
    :param snapshot: The snapshot's id, which every tool call names.
    :param earlier: The previous round's findings; empty in round 1.
    :param answered: The editor's findings that reviews before this one resolved, which a finding of this review may
        name as the one it reverses; empty until a review has resolved one.
    :param model: The model id the client sends to.
    :param client: The client this round's session goes through (``turn_session(editor_session(round), ...)``).
    :param mount: The ``evals_analyst`` tool on the editor's cut, bound to its host and caller.
    :param skill: The editor's system text (``load_skill().editor()``), whose rubric its answers are read against.
    :param tally: The report's tally.
    :param budget: The report's budget (dollars, or tokens and turns).
    :param limits: What the round is held to; :class:`EditorLimits`' defaults when ``None``.
    :return: How the round ended, with its session as a stored value. A failure of the client is the ``failed``
        ending, contained and logged as an error, so the session that led to it is kept; every turn it paid for is in
        the tally. So is a failure the package's own code raised in the round, carried as its ``defect`` (an internal
        error, never described as the client's).
    :raises ValueError: ``skill`` states no rubric that reads; refused before anything is sent (and before the report's
        first turn by the kind's preparation and ``write_report``).
    """
    rubric = editor_rubric(skill.text)
    held = limits if limits is not None else EditorLimits()
    session = ToolSession(
        name=editor_session(round),
        role="editor",
        model=model,
        client=client,
        mount=mount,
        system=skill,
        tally=tally,
        budget=budget,
        limits=held.session,
    )
    session.open_round(round, calls=held.calls)
    try:
        ended = await _reviewed(
            session,
            doc,
            report_input,
            rubric,
            round=round,
            snapshot=snapshot,
            earlier=earlier,
            answered=answered,
            limits=held,
        )
    except Exception as exc:
        # Reported as this round's `failed` ending, so the session is kept beside it, and told apart by where it was
        # raised: the client's failure (a provider's, after its retries; a reply refused after it was paid for),
        # which the engine cannot name by type, or the package's own defect, which is never described as the client's.
        defect = session.defect(exc)
        if defect is None:
            contain(exc, log=log, what=f"the report editor's round {round} failed and ends failed", level="error")
            ended = EditorOutcome(ending="failed", round=round, reason=f"{type(exc).__name__}: {exc}", failure=exc)
        else:
            contain(
                exc, log=log, what=f"the report editor's round {round} ends failed on {defect.line()}", level="error"
            )
            ended = EditorOutcome(ending="failed", round=round, reason=defect.line(), defect=defect)
    return replace(ended, session=session.to_json())


async def _reviewed(
    session: ToolSession,
    doc: ReportDoc,
    report_input: ReportInput,
    rubric: EditorRubric,
    *,
    round: int,
    snapshot: str,
    earlier: Sequence[ReportFinding],
    answered: Sequence[ReportFinding],
    limits: EditorLimits,
) -> EditorOutcome:
    """The round run in its session: the request, the answer, and the one answer asked for again."""
    claims = frozenset(claim.id for claim in doc.claims)
    stop = await session.send(
        _request(doc, report_input, snapshot=snapshot, earlier=earlier, answered=answered, calls=limits.calls)
    )
    faults: tuple[str, ...] = ()
    for answer in range(1, EDITOR_ANSWERS + 1):
        if stop.kind == "over_budget" and stop.reply is None:
            return EditorOutcome(ending="over_budget", round=round, reason=stop.reason)
        if stop.kind == "failed":
            return EditorOutcome(ending="failed", round=round, reason=stop.reason)
        read = _answer(stop, rubric, claims, round, earlier, answered, limits)
        if isinstance(read, Review):
            return EditorOutcome(ending="reviewed", round=round, review=read)
        faults = read
        if answer < EDITOR_ANSWERS:
            stop = await session.send(_ask_again(faults))
    return EditorOutcome(
        ending="review_failed",
        round=round,
        faults=faults,
        reason=f"the editor's answer could not be read after it was asked {EDITOR_ANSWERS} times",
    )


def _request(
    doc: ReportDoc,
    report_input: ReportInput,
    *,
    snapshot: str,
    earlier: Sequence[ReportFinding],
    answered: Sequence[ReportFinding],
    calls: int,
) -> str:
    """The editor's one user message: built from the document and the snapshot's input alone."""
    # A draft's page, as the analyst's report_check shows it: no made line (a draft has no generation record until it
    # is stored) and no findings in Method (the earlier ones are listed below, to check against the page).
    page = doc_page_text(build(doc, report_input, strict=True, findings=(), made=""))
    parts = [
        f"Review the report written from snapshot {snapshot}: every call you make names it as snapshot_id. This "
        f"review has {calls} tool calls.",
        f"The page, as a reader sees it:\n\n{page}",
        "What the analyst left out, and why (omitted):\n" + _omitted(doc),
        "Computed facts, for you to weigh. Code computed each from the snapshot; none is a verdict:\n"
        + computed_facts(doc, report_input),
    ]
    if earlier:
        parts.append(
            "Your findings from the previous round, each by its id, to check against the revised page. Mark each "
            "finding of this review with the id it continues, or new, and list the ids now resolved under resolved, "
            "as editor.md says:\n" + _listed(earlier)
        )
    if answered:
        parts.append(
            "Findings of yours that earlier reviews marked resolved: the analyst changed the page to answer each. "
            "They are not open and take no mark. Where a finding of this review asks the analyst to undo what one of "
            "them asked for, name it under reverses, as editor.md says:\n" + _listed(answered)
        )
    parts.append(
        "Your final message, with no tool call in it, is the review: one fenced JSON object, as editor.md says."
    )
    return "\n\n".join(parts)


def _omitted(doc: ReportDoc) -> str:
    if not doc.omitted:
        return "- nothing"
    return "\n".join(f"- {one_line(item.what)}: {one_line(item.why)}" for item in doc.omitted)


def computed_facts(doc: ReportDoc, report_input: ReportInput) -> str:
    """The facts code computes from the snapshot about a document, as the editor reads them: one line each.

    :param doc: The document.
    :param report_input: Its snapshot's report input.
    :return: The facts, one ``- [kind] path: fact`` line each, or ``- none``. A fact about one of page one's entries
        names it by the title the page prints (:func:`~threetears.evals.analysis.report.doc_page.build.entry_names`),
        never by its index in the document: the page prints the entries in another order than the document writes
        them, and whoever reads these lines reads the page.
    """
    facts = editor_facts(doc, report_input)
    if not facts:
        return "- none"
    entries = entry_names(doc, report_input)
    return "\n".join(
        f"- [{fact.kind}] {_placed(fact.path, entries) or _REPORT}: {_placed(one_line(fact.fact), entries)}"
        + (f" (keys: {', '.join(fact.figures)})" if fact.figures else "")
        for fact in facts
    )


def _placed(text: str, entries: Sequence[str]) -> str:
    """A fact's path, or its sentence, as its reader is shown it: each page-one entry it names by index named by its
    printed name instead, every other field left as it is."""

    def named(entry: re.Match[str]) -> str:
        if int(entry["index"]) >= len(entries):
            return entry.group(0)
        part = ", its title" if entry["part"] == ".title" else ""
        return f"page one's entry {entries[int(entry['index'])]}{part}"

    return _ENTRY_PATH.sub(named, text)


def _listed(findings: Sequence[ReportFinding]) -> str:
    return "\n".join(
        f"- {finding.id} [{finding.severity}{f', reverses {finding.reverses}' if finding.reverses else ''}] "
        f"{finding.claim or _REPORT}: {one_line(finding.finding)}"
        for finding in findings
    )


def _ask_again(faults: Sequence[str]) -> str:
    lines = "\n".join(f"- {one_line(fault)}" for fault in faults)
    return (
        f"Your review could not be read:\n{lines}\n\nAnswer again with the review: one fenced JSON object, as "
        "editor.md says, in a message that calls no tool."
    )


def _answer(
    stop: SessionStop,
    rubric: EditorRubric,
    claims: frozenset[str],
    round: int,
    earlier: Sequence[ReportFinding],
    answered: Sequence[ReportFinding],
    limits: EditorLimits,
) -> Review | tuple[str, ...]:
    """The review a stop carries, or what kept it from being read."""
    if stop.kind == "cut":
        return (
            f"your answer reached the {limits.session.max_tokens}-token output cap before it ended; keep the "
            "thinking shorter",
        )
    if stop.kind == "over_budget":
        return (f"this review's {limits.calls} tool calls are used up, and you called a tool again",)
    text = stop.reply.text if stop.reply is not None else ""
    return _read_review(text, rubric, claims=claims, round=round, earlier=earlier, answered=answered)


def _read_review(
    text: str,
    rubric: EditorRubric,
    *,
    claims: frozenset[str],
    round: int,
    earlier: Sequence[ReportFinding] = (),
    answered: Sequence[ReportFinding] = (),
) -> Review | tuple[str, ...]:
    """The review an editor's answer holds: its last fenced JSON block, read against the session's rubric.

    :param text: The answer's text.
    :param rubric: The rubric of the editor text the session started from.
    :param claims: The claim ids of the document reviewed, which a finding may name.
    :param round: The round reviewed.
    :param earlier: The previous review's findings, which each finding continues or the review resolves.
    :param answered: The findings reviews before this one resolved, which a finding may name as the one it reverses.
    :return: The review, or every fault that keeps it from being read.
    """
    blocks = [match["body"] for match in _FENCE.finditer(text)]
    if not blocks:
        return ("the answer holds no fenced block; end it with the review as one fenced JSON object",)
    try:
        value = json.loads(blocks[-1])
    except json.JSONDecodeError as unread:
        return (f"the last fenced block is not JSON ({unread.msg} at line {unread.lineno}, column {unread.colno})",)
    if not isinstance(value, dict):
        return ("the last fenced block is JSON but not an object; answer {items, findings}",)
    faults: list[str] = []
    names = tuple(item.name for item in rubric.items)
    items = _items(value.get("items"), names, faults)
    findings = _findings(value.get("findings"), claims, faults, round=round, earlier=earlier)
    resolved = _resolved(value, findings, earlier, faults)
    _reversals_hold(findings, earlier, answered, resolved, faults)
    if faults:
        return tuple(faults)
    return Review(round=round, items=items, findings=findings, resolved=resolved, pass_total=_pass_total(len(names)))


def _items(value: object, names: tuple[str, ...], faults: list[str]) -> tuple[RubricScore, ...]:
    """The scored items, read against the rubric's names: item ``n`` is ``names[n - 1]``."""
    if not isinstance(value, list):
        faults.append(f"items is not a list; give all {len(names)} rubric items")
        return ()
    scored: dict[int, RubricScore] = {}
    for index, item in enumerate(value):
        read = _item(item, index, names, faults)
        if read is None:
            continue
        if read.n in scored:
            faults.append(f"items[{index}]: item {read.n} is scored twice")
            continue
        scored[read.n] = read
    missing = [str(n) for n in range(1, len(names) + 1) if n not in scored]
    if missing:
        faults.append(f"items has no readable item {', '.join(missing)}: score every rubric item")
    return tuple(scored[n] for n in sorted(scored))


def _item(item: object, index: int, names: tuple[str, ...], faults: list[str]) -> RubricScore | None:
    where = f"items[{index}]"
    if not isinstance(item, Mapping):
        faults.append(f"{where} is not an object {{n, name, score, reason}}")
        return None
    n, name, score, reason = item.get("n"), item.get("name"), item.get("score"), item.get("reason")
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= len(names):
        faults.append(f"{where}.n is {n!r}, not a rubric item's number (1 to {len(names)})")
        return None
    fault_count = len(faults)
    expected = names[n - 1]
    if not isinstance(name, str) or name.strip().casefold() != expected.casefold():
        faults.append(f"{where}.name is {name!r}; item {n} is named {expected!r}")
    if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= _TOP_SCORE:
        faults.append(f"{where}.score is {score!r}, not 0, 1 or 2")
    if not isinstance(reason, str) or not reason.strip():
        faults.append(f"{where}.reason is empty; give the reason for the score")
    if len(faults) > fault_count:
        return None
    assert isinstance(score, int) and isinstance(reason, str)
    return RubricScore(n=n, name=expected, score=score, reason=reason.strip())


def _findings(
    value: object, claims: frozenset[str], faults: list[str], *, round: int, earlier: Sequence[ReportFinding]
) -> tuple[ReportFinding, ...]:
    if not isinstance(value, list):
        faults.append("findings is not a list; give [] for none")
        return ()
    held = {finding.id: finding for finding in earlier}
    continued: set[str] = set()
    fresh = 0
    read: list[ReportFinding] = []
    for index, finding in enumerate(value):
        where = f"findings[{index}]"
        if not isinstance(finding, Mapping):
            faults.append(f"{where} is not an object {{claim, severity, finding}}")
            continue
        claim, severity, said = finding.get("claim"), finding.get("severity"), finding.get("finding")
        fault_count = len(faults)
        if not isinstance(claim, str) or (claim != _REPORT and claim not in claims):
            faults.append(
                f"{where}.claim is {claim!r}: name a claim of the report by its id, or {_REPORT!r} for the page as a "
                "whole"
            )
        if severity not in ("must_fix", "should_fix"):
            faults.append(f"{where}.severity is {severity!r}, not must_fix or should_fix")
        if not isinstance(said, str) or not said.strip():
            faults.append(f"{where}.finding is empty; say what to change, where, and what would fix it")
        mark = _continues(finding.get("continues", _NEW if not held else None), where, held, continued, faults)
        reverses = finding.get("reverses")
        if reverses is not None and (not isinstance(reverses, str) or not reverses):
            faults.append(
                f"{where}.reverses is {reverses!r}: name the earlier finding it reverses by its id, or leave it out"
            )
        if len(faults) > fault_count:
            continue
        assert isinstance(claim, str) and isinstance(said, str)
        raised_as: str | None = None
        if mark is None:
            fresh += 1
            identity, since = f"f{round}.{fresh}", round
        else:
            identity, since = mark, held[mark].since
            first = held[mark].raised_as or held[mark].severity
            raised_as = first if first != severity else None
            # A continued finding is the one it continues, so it reverses what that one did, whatever the answer
            # leaves out or writes null for. Only a new finding may say it reverses one: said on a finding already
            # open, it would stop a must_fix blocking with nothing on the page changed. The finding is still read,
            # so the fault below is the only one this answer is told of.
            if reverses is not None and reverses != held[mark].reverses:
                faults.append(
                    f"{where}.reverses is {reverses!r} on a finding that continues {mark}: a finding says what it "
                    "reverses only in the review that first raises it; leave reverses out"
                )
            reverses = held[mark].reverses
        read.append(
            ReportFinding.model_validate(
                {
                    "claim": "" if claim == _REPORT else claim,
                    "severity": severity,
                    "finding": said.strip(),
                    "id": identity,
                    "since": since,
                    "raised_as": raised_as,
                    "reverses": reverses,
                }
            )
        )
    return tuple(read)


def _continues(
    mark: object, where: str, held: Mapping[str, ReportFinding], continued: set[str], faults: list[str]
) -> str | None:
    """The earlier finding's id a finding continues, or ``None`` for a new one; a fault for a mark that is neither."""
    if mark == _NEW:
        return None
    if not held:
        faults.append(f"{where}.continues is {mark!r}: there are no earlier findings, so every finding is {_NEW!r}")
        return None
    if not isinstance(mark, str) or mark not in held:
        faults.append(
            f"{where}.continues is {mark!r}: name the earlier finding it continues by its id "
            f"({', '.join(held)}), or {_NEW!r} for one first raised in this review"
        )
        return None
    if mark in continued:
        faults.append(f"{where}.continues {mark!r}, which another finding already continues: merge the two")
        return None
    continued.add(mark)
    return mark


def _resolved(
    value: Mapping[str, object],
    findings: Sequence[ReportFinding],
    earlier: Sequence[ReportFinding],
    faults: list[str],
) -> tuple[str, ...]:
    """The earlier findings' ids the review finds resolved, every earlier finding accounted for exactly once."""
    given = value.get("resolved", [])
    held = [finding.id for finding in earlier]
    if not isinstance(given, list) or not all(isinstance(each, str) for each in given):
        faults.append("resolved is not a list of earlier finding ids; give [] for none")
        return ()
    if not held:
        if given:
            faults.append(f"resolved is {given!r}: there are no earlier findings to resolve; give []")
        return ()
    unknown = [each for each in given if each not in held]
    if unknown:
        faults.append(f"resolved names {unknown}, which are not earlier findings ({', '.join(held)})")
    if len(set(given)) < len(given):
        faults.append("resolved names an earlier finding twice")
    carried = {finding.id for finding in findings}
    both = [each for each in given if each in carried]
    if both:
        faults.append(f"resolved names {both}, which a finding of this review continues: it is one or the other")
    missing = [each for each in held if each not in carried and each not in given]
    if missing:
        faults.append(
            f"earlier findings {missing} are neither continued nor resolved: continue each still open, by its id, "
            "and list each now resolved under resolved"
        )
    return tuple(each for each in held if each in given)


def _reversals_hold(
    findings: Sequence[ReportFinding],
    earlier: Sequence[ReportFinding],
    answered: Sequence[ReportFinding],
    resolved: Sequence[str],
    faults: list[str],
) -> None:
    """Fault each finding whose ``reverses`` names no finding it could reverse: one of the editor's own, resolved by
    this review or one before it. Only a new finding states one (:func:`_findings`), and every resolved finding was
    raised in a round before this, so what a finding reverses is always older than it."""
    known = [finding.id for finding in answered] + [finding.id for finding in earlier if finding.id in resolved]
    for finding in findings:
        if finding.reverses is not None and finding.reverses not in known:
            faults.append(
                f"finding {finding.id} reverses {finding.reverses!r}, which is not a resolved earlier finding "
                f"({', '.join(known) or 'none'}): a finding still open is continued, not reversed; name a resolved "
                "one or leave reverses out"
            )
