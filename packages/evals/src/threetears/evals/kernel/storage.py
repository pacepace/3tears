"""Storage layer for eval documents, over one document store.

Every eval document lives in a ``scope_id`` it names itself: definitions (``EvalTemplate`` /
``JudgeConfig`` / ``CatalogRubricDim``, campaigns, analyses, generation attempts, insights) and
runtime data (``EvalTestCase`` / ``EvalRun`` / ``EvalResult`` / ``EvalTrace`` / ``EvalCassette``)
alike. A write takes the scope from the document; every read and delete takes it as an argument.
The engine never stamps, defaults or interprets a scope — see
:mod:`threetears.evals.schema.store_port`.

A host may keep documents of its own in the same store. This module does not read or write them
and does not know their ``doc_type`` values: the host declares them when it builds
:class:`EvalStorage` (``host_doc_types``), and the operator wipe sweeps them beside the engine's own
(:data:`EVAL_DOC_TYPES`).

**This module names no backend.** Every read and write goes through the one
:class:`~threetears.evals.schema.store_port.DocumentStore` handed in at construction, so nothing here
knows which database, table or isolation mechanism sits behind it. Splitting a high-volume kind of
document into its own table, or partitioning by scope, is the adapter's routing by ``doc_type``
and ``scope_id`` — what the core keeps is the document model: which ``doc_type`` a model is, and
which scope a read is asking about.

Strict reads: every load path goes through the model's own ``from_dict(...)`` (:meth:`_hydrate`),
which validates exactly as construction does. A stored document with a field the model does not
declare, or without one it requires, is refused, and nothing is filtered on the way in. A core
document at an older core major is upgraded by that read before it is validated; one from a
newer major or from before the first release, or a regenerable document at another version, is
refused (:mod:`~threetears.evals.schema.versioning`). The one exception is a core document of this
build's major at a newer minor: it is read, the fields this build does not declare are kept on the
model, and every write here — each one a model's ``to_dict`` — puts them back, so a document a newer
build wrote survives this build's rewrite of it whole. Rows
arrive with the storage stamp already removed (the port's contract), so nothing but the model's
own fields reaches validation. A read can therefore raise, which is why the one read on the boot
path (:meth:`EvalStorage.query_non_terminal_eval_runs`) isolates a refused row rather than
failing the list, as does the operator's scan that names such rows (:meth:`EvalStorage.scan_eval_runs`).
"""

from __future__ import annotations

import inspect
from contextlib import contextmanager
from dataclasses import dataclass
from collections.abc import Iterable, Iterator, Mapping, Sequence
from itertools import islice
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, Protocol, cast

from pydantic import ValidationError

from threetears.evals.kernel.campaign import (
    EvalAnalysis,
    EvalAnalysisAttempt,
    EvalCampaign,
    EvalGenerationSlot,
    EvalInsight,
    EvalSweep,
    generation_slot_id,
)
from threetears.evals.kernel.analyst_gap import EvalAnalystGap
from threetears.evals.kernel.report_doc import EvalReportDoc, EvalReportSession, report_session_id
from threetears.evals.kernel.report_snapshot import EvalReportSnapshot
from threetears.evals.kernel.stored_parts import (
    ANALYSIS_HEAD_FIELDS,
    LISTED_FIELD,
    MANIFEST_FIELD,
    SNAPSHOT_HEAD_FIELDS,
    EvalAnalysisPart,
    EvalReportSnapshotPart,
    PartsUnjoined,
    join_document,
    manifest_part_ids,
    split_document,
)
from threetears.evals.schema.base import EvalBaseModel, EvalDocumentModel
from threetears.evals.kernel.errors import (
    ConflictError,
    EvalServiceError,
    JobFenced,
    StorageError,
    ValidationFailedError,
)
from threetears.evals.kernel.remedies import (
    FIND_UNREADABLE_RUNS,
    REREAD_AND_RETRY,
    SCHEMA_REMEDY,
    UNREADABLE_JOB_RECORD,
)
from threetears.evals.kernel.judge_profiles import EvalJudgeProfile, JudgeProfileStore
from threetears.evals.schema.versioning import CORE_RESET_DOC_TYPES, DURABLE_DOC_TYPES, REGENERABLE_SCHEMA_VERSION
from threetears.evals.schema.doc_types import DOC_TYPE_FACTS
from threetears.evals.schema.stamps import Clock, system_clock
from threetears.evals.schema.blind_read import BlindRead
from threetears.evals.schema.claim_read import ClaimRead
from threetears.evals.schema.schedule import EvalSchedule, EvalScheduleFire
from threetears.evals.schema.regrade_guard import EvalRegradeGuard, regrade_guard_doc_id
from threetears.evals.schema.models import (
    EVAL_DOC_TYPES,
    NON_TERMINAL_RUN_STATUSES,
    CalibrationRating,
    ClaimEvidence,
    UnitRating,
    CassetteKey,
    CaseSet,
    CatalogRubricDim,
    EvalCassette,
    EvalResult,
    EvalRun,
    EvalCaseStratum,
    EvalRunStamp,
    EvalRunStatus,
    EvalTemplate,
    EvalTestCase,
    EvalTrace,
    JudgeConfig,
    JudgeEvidence,
    LabelKey,
    RubricDimTombstone,
    JudgeConfigTombstone,
    case_set_doc_id,
    eval_trace_doc_id,
    current_revision,
)
from threetears.evals.schema.out_of_run_spend import KnownOutOfRunPurpose, OutOfRunSpend, OutOfRunSpendStore
from threetears.evals.schema.store_port import (
    DocumentStore,
    GroupMeasure,
    ResultReadings,
    StoreClock,
    StoreConflict,
    check_grouping,
    fold_groups,
    grouped_narrowed,
    narrow_items,
    page_by_doc_type,
    refuse_on_event_loop,
)
from threetears.evals.schema.logs import get_logger
from threetears.evals.kernel.run_pages import (
    VERBATIM_RESULT_FIELDS,
    ResultKey,
    RunResultsStore,
    UnreadableResultKey,
)
from threetears.evals.kernel.phase_log import charged, served_by
from threetears.evals.kernel.result_reading import GroupsRead, ReadingsRead, ResultReading, SharedValues
from threetears.evals.kernel.job_leases import RUN_LOST_STATUS, lease_lapsed, leased_kind_of, settle_tolerantly

log = get_logger(__name__)

#: How many times a run cell's row write re-reads and decides again after another writer reached the row between its
#: read and its write (:meth:`EvalStorage.save_eval_result`). A cell has at most two writers — a holding of the run and
#: the later one that took it up — so a third lost race is a store fault, not contention.
CELL_WRITE_ATTEMPTS: Final[int] = 3

#: The fields a batch read of judge evidence keeps of each trace (:meth:`EvalStorage.load_judge_evidence`): those that
#: locate and version an :class:`EvalTrace`, and the judge evidence with the declaration it is stored beside, so the
#: reduced trace still reads as one. Never the turns, the spans, the call ledger or the end state, which are most of
#: what a trace weighs.
_JUDGE_EVIDENCE_FIELDS: Final = (
    "id",
    "doc_type",
    "schema_version",
    "schema_minor",
    "scope_id",
    "result_id",
    "eval_run_id",
    "judge_evidence",
    "judged_artifact",
)

#: What a batch read of what unit dimensions' judges were handed leaves out of each trace
#: (:meth:`EvalStorage.load_unit_evidence`): every field a judge evidence read leaves out but the claim evidence, which
#: holds the units, and of that its documents and session, which no unit's judge is shown and which are most of its
#: weight. Named as what is dropped, since a store keeps top-level fields alone and drops any dotted path.
_UNIT_EVIDENCE_EXCLUDED: Final = (
    *sorted(set(EvalTrace.model_fields) - {*_JUDGE_EVIDENCE_FIELDS, "claim_evidence"}),
    "claim_evidence.documents",
    "claim_evidence.session",
)


#: The fields of a result a read of its run's keys leaves out (:meth:`EvalStorage.query_eval_result_keys_by_run`):
#: those that grow with what a cell did, heaviest first, so a store that drops them one at a time rebuilds a smaller
#: document each time. ``world_events`` (a world's whole event log), ``kind_payload`` (a kind's verbatim payload) and
#: ``judge_reasoning`` (the judge's prose) are unbounded; the judge's rescores, repeats and second judgings each carry
#: scores and reasoning again; ``async_deliveries`` grows with the background work watched; and on the fixtures' stored
#: results (2.2 KB each on the toy host's corpus) ``usage`` (330 B) and ``rubric_scores`` (250 B) are the largest
#: fields, then the outcome lists and the judge's "cannot tell" prose. Every other field is a scalar or a short
#: mapping, a few hundred bytes together, and ships: the key reader reads the key's five fields and nothing else.
_RESULT_KEY_EXCLUDED: Final = (
    "world_events",
    "kind_payload",
    "judge_reasoning",
    "judge_rescores",
    "judge_repeats",
    "judge_seconds",
    "async_deliveries",
    "usage",
    "rubric_scores",
    "goal_state_outcomes",
    "precondition_outcomes",
    "judge_cannot_tell",
    "judge_cut_short",
)


#: The most results one read by id asks the store for on the readings path (:meth:`EvalStorage.iter_result_readings`).
#: A page's results are hydrated together and dropped once their readings are built, so a page is what a walk holds
#: whole at once.
READINGS_PAGE: Final[int] = 1000

#: The judge's prose a result carries outside any list, which no reading carries
#: (:class:`~threetears.evals.kernel.result_reading.ResultReading`): its narration and the reserved axes' reasoning.
_READING_PROSE: Final = ("judge_reasoning", "transcript_score.reasoning", "outcome_score.reasoning")

#: The fields a read of readings leaves out of every stored result it asks for (``exclude``), on either path: the
#: verbatim fields (:data:`~threetears.evals.kernel.run_pages.VERBATIM_RESULT_FIELDS`), which hold most of a result's
#: bytes, and the judge's prose outside any list. Each hydrates as none or empty, and no reading carries any of them,
#: so the readings are those of the whole result.
_READING_EXCLUDED: Final = (*VERBATIM_RESULT_FIELDS, *_READING_PROSE)

#: The judge's prose inside list items, which no reading carries, left out of each item on the store's path
#: (``exclude_in_items``): each rubric score's reasoning, and a re-judge's "cannot tell" notes (a re-judge is read for
#: its spend alone). The prose a list deeper (a repeat's or a second judging's scores) ships: no narrowing reaches it.
_READING_PROSE_IN_ITEMS: Final[Mapping[str, Sequence[str]]] = {
    "rubric_scores": ("reasoning",),
    "judge_rescores": ("cannot_tell",),
}


def _claims_held_back(result: EvalResult, state: Literal["trace_lost", "trace_pending"]) -> EvalResult:
    """``result`` with each claim criterion it tallied recorded as ``state`` instead of its tally, since every claim
    reading rests on the grade its trace holds: ``trace_lost`` once the trace is known not to have been written,
    ``trace_pending`` while it is not yet known to have been.

    :param result: The result.
    :param state: What its tallied criteria read.
    :return: A copy; ``result`` itself when it tallied none.
    """
    if not result.claim_tallies:
        return result
    return result.model_copy(
        update={
            "claim_tallies": {},
            "claim_failures": {**result.claim_failures, **dict.fromkeys(result.claim_tallies, state)},
        }
    )


@contextmanager
def _read_outage(what: str, *, refusals: tuple[type[Exception], ...] = ()) -> Iterator[None]:
    """A backend failure inside the block, raised as the :class:`StorageError` (503) every path of a reading seam
    raises for an outage, on the store's path as on the engine's; a :class:`StorageError` already raised, and the
    ``refusals`` the read documents as its own answer (``grouped``'s refusal of a grouping), pass through as they are.

    :param what: What was being read, for the message.
    :param refusals: The exception types the read raises as a refusal, never as an outage.
    :raises StorageError: The block raised anything else.
    """
    passed: tuple[type[Exception], ...] = (StorageError, *refusals)
    try:
        yield
    # prawduct:ok-broad-except — DB read boundary; re-raised as itself or as a typed eval error
    except Exception as e:
        if isinstance(e, passed):
            raise
        raise StorageError(f"failed to read {what}: {e}") from e


def _runs_in(runs: list[str] | None) -> dict[str, Sequence[Any]] | None:
    """The ``field_in`` predicate a read of the runs' results makes: none for the whole scope."""
    return None if runs is None else {"eval_run_id": runs}


def _projected(row: Mapping[str, Any], paths: Sequence[str], scope_id: str) -> dict[str, Any]:
    """A stored row kept only as its id, its scope and type, and the values at ``paths`` (dotted through objects), each
    where it was: a path that is absent, or runs through something that is not an object, is left out, which a grouped
    read reads as null, as it reads the whole row.

    :param row: The stored row.
    :param paths: The dotted paths to keep.
    :param scope_id: The scope it was read in.
    :return: The kept row.
    """
    kept: dict[str, Any] = {"id": row.get("id"), "scope_id": scope_id, "doc_type": "eval_result"}
    for path in paths:
        source: Any = row
        *owners, leaf = path.split(".")
        target = kept
        for owner in owners:
            source = source.get(owner) if isinstance(source, Mapping) else None
            if not isinstance(source, Mapping):
                break
            target = target.setdefault(owner, {})
        else:
            if isinstance(source, Mapping) and leaf in source:
                target[leaf] = source[leaf]
    return kept


def _result_key(item: Mapping[str, Any], run_id: object) -> ResultKey:
    """One stored result row's key (:class:`~threetears.evals.kernel.run_pages.ResultKey`), read off the row without
    reconstructing it: every field it names is one a result carries at every schema version.

    :param item: The stored row, as a key read ships it.
    :param run_id: The run it was read for, which a refusal names.
    :return: Its key.
    :raises UnreadableResultKey: The row carries no readable id, case, ``k``, model or stored time.
    """
    result_id, case_id, k, model = (item.get(name) for name in ("id", "test_case_id", "k_iteration", "model"))
    scored_at = item.get("scored_at", "")
    if not (
        isinstance(result_id, str)
        and isinstance(case_id, str)
        and isinstance(k, int)
        and not isinstance(k, bool)
        and isinstance(model, str)
        and isinstance(scored_at, str)
    ):
        raise UnreadableResultKey(
            f"a stored result of eval run {run_id!r} ({result_id!r}) carries no readable id, case, k, model "
            "or stored time, so the run cannot be read a page at a time"
        )
    return ResultKey(result_id, case_id, k, model, scored_at)


def _payload_exclusions(elide_payload: frozenset[str]) -> list[str]:
    """The store ``exclude`` paths for payload paths a run read leaves out, in a stable order."""
    return sorted(f"host_payload.{path}" for path in elide_payload)


def _archived_predicate(archived: bool | None) -> dict[str, list[Any]] | None:
    """The ``field_in`` a listing's archive filter reads by: active is ``false``, absent or null, as a model reads a
    document without the field; archived is ``true``; ``None`` reads both."""
    if archived is None:
        return None
    return {"archived": [True]} if archived else {"archived": [False, None]}


def _cut_page(
    rows: list[dict[str, Any]], limit: int, *, order_by: str = "created_at"
) -> tuple[list[dict[str, Any]], tuple[Any, str] | None]:
    """A page of ``limit`` rows cut from a read of ``limit + 1``, and the next page's ``after``: the page's last row's
    ``(order_by, id)`` when the read found a row past it, else ``None``."""
    if len(rows) <= limit:
        return rows, None
    page = rows[:limit]
    return page, (page[-1].get(order_by), str(page[-1].get("id")))


class CaseRecordings(NamedTuple):
    """One case's recordings in one corpus, read whole before a replay cell starts: each row, by id, read or refused.

    A row that does not load is kept as why, not dropped: the cell raises it the moment its call asks for that
    recording, exactly as a read of that one row would, and a row the cell never asks for costs it nothing.
    """

    #: Each row that loads as this build's :class:`EvalCassette`, by its id.
    readable: dict[str, EvalCassette]
    #: Each row that does not, by its id: why.
    unreadable: dict[str, str]


def _refusal_reasons(refused: ValidationError) -> list[str]:
    """Each distinct thing a model refused in a row, as ``field: what it said``, sorted — never the value itself."""
    return sorted(
        {
            f"{'.'.join(str(part) for part in error['loc']) or '(the document)'}: {error['msg']}"
            for error in refused.errors(include_url=False)
        }
    ) or [str(refused)]


class RefusedRow(NamedTuple):
    """One stored row the current model refused to reconstruct: what the row itself says it is, and why.

    The id and status are read off the raw row, since the model never accepted it: either may be absent, or not
    text, on a row broken badly enough, and is then ``None`` rather than a guess.
    """

    row_id: str | None
    """The ``id`` the row states, or ``None`` when it states none as text."""

    status: str | None
    """The ``status`` the row was stored with, or ``None`` when it states none as text."""

    refused: ValidationError
    """What the model said of it."""

    lease_expires_at: str | None = None
    """The ``lease.expires_at`` the row states, as stored, or ``None`` when it states none as text: for a caller that
    must tell whether some process may still hold the row (a delete of a run this build cannot read)."""

    lease_stated: bool = False
    """Whether the row states a lease at all (a ``lease`` that is not null), whether or not its expiry reads: a row
    with a lease this build cannot read is not a row with none."""

    @property
    def reasons(self) -> list[str]:
        """Each distinct refusal, as ``field: what the model said``, sorted; the refused value is never repeated."""
        return _refusal_reasons(self.refused)


class UnreadableRecordError(EvalServiceError):
    """A stored record this build's model refuses, met by a read that cannot answer without it (status 500).

    Raised in place of the model's ``ValidationError`` wherever a surface reads a record it cannot leave out, so the
    caller is refused as by any engine refusal, naming the record and why, rather than failing with the model's own
    error. The stored row is what is wrong, not the call: retrying it answers the same. A run's refusal is
    :class:`UnreadableRunError`, whose remedy names the listing and the delete for runs.
    """

    def __init__(self, message: str, *, remedy: str, details: dict[str, Any] | None = None):
        """Build a 500.

        :param message: Which record, in which scope, and why.
        :param remedy: What the caller does about it.
        :param details: Structured facts about the record, for a host's code.
        """
        super().__init__(message=message, status_code=500, details=details or {}, remedy=remedy)

    @classmethod
    def of_job_record(cls, kind: str, record_id: str, scope_id: str, refused: ValidationError) -> UnreadableRecordError:
        """The refusal of a job record's read, where the record or a run it names and settles with it did not read.

        For the lease machinery's reads, which keep raising ``ValidationError`` because the boot reclaim and the job
        loops tell a refused row from a lost race by it: a surface that reads a job record through one of them
        translates it here.

        :param kind: The job kind's name (``sweep``, ``launch``, ...).
        :param record_id: The record asked for.
        :param scope_id: The scope read.
        :param refused: What the model said.
        :return: The error, its remedy :data:`~threetears.evals.kernel.remedies.UNREADABLE_JOB_RECORD`.
        """
        return cls(
            f"the {kind} job record {record_id!r} in scope {scope_id!r}, or a run it names, does not validate under "
            f"this build's model, as read or as written lost — {', '.join(_refusal_reasons(refused))}",
            remedy=UNREADABLE_JOB_RECORD,
            details={"kind": kind, "record_id": record_id},
        )


class UnreadableRunError(UnreadableRecordError):
    """A read that cannot leave a run out met one this build's model refuses (status 500).

    A run's own read, or a listing whose answer would be wrong without every run it matched — a comparison, a
    campaign's members, a cost — refuses rather than answer over the rows it could read. Raised by
    :class:`EvalStorage`'s run reads in place of the model's ``ValidationError``, so every surface refuses it as an
    engine refusal rather than failing with the model's own error. Its remedy is the class's own
    (:data:`~threetears.evals.kernel.remedies.FIND_UNREADABLE_RUNS`): the stored rows are what is wrong, not the
    call, so the caller's next step is to see which and why.

    :ivar run_ids: The ids the refused rows state, as read off the rows; empty when none stated one.
    """

    def __init__(self, message: str, *, run_ids: Sequence[str]):
        """Build a 500 naming the rows.

        :param message: Which rows, in which scope, and why.
        :param run_ids: The ids the refused rows state.
        """
        self.run_ids = list(run_ids)
        super().__init__(message, remedy=FIND_UNREADABLE_RUNS, details={"run_ids": self.run_ids})

    @classmethod
    def of_rows(cls, scope_id: str, rows: Sequence[RefusedRow]) -> UnreadableRunError:
        """The refusal of a read that met ``rows``, each named with its reasons.

        :param scope_id: The scope read.
        :param rows: The rows the model refused, at least one.
        :return: The error.
        """
        named = "; ".join(f"{row.row_id or '(no id on the row)'}: {', '.join(row.reasons)}" for row in rows)
        return cls(
            f"{len(rows)} stored eval run(s) in scope {scope_id!r} cannot be read under this build's model, so this "
            f"read cannot answer without them — {named}",
            run_ids=[row.row_id for row in rows if row.row_id is not None],
        )

    @classmethod
    def of_run(cls, scope_id: str, run_id: str, refused: ValidationError) -> UnreadableRunError:
        """The refusal of a read of one named run, through a read that raises the model's own error for it.

        For the lease machinery's reads (:meth:`EvalStorage.load_job_record`,
        :meth:`EvalStorage.load_eval_run_with_etag`), which keep raising ``ValidationError`` because the boot reclaim
        and the job loops tell a refused row from a lost race by it: a surface that reads a run through one of them
        translates it here, so its caller is refused as by every other run read.

        :param scope_id: The scope read.
        :param run_id: The run asked for.
        :param refused: What the model said, of the stored run or of writing it lost.
        :return: The error.
        """
        return cls(
            f"stored eval run {run_id!r} in scope {scope_id!r} does not validate under this build's model, as read "
            f"or as written lost — {', '.join(_refusal_reasons(refused))}",
            run_ids=[run_id],
        )

    @classmethod
    def of_settling(cls, scope_id: str, refused: ValidationError) -> UnreadableRunError:
        """The refusal of a read whose runs read, but one of which a model refused while it was written lost.

        :param scope_id: The scope read.
        :param refused: What the model said.
        :return: The error.
        """
        return cls(
            f"a stored eval run in scope {scope_id!r} read, but writing it lost was refused by this build's model, "
            f"so it cannot be read as every process reads it — {', '.join(_refusal_reasons(refused))}",
            run_ids=[],
        )


class RunsRead(NamedTuple):
    """A run listing that leaves out what it cannot read, and says so (:meth:`EvalStorage.query_eval_runs_isolating`)."""

    runs: list[EvalRun]
    """The matched runs that read, each settled as every read settles it."""

    unreadable: list[RefusedRow]
    """The matched rows the model refused, each with why, in the store's order."""


class RunsPage(NamedTuple):
    """One page of a run listing (:meth:`EvalStorage.query_eval_runs_page`): what read, what did not, and where the
    next page starts."""

    runs: list[EvalRun]
    """The page's runs that read, settled, whose settled status is the one asked for, newest first."""

    unreadable: list[RefusedRow]
    """The page's rows the model refused whose stored status is the one asked for, each with why, newest first."""

    rows: int
    """The rows the store returned for the page, before the model read them and the settled status narrowed them: a
    page whose ``runs`` and ``unreadable`` together are fewer was narrowed after the read, not short of rows."""

    after: tuple[Any, str] | None
    """The last row's ``(created_at, id)``, the next page's ``after``; ``None`` when no row remains past this page."""


class CampaignsPage(NamedTuple):
    """One page of a campaign listing (:meth:`EvalStorage.list_campaigns_page`), and where the next page starts."""

    campaigns: list[EvalCampaign]
    """The page's campaigns, newest first."""

    after: tuple[Any, str] | None
    """The last campaign's ``(created_at, id)``, the next page's ``after``; ``None`` when none remains past it."""


class EvalRunScan(NamedTuple):
    """What a scan of every run in one scope found (:meth:`EvalStorage.scan_eval_runs`): how many read, which did not."""

    readable: int
    """Rows the current model reconstructed."""

    unreadable: list[RefusedRow]
    """Rows it refused, each with why, in the store's order."""


class NonTerminalRunScan(NamedTuple):
    """What one scope's scan for non-terminal runs found.

    Two facts, because a scan that could not read part of what it matched is
    not the same as one that found less. ``unreadable`` is a **count**, not a
    list of ids, and the split is deliberate: the ids are logged at ERROR as
    each row fails, where identity belongs, while the count is what a caller
    can put in an arithmetic that has to add up. A row that cannot be
    reconstructed cannot be trusted to report its own id either, so making the
    list the authority would tie the tally to the least reliable field on the
    least reliable row.
    """

    runs: list[EvalRun]
    """Runs the scan matched AND could reconstruct."""

    unreadable: int
    """Rows the scan matched but could not reconstruct under today's model.

    Never silently zero-by-omission: these rows stay inside the caller's
    ``scanned`` arithmetic, because a run nothing can read is precisely the one
    an operator most needs counted.
    """


def _save_document(
    repo: DocumentStore, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False
) -> None:
    """Upsert ``document`` through ``repo``, raising on any failure.

    The one write path for eval documents over a :class:`~threetears.evals.schema.store_port.DocumentStore`,
    shared by :class:`EvalStorage` and by any host store that keeps its own documents in the same
    store, so a failed write means the same thing whichever of them made it.

    There is no success flag to ignore: a write either lands or raises. A lost
    ``if_match`` race is a :class:`ConflictError`, because its remedy is the
    caller's — re-read the winner's document and re-apply — and every other failure
    is a :class:`StorageError`. A write that reported failure as ``False`` let a
    caller that never looked at the value report a success that did not happen.

    :param repo: The store to write through.
    :param document: The document, carrying its ``id`` and ``doc_type``.
    :param if_match: The etag the stored document must still have, for a conditional write.
    :param create_only: Write only if nothing is stored under the document's scope and id.
    :raises ConflictError: ``if_match`` was given and the stored document has moved on, or ``create_only`` was
        set and a document is stored there.
    :raises StorageError: Any other backend failure.
    """
    try:
        if create_only:
            repo.upsert(document, if_match=if_match, create_only=True)
        else:
            # Only a create names the precondition, so a write that needs none asks of the store exactly
            # what it always did.
            repo.upsert(document, if_match=if_match)
    except StoreConflict as e:
        raise ConflictError(
            f"{document.get('doc_type')} '{document.get('id')}' changed since it was read", remedy=REREAD_AND_RETRY
        ) from e
    # prawduct:ok-broad-except — DB write boundary; re-raised as a typed eval error
    except Exception as e:
        log.error(
            "Failed to upsert eval document: id=%s doc_type=%s — %s",
            document.get("id"),
            document.get("doc_type"),
            e,
        )
        raise StorageError(f"failed to write {document.get('doc_type')} '{document.get('id')}': {e}") from e


# --- the run side's named ports ---------------------------------------------------------------------
#
# Each is one area of :class:`EvalStorage`, stated as a protocol so a consumer names the area it
# reads rather than the whole store: a function typed ``DefinitionStore`` cannot reach a run. The
# engine satisfies every one with :class:`EvalStorage` over the one :class:`DocumentStore` an app
# implements; the methods carry EvalStorage's own semantics, documented there. A consumer whose reads
# are a small set across areas keeps a protocol of its own beside it (the analysis lenses, the
# judge's inputs, curation), on the same terms.


class JobStore(Protocol):
    """The run document's read-modify-write and its clock: what the job manager persists a run's status through.

    The smallest run-side port, and a part of :class:`RunStore`. See
    :func:`threetears.evals.run.run_document.update_eval_run` for the retry it supports, which is
    stated over these two methods so a test double drives the same policy production does.

    Positional parameters here and on every port below are positional-only, so an implementation
    is free to name them after whatever it partitions by; the engine passes them positionally.
    """

    def load_eval_run_with_etag(self, run_id: str, scope_id: str, /) -> tuple[EvalRun | None, str | None]:
        """See :meth:`EvalStorage.load_eval_run_with_etag`."""
        ...

    def save_eval_run(self, run: EvalRun, /, *, if_match: str | None = None) -> None:
        """See :meth:`EvalStorage.save_eval_run`."""
        ...

    @property
    def clock(self) -> Clock:
        """See :attr:`EvalStorage.clock`: what a run's ending is stamped with."""
        ...


class JobRecordStore(Protocol):
    """A job record's read-modify-write: what a job's own guarded write of its record goes through.

    Generic over the record's model, because every job record — a run, a sweep, an analysis attempt — carries the
    same lease fields (:mod:`~threetears.evals.schema.job_lease`) and is written by its job the same way
    (:func:`~threetears.evals.kernel.job_leases.write_held_record`).
    """

    def load_job_record[R: EvalDocumentModel](
        self, model: type[R], record_id: str, scope_id: str, /
    ) -> tuple[R | None, str | None]:
        """See :meth:`EvalStorage.load_job_record`."""
        ...

    def save_job_record(self, document: dict[str, Any], /, *, if_match: str | None, create_only: bool = False) -> None:
        """See :meth:`EvalStorage.save_job_record`."""
        ...


class LeaseClock(Protocol):
    """The time job leases are stamped and compared in — one store-wide clock, so it names no scope."""

    def store_time(self) -> datetime:
        """See :meth:`EvalStorage.store_time`."""
        ...


class LeaseStore(JobRecordStore, LeaseClock, RunResultsStore, Protocol):
    """A job record's read-modify-write, a cancel asked of it, and the store's time: what job leases are kept through.

    Every job record is renewed, cancelled and written lost the same way (:mod:`threetears.evals.kernel.job_leases`).
    A run's results are here too, read a page at a time (:class:`~threetears.evals.kernel.run_pages.RunResultsStore`):
    a run written lost has its completeness reconstructed from them in the same write.
    """

    def merge_job_record_fields(self, record_id: str, scope_id: str, fields: dict[str, Any], /) -> bool:
        """See :meth:`EvalStorage.merge_job_record_fields`."""
        ...


class RunStore(JobStore, Protocol):
    """The eval runs of a scope: their documents, listings, stamps, archive flag and boot scan."""

    def load_eval_run(self, run_id: str, scope_id: str, /) -> EvalRun | None:
        """See :meth:`EvalStorage.load_eval_run`."""
        ...

    def query_eval_runs(
        self,
        scope_id: str,
        status: EvalRunStatus | None = None,
        *,
        elide_payload: frozenset[str] = frozenset(),
    ) -> list[EvalRun]:
        """See :meth:`EvalStorage.query_eval_runs`."""
        ...

    def load_eval_runs(
        self,
        run_ids: Sequence[str],
        scope_id: str,
        /,
        *,
        elide_payload: frozenset[str] = frozenset(),
    ) -> list[EvalRun]:
        """See :meth:`EvalStorage.load_eval_runs`."""
        ...

    def load_eval_run_stamps(self, run_ids: Sequence[str], scope_id: str, /) -> list[EvalRunStamp]:
        """See :meth:`EvalStorage.load_eval_run_stamps`."""
        ...

    def set_eval_run_archived(self, run_id: str, scope_id: str, /, *, archived: bool) -> bool:
        """See :meth:`EvalStorage.set_eval_run_archived`."""
        ...

    def clear_eval_run_results_priced(self, run_id: str, scope_id: str, /) -> bool:
        """See :meth:`EvalStorage.clear_eval_run_results_priced`."""
        ...

    def query_non_terminal_eval_runs(self, scope_id: str, /) -> NonTerminalRunScan:
        """See :meth:`EvalStorage.query_non_terminal_eval_runs`."""
        ...

    def delete_eval_run(self, run_id: str, scope_id: str, /) -> bool:
        """See :meth:`EvalStorage.delete_eval_run`."""
        ...


class ResultStore(Protocol):
    """The cells a run recorded: each :class:`EvalResult` and the :class:`EvalTrace` beside it."""

    def save_eval_result(self, result: EvalResult, trace: EvalTrace | None = None, /) -> None:
        """See :meth:`EvalStorage.save_eval_result`."""
        ...

    def load_eval_result(self, result_id: str, scope_id: str, /) -> EvalResult | None:
        """See :meth:`EvalStorage.load_eval_result`."""
        ...

    def load_eval_result_with_etag(self, result_id: str, scope_id: str, /) -> tuple[EvalResult | None, str | None]:
        """See :meth:`EvalStorage.load_eval_result_with_etag`."""
        ...

    def replace_eval_result(self, result: EvalResult, /, *, if_match: str | None) -> None:
        """See :meth:`EvalStorage.replace_eval_result`."""
        ...

    def load_eval_trace(self, result_id: str, scope_id: str, /) -> EvalTrace | None:
        """See :meth:`EvalStorage.load_eval_trace`."""
        ...

    def query_eval_results(
        self,
        scope_id: str,
        /,
        *,
        run_id: str | None = None,
        test_case_id: str | None = None,
        model: str | None = None,
        elide: Sequence[str] = (),
    ) -> list[EvalResult]:
        """See :meth:`EvalStorage.query_eval_results`."""
        ...

    def query_eval_results_by_run(
        self, run_id: str, scope_id: str, /, *, elide: Sequence[str] = ()
    ) -> list[EvalResult]:
        """See :meth:`EvalStorage.query_eval_results_by_run`."""
        ...

    def delete_eval_result(self, result_id: str, scope_id: str, /) -> bool:
        """See :meth:`EvalStorage.delete_eval_result`."""
        ...


class RunRecordStore(RunStore, ResultStore, Protocol):
    """A run together with its cells: for an operation that reads one and rewrites the other.

    Cancelling a run counts the cells it recorded before stamping it, and the boot-time sweep of
    abandoned runs cancels each one it finds, so both need the two areas at once.
    """


class DefinitionStore(Protocol):
    """What runs are launched FROM: templates, their test cases, rubric dimensions and judge configs."""

    def save_template(self, template: EvalTemplate, /) -> None:
        """See :meth:`EvalStorage.save_template`."""
        ...

    def load_template(self, template_id: str, scope_id: str, /) -> EvalTemplate | None:
        """See :meth:`EvalStorage.load_template`."""
        ...

    def load_template_by_name(self, name: str, scope_id: str, /) -> EvalTemplate | None:
        """See :meth:`EvalStorage.load_template_by_name`."""
        ...

    def query_templates(
        self,
        scope_id: str,
        /,
        *,
        archived: bool | None = None,
        required_tool: str | None = None,
        universal: bool | None = None,
    ) -> list[EvalTemplate]:
        """See :meth:`EvalStorage.query_templates`."""
        ...

    def delete_template(self, template_id: str, scope_id: str, /) -> bool:
        """See :meth:`EvalStorage.delete_template`."""
        ...

    def save_test_case(self, test_case: EvalTestCase, /, *, if_match: str | None = None) -> None:
        """See :meth:`EvalStorage.save_test_case`."""
        ...

    def load_test_case(self, test_case_id: str, scope_id: str, /) -> EvalTestCase | None:
        """See :meth:`EvalStorage.load_test_case`."""
        ...

    def load_test_case_with_etag(self, test_case_id: str, scope_id: str, /) -> tuple[EvalTestCase | None, str | None]:
        """See :meth:`EvalStorage.load_test_case_with_etag`."""
        ...

    def query_test_cases(self, scope_id: str, /, *, template_id: str | None = None) -> list[EvalTestCase]:
        """See :meth:`EvalStorage.query_test_cases`."""
        ...

    def load_test_cases_by_ids(self, test_case_ids: list[str], scope_id: str, /) -> list[EvalTestCase]:
        """See :meth:`EvalStorage.load_test_cases_by_ids`."""
        ...

    def load_case_strata(self, test_case_ids: Sequence[str], scope_id: str, /) -> list[EvalCaseStratum]:
        """See :meth:`EvalStorage.load_case_strata`."""
        ...

    def delete_test_case(self, test_case_id: str, scope_id: str, /) -> bool:
        """See :meth:`EvalStorage.delete_test_case`."""
        ...

    def save_rubric_dim(self, dim: CatalogRubricDim, /) -> None:
        """See :meth:`EvalStorage.save_rubric_dim`."""
        ...

    def load_rubric_dim(self, dim_id: str, scope_id: str, /) -> CatalogRubricDim | None:
        """See :meth:`EvalStorage.load_rubric_dim`."""
        ...

    def load_active_rubric_dim(self, key: str, scope_id: str, /) -> CatalogRubricDim | None:
        """See :meth:`EvalStorage.load_active_rubric_dim`."""
        ...

    def query_rubric_dims(
        self,
        scope_id: str,
        /,
        *,
        axis: str | None = None,
        universal: bool | None = None,
        archived: bool | None = None,
    ) -> list[CatalogRubricDim]:
        """See :meth:`EvalStorage.query_rubric_dims`."""
        ...

    def delete_rubric_dim(self, dim_id: str, scope_id: str, /) -> bool:
        """See :meth:`EvalStorage.delete_rubric_dim`."""
        ...

    def save_rubric_dim_tombstone(self, tombstone: RubricDimTombstone, /) -> None:
        """See :meth:`EvalStorage.save_rubric_dim_tombstone`."""
        ...

    def query_rubric_dim_tombstones(self, scope_id: str, /) -> list[RubricDimTombstone]:
        """See :meth:`EvalStorage.query_rubric_dim_tombstones`."""
        ...

    def save_judge_config(self, config: JudgeConfig, /) -> None:
        """See :meth:`EvalStorage.save_judge_config`."""
        ...

    def load_judge_config(self, config_id: str, scope_id: str, /) -> JudgeConfig | None:
        """See :meth:`EvalStorage.load_judge_config`."""
        ...

    def load_active_judge_config(self, rubric_dim_id: str, scope_id: str, /) -> JudgeConfig | None:
        """See :meth:`EvalStorage.load_active_judge_config`."""
        ...

    def query_judge_configs(
        self,
        scope_id: str,
        /,
        *,
        rubric_dim_id: str | None = None,
        archived: bool | None = None,
    ) -> list[JudgeConfig]:
        """See :meth:`EvalStorage.query_judge_configs`."""
        ...

    def delete_judge_config(self, config_id: str, scope_id: str, /) -> bool:
        """See :meth:`EvalStorage.delete_judge_config`."""
        ...

    def save_judge_config_tombstone(self, tombstone: JudgeConfigTombstone, /) -> None:
        """See :meth:`EvalStorage.save_judge_config_tombstone`."""
        ...

    def query_judge_config_tombstones(self, scope_id: str, /) -> list[JudgeConfigTombstone]:
        """See :meth:`EvalStorage.query_judge_config_tombstones`."""
        ...


class CaseSetStore(Protocol):
    """Named, versioned case sets, and the test cases they name — what minting and resolving a set reads."""

    def save_case_set(self, case_set: CaseSet, /) -> None:
        """See :meth:`EvalStorage.save_case_set`."""
        ...

    def load_case_set(self, name: str, version: int, scope_id: str, /) -> CaseSet | None:
        """See :meth:`EvalStorage.load_case_set`."""
        ...

    def query_case_sets(self, scope_id: str, /, *, name: str | None = None) -> list[CaseSet]:
        """See :meth:`EvalStorage.query_case_sets`."""
        ...

    def load_test_cases_by_ids(self, test_case_ids: list[str], scope_id: str, /) -> list[EvalTestCase]:
        """See :meth:`EvalStorage.load_test_cases_by_ids`."""
        ...

    def load_template(self, template_id: str, scope_id: str, /) -> EvalTemplate | None:
        """See :meth:`EvalStorage.load_template`; read for the name a set's template and a new version's share."""
        ...


class CassetteStore(Protocol):
    """The recordings a capture run made and a replay run is served."""

    def save_cassette(self, cassette: EvalCassette, /) -> None:
        """See :meth:`EvalStorage.save_cassette`."""
        ...

    def get_cassette(self, key: CassetteKey, scope_id: str, /) -> EvalCassette | None:
        """See :meth:`EvalStorage.get_cassette`."""
        ...

    def list_cassettes_for_template(
        self, template_id: str, scope_id: str, /, *, limit: int | None = None
    ) -> list[EvalCassette]:
        """See :meth:`EvalStorage.list_cassettes_for_template`."""
        ...

    def list_case_cassettes(
        self, *, corpus_id: str, template_id: str, test_case_id: str, scope_id: str
    ) -> list[EvalCassette]:
        """See :meth:`EvalStorage.list_case_cassettes`."""
        ...

    def read_case_cassettes(
        self, *, corpus_id: str, template_id: str, test_case_id: str, scope_id: str
    ) -> CaseRecordings:
        """See :meth:`EvalStorage.read_case_cassettes`."""
        ...

    def delete_case_cassettes(self, *, corpus_id: str, template_id: str, test_case_id: str, scope_id: str) -> int:
        """See :meth:`EvalStorage.delete_case_cassettes`."""
        ...


def _require_field_in(store: DocumentStore) -> None:
    """Refuse a store whose ``by_doc_type`` does not declare the ``field_in`` parameter the port requires.

    A store written before ``field_in`` takes the call's ``field_in={...}`` into its ``**field_eq`` as an equality
    against a mapping, which matches no document: every membership read (a campaign's results by run, its ratings)
    would answer an empty list, as though the campaign had no evidence. Nothing in that answer says the store is the
    cause, so the engine asks once, when it is given the store, and refuses there. The test is the declared
    signature, not a probe call: a probe would reach the host's backend at construction, and a store that accepts
    ``field_in`` only as part of ``**kwargs`` cannot be told from one that swallows it, so a store (a wrapper
    among them) must name ``field_in`` and forward it.

    :param store: The store the host handed to :class:`EvalStorage`.
    :raises TypeError: ``by_doc_type`` has no parameter named ``field_in`` (``**kwargs`` does not count).
    """
    try:
        parameters = inspect.signature(store.by_doc_type).parameters
    except TypeError, ValueError:
        # NOSILENT: a callable with no introspectable signature (a builtin, a native extension) cannot be checked
        # here; the conformance cases (query.field_in_*) are what holds such a store to the port.
        return
    declared = parameters.get("field_in")
    if declared is None or declared.kind not in (
        inspect.Parameter.KEYWORD_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    ):
        raise TypeError(
            f"{type(store).__name__}.by_doc_type does not declare a `field_in` parameter, which DocumentStore."
            "by_doc_type requires: without it the engine's membership reads would match nothing. Add "
            "`field_in: Mapping[str, Sequence[Any]] | None = None` (keyword-only) and implement it, and check the "
            "store with the conformance cases (threetears.evals.testing.STORE_CONFORMANCE_CASES, query.field_in_*)"
        )


#: An analysis's fields that carry its bundles, its memo and what its readings resolved to: left out of a read that
#: only orders analyses, so choosing one never ships the rest. An analysis stored in parts holds none of them in its
#: head; one stored whole holds them all.
_ANALYSIS_HEAVY_FIELDS: tuple[str, ...] = ("aspects", "campaign_bundle", "document", "resolutions", "design_snapshot")

#: How many times a document stored whole is read to be split before one written again each time is left as it is.
_SPLIT_ATTEMPTS: Final = 3

#: Each type a document too large for one row is stored in parts of (``kernel/stored_parts.py``): its part model and
#: the fields its head keeps.
_STORED_IN_PARTS: Final[Mapping[str, tuple[type[EvalAnalysisPart | EvalReportSnapshotPart], frozenset[str]]]] = (
    MappingProxyType(
        {
            "eval_analysis": (EvalAnalysisPart, ANALYSIS_HEAD_FIELDS),
            "eval_report_snapshot": (EvalReportSnapshotPart, SNAPSHOT_HEAD_FIELDS),
        }
    )
)

#: The most parts one read by id asks the store for when it joins a document stored in parts: at most this many rows
#: of ``STORED_PART_BYTES`` each arrive in one answer.
_PARTS_PAGE: Final[int] = 16

#: What a caller does about a stored document whose parts do not join.
_UNJOINED_REMEDY: Final = (
    "make the document again: generate the analysis again, or freeze the snapshot again (report_snapshot_freeze, which "
    "writes a fresh one in place of one that does not read); or delete it (analysis_delete), or clear the scope's "
    "derived documents with EvalStorage.drop_derived"
)


def _part_type(doc_type: str) -> str:
    """The ``doc_type`` of the parts a document of ``doc_type`` is stored in."""
    return str(_STORED_IN_PARTS[doc_type][0].model_fields["doc_type"].default)


def _analysis_order(document: dict[str, Any]) -> tuple[str, str]:
    """A stored document's place among its kind's, greatest newest: its ``created_at``, then its id."""
    return str(document.get("created_at") or ""), str(document.get("id") or "")


def _in_utc(now: datetime, whose: str) -> datetime:
    """One reading of a clock, refused when it names no zone and converted to UTC when it does.

    :param now: What the clock answered.
    :param whose: The clock, as the refusal names it.
    :return: The same instant, in UTC.
    :raises StorageError: ``now`` has no zone, so it names no instant.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise StorageError(f"{whose} answered {now.isoformat()}, a time with no zone, which names no instant")
    return now.astimezone(UTC)


def _read_in_utc(clock: Clock) -> Clock:
    """A caller's clock, read through :func:`_in_utc`: what :class:`EvalStorage` hands on in its place.

    :param clock: The clock the caller handed in.
    :return: A clock answering each of its readings in UTC, or refusing one with no zone.
    """

    def read() -> datetime:
        return _in_utc(clock(), "this storage's clock")

    return read


class EvalStorage:
    """Storage for eval documents over one document store.

    Load paths go through each model's own ``from_dict``, which validates exactly as construction
    does: a stored document with a field the model does not declare, without one it requires, or
    written under another ``schema_version`` is refused, never coerced or filtered — see the module
    docstring. Every read and write refuses a call on a thread running an event loop
    (:exc:`~threetears.evals.schema.StoreCalledOnEventLoop`), so async code offloads it.
    """

    def __init__(self, store: DocumentStore, *, host_doc_types: Sequence[str] = (), clock: Clock | None = None):
        """Initialize storage over the store the host supplies.

        :param store: The one store every eval document is read from and written to.
        :param host_doc_types: The ``doc_type`` values of documents the host keeps in the same store.
            This class never reads or writes them; :meth:`nuke_all_eval_data` sweeps them, so a
            wipe leaves nothing of the host's behind. Empty means the host keeps none there,
            which is a statement about the host rather than a default standing in for one.
        :param clock: This process's clock: the one door the engine's time comes in by. :attr:`clock` hands it on to
            the job manager and every launch built over this storage, and :meth:`store_time` reads it over a store that
            keeps none; ``None`` reads :func:`~threetears.evals.schema.stamps.system_clock`. Each reading of a supplied
            clock is checked here, once for every stamp: a time with no zone is refused and an aware one is converted
            to UTC, so no stamp names no instant and none sorts out of order against another written in UTC. A store
            that keeps a clock of its own is still asked for lease time, so every process sharing it reads one clock.
        :raises ValueError: A host type is also one of :data:`EVAL_DOC_TYPES` — the engine's own, which
            the host does not get to declare twice.
        :raises TypeError: The store's ``by_doc_type`` does not declare ``field_in``: see :func:`_require_field_in`.
        """
        claimed = set(host_doc_types) & set(EVAL_DOC_TYPES)
        if claimed:
            raise ValueError(f"host_doc_types names the engine's own doc types: {sorted(claimed)}")
        _require_field_in(store)
        self._document_store = store
        self._host_doc_types = tuple(host_doc_types)
        self._clock: Clock = system_clock if clock is None else _read_in_utc(clock)

    @property
    def clock(self) -> Clock:
        """This process's clock: the one handed in at construction, each reading refused when it names no zone and
        answered in UTC, else :func:`~threetears.evals.schema.stamps.system_clock`. What every record the engine stamps
        in the writer's own time is stamped with, and what :meth:`store_time` reads over a store that keeps no clock.

        :raises StorageError: On a reading, when the clock handed in answered a time with no zone.
        """
        return self._clock

    @property
    def _store(self) -> DocumentStore:
        """The store, for a call about to be made on it: refused on a thread running an event loop.

        Every read and write here reaches the store through this property, so no method can call it
        on the loop, whichever store the host handed in.

        :raises StoreCalledOnEventLoop: The calling thread is running an event loop.
        """
        refuse_on_event_loop()
        return self._document_store

    @staticmethod
    def _hydrate[M: EvalBaseModel](model_cls: type[M], data: dict[str, Any]) -> M:
        """Reconstruct one model from a stored document.

        The document arrives with the storage stamp already removed — that is the
        port's contract.
        """
        return model_cls.from_dict(data)

    def _hydrate_all[M: EvalBaseModel](self, model_cls: type[M], rows: list[dict[str, Any]]) -> list[M]:
        """Reconstruct a list of models from stored documents (see :meth:`_hydrate`), each job record settled."""
        return self._settled(model_cls, [self._hydrate(model_cls, row) for row in rows])

    def _settled[M: EvalBaseModel](self, model_cls: type[M], records: list[M]) -> list[M]:
        """``records`` as every process reads them: a job record whose lease lapsed before it ended, written lost.

        The one settling read every surface goes through — a run's get and its listings, a sweep's, an analysis
        attempt's, and any other job record a reader loads: a record of a leased kind
        (:func:`~threetears.evals.kernel.job_leases.leased_kind_of`) that has not ended, and whose lease has
        lapsed or which carries none, is settled exactly as ``job_poll`` settles it
        (:func:`~threetears.evals.kernel.job_leases.settle_job_record`), so a process that died holding a job
        does not leave it reading ``running`` on any surface, and no count of what is still running counts it.
        A record that has ended, or whose holder still renews it, is returned as read; only a lapsed one costs a
        read and a conditional write. The lease machinery's own reads (:meth:`load_job_record`, the reads that
        return an etag) and the boot reclaim's scan (:meth:`query_non_terminal_eval_runs`) are not settled here:
        they are what settling is made of, and the reclaim counts what it writes lost itself.

        **A record another writer keeps moving never breaks the read.** Each is settled on its own
        (:func:`~threetears.evals.kernel.job_leases.settle_tolerantly`): one whose lost write keeps losing its race is
        returned as stored and logged, and the rest of the list is still read; one this build cannot read or write
        lost raises its ``ValidationError``, as reading it does. Settling a run reads nothing past the run that can
        fail it: a result that cannot be read leaves the lost run's completeness unknown, named in its
        ``error_details``, rather than refusing the write.
        """
        kind = leased_kind_of(model_cls) if issubclass(model_cls, EvalDocumentModel) else None
        if kind is None:
            return records
        open_records = [index for index, record in enumerate(records) if not kind.ended(record)]
        if not open_records:
            return records
        now = self.store_time()
        settled = list(records)
        for index in open_records:
            record: Any = records[index]
            if lease_lapsed(record, now):
                # Per record, as the boot reclaim settles its rows: one another writer keeps moving reads as stored.
                current = settle_tolerantly(self, kind, record.id, record.scope_id)
                if current is not None:
                    settled[index] = cast(M, current)
        return settled

    @staticmethod
    def _of_type[M: EvalBaseModel](model_cls: type[M], data: dict[str, Any] | None) -> dict[str, Any] | None:
        """``data`` when it is a document of ``model_cls``'s type, else ``None`` — the one id-read type check.

        A point read is by id alone (:meth:`~threetears.evals.schema.store_port.DocumentStore.get`),
        and ids of different types share a scope: a run's id, its results' ids and each result's
        ``<id>:trace`` all resolve there. A document of another type is not the document asked for, so
        it reads as none rather than reaching the wrong model's validator: every load by id goes through
        here, and every caller's absent branch (``NotFoundError`` at a read surface) is the answer. A
        document with no ``doc_type`` at all is left to the model's own validation.
        """
        if data is None:
            return None
        stored = data.get("doc_type")
        expected = model_cls.model_fields["doc_type"].default
        return None if stored is not None and stored != expected else data

    def _save(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Upsert ``document`` with :func:`_save_document`, which raises on any failure."""
        _save_document(self._store, document, if_match=if_match, create_only=create_only)

    # =========================================================================
    # Job records — the lease fields every job record carries (JobRecordStore, LeaseStore)
    # =========================================================================

    def load_job_record[R: EvalDocumentModel](
        self, model: type[R], record_id: str, scope_id: str, /
    ) -> tuple[R | None, str | None]:
        """Load one job record of ``model``'s type plus the token a conditional write of it must present.

        :param model: The record's model — :class:`EvalRun`, :class:`EvalSweep` or :class:`EvalAnalysisAttempt`.
        :param record_id: Its id.
        :param scope_id: The scope it lives in.
        :return: ``(record, etag)``, or ``(None, None)`` when no record of that type resolves there (:meth:`_of_type`).
        """
        data, etag = self._store.get_with_etag(record_id, scope_id)
        data = self._of_type(model, data)
        if data is None:
            return None, None
        return self._hydrate(model, data), etag

    def save_job_record(self, document: dict[str, Any], /, *, if_match: str | None, create_only: bool = False) -> None:
        """Write a job record whole — as its model's ``to_dict`` writes it — conditionally when ``if_match`` is given.

        A document rather than a model, so one write serves every job record type; the record carries its own
        scope. The lease machinery writes only records it read whole (:meth:`load_job_record`), so a run here never
        lacks payload a listing left out. A job's first write is ``create_only``: it starts the job, and a record
        already stored under its id is a job already started, never one to write over.

        :raises ConflictError: ``if_match`` was given and the stored record has moved on, or ``create_only`` was given
            and a record is already stored under the id.
        :raises StorageError: Any other write failure.
        """
        self._save(document, if_match=if_match, create_only=create_only)

    def merge_job_record_fields(self, record_id: str, scope_id: str, fields: dict[str, Any], /) -> bool:
        """Set top-level fields on a job record in place — a cancel request — without reading or re-sending it.

        Unconditional, as :meth:`~threetears.evals.schema.store_port.DocumentStore.merge_fields` is, and it mints
        a new etag, so the holder's next conditional write re-reads and sees the request.

        :param record_id: The record's id.
        :param scope_id: The scope it lives in.
        :param fields: The fields and their new values.
        :return: ``True`` when the record was written; ``False`` when there is no such document.
        :raises StorageError: The write failed.
        """
        try:
            return self._store.merge_fields(record_id, scope_id, fields)
        # prawduct:ok-broad-except — DB write boundary; re-raised as a typed eval error
        except Exception as e:
            log.error("Failed to merge %s into job record %s (scope %s) — %s", sorted(fields), record_id, scope_id, e)
            raise StorageError(f"failed to write job record '{record_id}': {e}") from e

    def store_time(self) -> datetime:
        """The time leases are stamped and compared in: the store's own when it keeps a clock, this process's otherwise.

        A store offering :class:`~threetears.evals.schema.store_port.StoreClock` is asked, so every process sharing it
        reads one clock; any other store is read on this process's clock (:attr:`clock`), in UTC.

        :return: An aware datetime, in UTC.
        :raises StorageError: The clock read (the store's, or this storage's) answered a naive datetime, which names
            no instant.
        """
        store = self._store
        if not isinstance(store, StoreClock):
            return self._clock()
        return _in_utc(store.now(), "the store's clock")

    def _load[M: EvalBaseModel](self, model_cls: type[M], doc_id: str, scope_id: str) -> M | None:
        """One document by id within a scope, hydrated and, a job record, settled (:meth:`_settled`), or ``None``
        when no document of its type resolves there."""
        data = self._of_type(model_cls, self._store.get(doc_id, scope_id))
        if data is None:
            return None
        (loaded,) = self._settled(model_cls, [self._hydrate(model_cls, data)])
        return loaded

    # =========================================================================
    # EvalTemplate
    # =========================================================================

    def save_template(self, template: EvalTemplate) -> None:
        """Persist a template in the scope it names."""
        self._save(template.to_dict())

    def load_template(self, template_id: str, scope_id: str) -> EvalTemplate | None:
        """Load a template by id within a scope."""
        return self._load(EvalTemplate, template_id, scope_id)

    def load_templates(self, template_ids: Sequence[str], scope_id: str, /) -> list[EvalTemplate]:
        """Load the named templates within a scope, archived or not, in one batch read.

        :param template_ids: The templates to read. Empty asks the store nothing; one named twice is read once.
        :param scope_id: The scope they live in.
        :return: One template per id that resolves there; an absent id is skipped.
        """
        if not template_ids:
            return []
        items = self._store.get_many("eval_template", list(dict.fromkeys(template_ids)), scope_id)
        return self._hydrate_all(EvalTemplate, items)

    def load_template_by_name(self, name: str, scope_id: str) -> EvalTemplate | None:
        """Load the template a ``name`` resolves to within a scope: its current revision.

        A name holds one record per revision (``EvalTemplate.revision``; a definition reset writes the next as a new
        record), so it resolves to its newest non-archived revision, and, when every revision is archived, to its
        newest one. An older revision stays readable by id (:meth:`load_template`). Newest is the highest
        ``revision``, then the latest ``created_at``, then the id, so two records an older writer left under one name
        resolve the same way on every read.
        """
        revisions = self._hydrate_all(EvalTemplate, self._store.by_doc_type("eval_template", scope_id, name=name))
        return current_revision(revisions)

    def query_templates(
        self,
        scope_id: str,
        *,
        archived: bool | None = None,
        required_tool: str | None = None,
        universal: bool | None = None,
    ) -> list[EvalTemplate]:
        """Query templates in a scope.

        ``required_tool`` filters Python-side (template counts are small).
        ``archived=None`` returns both archived and active. ``universal=None``
        returns both universal (boundary-battery) and subject-scoped templates.
        """
        field_eq: dict[str, Any] = {}
        if archived is not None:
            field_eq["archived"] = archived
        if universal is not None:
            field_eq["universal"] = universal

        templates = self._hydrate_all(EvalTemplate, self._store.by_doc_type("eval_template", scope_id, **field_eq))
        if required_tool:
            templates = [t for t in templates if required_tool in t.tools_required]
        return templates

    def delete_template(self, template_id: str, scope_id: str) -> bool:
        """Delete a template by id within a scope."""
        return self._store.delete(template_id, scope_id)

    # =========================================================================
    # JudgeConfig — versioned judge prompt + model + decoding params
    # =========================================================================

    def save_judge_config(self, config: JudgeConfig) -> None:
        """Persist a judge config in the scope it names."""
        self._save(config.to_dict())

    def load_judge_config(self, config_id: str, scope_id: str) -> JudgeConfig | None:
        """Load a judge config by id within a scope."""
        return self._load(JudgeConfig, config_id, scope_id)

    def load_active_judge_config(self, rubric_dim_id: str, scope_id: str) -> JudgeConfig | None:
        """Return the active judge config for a rubric dim in a scope, or ``None``.

        Active = the non-archived config with the latest ``created_at`` for this
        ``rubric_dim_id``. That's the versioning rule: authoring a new config supersedes the
        prior one for live runs while the old one stays queryable for historical-run
        interpretation. ``None`` means the judge service falls back to its built-in default
        prompt for the dim. ``created_at`` is an ISO-8601 string, ordered lexicographically.
        """
        items = self._store.by_doc_type(
            "judge_config",
            scope_id,
            rubric_dim_id=rubric_dim_id,
            archived=False,
            order_by="created_at",
            descending=True,
            limit=1,
        )
        if not items:
            return None
        return self._hydrate(JudgeConfig, items[0])

    def query_judge_configs(
        self,
        scope_id: str,
        *,
        rubric_dim_id: str | None = None,
        archived: bool | None = None,
    ) -> list[JudgeConfig]:
        """Query judge configs in a scope, newest first.

        ``rubric_dim_id`` and ``archived`` are optional filters; both ``None``
        returns every config in the scope (active and archived, all dims).
        """
        field_eq: dict[str, Any] = {}
        if rubric_dim_id is not None:
            field_eq["rubric_dim_id"] = rubric_dim_id
        if archived is not None:
            field_eq["archived"] = archived
        items = self._store.by_doc_type("judge_config", scope_id, order_by="created_at", descending=True, **field_eq)
        return self._hydrate_all(JudgeConfig, items)

    def delete_judge_config(self, config_id: str, scope_id: str) -> bool:
        """Delete a judge config by id within a scope."""
        return self._store.delete(config_id, scope_id)

    def save_judge_config_tombstone(self, tombstone: JudgeConfigTombstone) -> None:
        """Persist the record that a judge config slot was deleted, in the scope it names."""
        self._save(tombstone.to_dict())

    def query_judge_config_tombstones(self, scope_id: str) -> list[JudgeConfigTombstone]:
        """Every judge config tombstone in a scope, newest first — the slots a seed must not write back."""
        return self._hydrate_all(
            JudgeConfigTombstone,
            self._store.by_doc_type("judge_config_tombstone", scope_id, order_by="deleted_at", descending=True),
        )

    # =========================================================================
    # CatalogRubricDim — shared, versioned, reusable rubric dimensions
    # =========================================================================

    def save_rubric_dim(self, dim: CatalogRubricDim) -> None:
        """Persist a catalog rubric dim in the scope it names."""
        self._save(dim.to_dict())

    def load_rubric_dim(self, dim_id: str, scope_id: str) -> CatalogRubricDim | None:
        """Load a catalog rubric dim by id within a scope."""
        return self._load(CatalogRubricDim, dim_id, scope_id)

    def load_active_rubric_dim(self, key: str, scope_id: str) -> CatalogRubricDim | None:
        """Return the active catalog rubric dim for a key in a scope, or ``None``.

        Active = the non-archived record with the latest ``created_at`` for this
        ``key``. That's the versioning rule: re-authoring a dim writes a new record (new id,
        same key) that supersedes the prior one while the old one stays queryable for
        historical-run / calibration interpretation. ``None`` means no active dim for that key.
        """
        items = self._store.by_doc_type(
            "rubric_dim",
            scope_id,
            key=key,
            archived=False,
            order_by="created_at",
            descending=True,
            limit=1,
        )
        if not items:
            return None
        return self._hydrate(CatalogRubricDim, items[0])

    def query_rubric_dims(
        self,
        scope_id: str,
        *,
        axis: str | None = None,
        universal: bool | None = None,
        archived: bool | None = None,
    ) -> list[CatalogRubricDim]:
        """Query catalog rubric dims in a scope, newest first.

        ``axis`` / ``universal`` / ``archived`` filter in the store. All ``None`` returns every dim
        in the scope (active and archived, all axes).
        """
        field_eq: dict[str, Any] = {}
        if axis is not None:
            field_eq["axis"] = axis
        if universal is not None:
            field_eq["universal"] = universal
        if archived is not None:
            field_eq["archived"] = archived
        return self._hydrate_all(
            CatalogRubricDim,
            self._store.by_doc_type("rubric_dim", scope_id, order_by="created_at", descending=True, **field_eq),
        )

    def delete_rubric_dim(self, dim_id: str, scope_id: str) -> bool:
        """Delete a catalog rubric dim by id within a scope."""
        return self._store.delete(dim_id, scope_id)

    def save_rubric_dim_tombstone(self, tombstone: RubricDimTombstone) -> None:
        """Persist the record that a rubric dim key was deleted, in the scope it names."""
        self._save(tombstone.to_dict())

    def query_rubric_dim_tombstones(self, scope_id: str) -> list[RubricDimTombstone]:
        """Every rubric dim tombstone in a scope, newest first — the keys a seed must not write back."""
        return self._hydrate_all(
            RubricDimTombstone,
            self._store.by_doc_type("rubric_dim_tombstone", scope_id, order_by="deleted_at", descending=True),
        )

    # =========================================================================
    # CaseSet — named, versioned, append-only case lists
    # =========================================================================

    def save_case_set(self, case_set: CaseSet) -> None:
        """Store a new version of a case set, refusing one whose ``(scope, name, version)`` exists.

        Append-only: a stored version is never rewritten, so a name and version mean one list of cases for as
        long as the store holds it. Changing a set is minting ``version + 1``
        (:func:`~threetears.evals.run.case_sets.mint_case_set`). The check reads before it writes; the store
        port has no create-if-absent write, so two writers minting the same version at the same instant can
        both pass it, and the later write lands — the window a host serialises minting against if it allows
        concurrent writers to one name.

        :raises ConflictError: That version of that set is already stored.
        """
        if self._store.get(case_set.id, case_set.scope_id) is not None:
            raise ConflictError(
                f"case set {case_set.name!r} v{case_set.version} already exists in scope {case_set.scope_id!r}, and a "
                "case set is append-only",
                remedy="mint the next version with case_set_mint instead of rewriting this one",
            )
        self._save(case_set.to_dict())

    def load_case_set(self, name: str, version: int, scope_id: str) -> CaseSet | None:
        """One version of a case set by name, or ``None`` when that version is not stored in the scope."""
        return self._load(CaseSet, case_set_doc_id(name, version), scope_id)

    def query_case_sets(self, scope_id: str, *, name: str | None = None) -> list[CaseSet]:
        """Every case set in a scope (or every version of one name), newest version first within a name."""
        field_eq: dict[str, Any] = {} if name is None else {"name": name}
        sets = self._hydrate_all(CaseSet, self._store.by_doc_type("case_set", scope_id, **field_eq))
        return sorted(sets, key=lambda case_set: (case_set.name, -case_set.version))

    # =========================================================================
    # EvalSweep — a multi-arm launch's own record
    # =========================================================================

    def save_sweep(self, sweep: EvalSweep, *, if_match: str | None = None) -> None:
        """Persist a sweep's record in the scope it names; conditionally when ``if_match`` is given.

        :raises ConflictError: ``if_match`` was given and the stored record has moved on.
        :raises StorageError: Any other write failure.
        """
        self._save(sweep.to_dict(), if_match=if_match)

    def load_sweep(self, sweep_id: str, scope_id: str) -> EvalSweep | None:
        """Load a sweep's record by id within a scope."""
        return self._load(EvalSweep, sweep_id, scope_id)

    def query_job_records_in_outcome[R: EvalDocumentModel](
        self, model: type[R], scope_id: str, outcomes: Iterable[str], /
    ) -> tuple[list[R], int]:
        """The scope's job records of ``model``'s type whose ``outcome`` is any of ``outcomes``, in one read, settled
        as every read settles one, each row the model refuses left out and counted.

        For any job record that ends with an ``outcome`` (a sweep's, a launch's). When ``outcomes`` holds
        ``cancelled``, a record still stored ``running`` whose lease has lapsed is read too, written lost
        (``cancelled``), and matched. The rows are matched by the store's ``field_in``, which every backend answers.

        :param model: The records' model; its ``doc_type`` selects the rows.
        :param scope_id: The scope whose records to read.
        :param outcomes: The outcomes to match.
        :return: The matching records that read, settled; and how many rows stored with a matching outcome this
            build's model refused.
        """
        wanted = set(outcomes)
        asked = wanted | ({"running"} if "cancelled" in wanted else set())
        doc_type = str(model.model_fields["doc_type"].default)
        rows = self._store.by_doc_type(doc_type, scope_id, field_in={"outcome": sorted(asked)}) if asked else []
        read, refused = self._hydrate_isolating(model, rows)
        stored_matching = {row.get("id") for row in rows if row.get("outcome") in wanted}
        settled = self._settled(model, read)
        return (
            [record for record in settled if getattr(record, "outcome") in wanted],
            sum(1 for row in refused if row.row_id in stored_matching),
        )

    # =========================================================================
    # EvalCampaign — the analysis hub
    # =========================================================================

    def save_campaign(self, campaign: EvalCampaign, *, if_match: str | None = None) -> None:
        """Persist a campaign in the scope it names, once the document it writes is shown to read back.

        Every scope's campaign listing reads every campaign, so one campaign that could not be read back would
        refuse the listing, the curation cascade and every read over them. A ``model_copy`` skips validation, so an
        instance can hold what its stored read refuses; the write is held to the stored read before it is made.

        :param campaign: The campaign.
        :param if_match: The etag the campaign was loaded with (:meth:`load_campaign_with_etag`): the write lands only
            if nothing wrote since. None writes whatever is stored, which only a create may ask for.
        :raises ValidationFailedError: The document would not read back; nothing was written.
        :raises ConflictError: ``if_match`` was given and the stored campaign has moved on, or is gone.
        :raises StorageError: Any other write failure.
        """
        document = campaign.to_dict()
        try:
            EvalCampaign.from_dict(document)
        except ValidationError as unreadable:
            raise ValidationFailedError(
                f"campaign {campaign.id!r} would be stored as a document its own read refuses, so nothing was "
                f"written: {unreadable}",
                remedy=SCHEMA_REMEDY,
            ) from unreadable
        self._save(document, if_match=if_match)

    def load_campaign(self, campaign_id: str, scope_id: str) -> EvalCampaign | None:
        """Load a campaign by id within a scope."""
        return self._load(EvalCampaign, campaign_id, scope_id)

    def load_campaign_with_etag(self, campaign_id: str, scope_id: str) -> tuple[EvalCampaign | None, str | None]:
        """Load a campaign plus the token a conditional write of it must present (:meth:`save_campaign`).

        :param campaign_id: The campaign's id.
        :param scope_id: The scope it lives in.
        :return: ``(campaign, etag)``, or ``(None, None)`` when no campaign resolves there.
        """
        data, etag = self._store.get_with_etag(campaign_id, scope_id)
        data = self._of_type(EvalCampaign, data)
        if data is None:
            return None, None
        return self._hydrate(EvalCampaign, data), etag

    def list_campaigns(
        self,
        scope_id: str,
        *,
        subject_id: str | None = None,
        behavior: str | None = None,
        archived: bool | None = None,
    ) -> list[EvalCampaign]:
        """Query campaigns in a scope, newest first.

        ``subject_id`` / ``behavior`` / ``archived`` are optional
        equality filters; all ``None`` returns every campaign in the scope.
        """
        field_eq: dict[str, Any] = {}
        if subject_id is not None:
            field_eq["subject_id"] = subject_id
        if behavior is not None:
            field_eq["behavior"] = behavior
        if archived is not None:
            field_eq["archived"] = archived
        items = self._store.by_doc_type("eval_campaign", scope_id, order_by="created_at", descending=True, **field_eq)
        return self._hydrate_all(EvalCampaign, items)

    def list_campaigns_page(
        self,
        scope_id: str,
        *,
        limit: int,
        after: tuple[Any, str] | None = None,
        archived: bool | None = None,
    ) -> CampaignsPage:
        """One page of the scope's campaigns, newest first by ``(created_at, id)``, the archive filter in the read.

        Read through :func:`~threetears.evals.schema.store_port.page_by_doc_type`, so a store that declares ``after``
        pages in its backend and one written before it is read whole and paged here. One row past the page is asked
        for, so ``after`` is ``None`` exactly when no campaign remains.

        :param scope_id: The scope.
        :param limit: The page's size, at least 1.
        :param after: Where the page starts: the ``after`` of the page before, or ``None`` for the first.
        :param archived: Only archived (``True``) or only active (``False``) campaigns; ``None`` for both. A campaign
            stored without the field, or with it null, is active, as its model reads it.
        :return: The page.
        :raises UnreadableRecordError: A campaign on the page does not validate under this build's model.
        """
        rows = page_by_doc_type(
            self._store,
            "eval_campaign",
            scope_id,
            order_by="created_at",
            limit=limit + 1,
            after=after,
            field_in=_archived_predicate(archived),
        )
        page, after_page = _cut_page(rows, limit)
        return CampaignsPage(campaigns=self._hydrate_all(EvalCampaign, page), after=after_page)

    def declared_campaigns_holding(self, run_ids: Iterable[str], scope_id: str) -> list[EvalCampaign]:
        """The scope's declared (not exploratory) campaigns holding any of ``run_ids``, oldest first.

        What an exploratory campaign feeds, asked of the whole scope rather than of one page of a listing, so paging
        a listing never hides a campaign it feeds. Whether a campaign is exploratory is derived from its aspects
        (:attr:`~threetears.evals.kernel.campaign.EvalCampaign.exploratory`), never a stored field a read could match,
        so every campaign of the scope is read and the declared ones holding a run are kept: one read, whatever the
        number of runs asked about. No run asked about reads nothing.

        :param run_ids: The runs.
        :param scope_id: The scope.
        :return: The campaigns, oldest first by ``(created_at, id)``.
        :raises UnreadableRecordError: A campaign of the scope does not validate under this build's model.
        """
        wanted = set(run_ids)
        if not wanted:
            return []
        every = self._hydrate_all(EvalCampaign, self._store.by_doc_type("eval_campaign", scope_id))
        held = [campaign for campaign in every if not campaign.exploratory and wanted & set(campaign.run_ids)]
        return sorted(held, key=lambda campaign: (campaign.created_at, campaign.id))

    # =========================================================================
    # EvalAnalysis / EvalInsight
    # Generated, stored analysis of a campaign + the insights it mints.
    # =========================================================================

    def save_analysis(self, analysis: EvalAnalysis) -> None:
        """Persist an analysis in the scope it names: whole when it fits one stored row, else in parts
        (:meth:`_save_in_parts`)."""
        self._save_in_parts(analysis.to_dict())

    def load_analysis(self, analysis_id: str, scope_id: str) -> EvalAnalysis | None:
        """Load an analysis by id within a scope, joined from its parts when it is stored in parts.

        :raises ValidationError: It does not read under this build's model.
        :raises UnreadableRecordError: Its parts do not join (one is missing or altered).
        """
        data = self._of_type(EvalAnalysis, self._store.get(analysis_id, scope_id))
        if data is None:
            return None
        return self._hydrate(EvalAnalysis, self._joined(data, scope_id))

    def analysis_archived(self, analysis_id: str, scope_id: str) -> bool | None:
        """Whether one stored analysis is archived, read off the document without hydrating it.

        Retraction-by-archive needs this one flag, and it is asked on every bundle assembly and
        every insight listing. Hydrating the whole analysis to answer it would make one stored
        document that a newer validator rejects abort both reads — including the listing an
        operator uses to find the insight to delete. A document that does not resolve answers
        ``None``; one with no ``archived`` field was never archived.

        :param analysis_id: The analysis to ask about.
        :param scope_id: The scope it lives in.
        :return: ``True`` or ``False`` for a stored analysis, ``None`` when none resolves.
        """
        return self.analyses_archived([analysis_id], scope_id).get(analysis_id)

    def analyses_archived(self, analysis_ids: Sequence[str], scope_id: str, /) -> dict[str, bool]:
        """Whether each named analysis is archived, read off the documents in one batch read, hydrating none.

        :meth:`analysis_archived` for many analyses at once — every analysis a subject's insight ledger names — and
        for the same reason it reads the flag alone: the store reduces each analysis to its id and flag, so one a
        newer validator rejects cannot abort the read, and a memo's bundle is never shipped.

        :param analysis_ids: The analyses to ask about. Empty asks the store nothing; one named twice is read once.
        :param scope_id: The scope they live in.
        :return: Analysis id → whether it is archived, for each that resolves; one with no ``archived`` field was never
            archived. An analysis that does not resolve is absent, where :meth:`analysis_archived` answers ``None``.
        """
        if not analysis_ids:
            return {}
        items = self._store.get_many(
            "eval_analysis", list(dict.fromkeys(analysis_ids)), scope_id, keep=["id", "archived"]
        )
        return {str(item["id"]): item.get("archived") is True for item in items}

    def load_reported_analysis(self, campaign_id: str, scope_id: str) -> EvalAnalysis | None:
        """The campaign's newest analysis that is not archived — the one its page reports — hydrating it alone.

        The store picks it, so a campaign's archived analyses, each holding every aspect's frozen bundle, are never
        shipped or read to find it: one read of the newest live analysis's ``created_at`` with its bundles, memo and
        resolutions left out, then the live analyses written at that instant, of which the greatest id is reported
        (:func:`_analysis_order`). Two written at one instant are rare; the order is stable all the same, and
        :meth:`list_analyses_by_campaign` names the same analysis first among the campaign's live ones.

        :param campaign_id: The campaign.
        :param scope_id: The scope it lives in.
        :return: The analysis, or ``None`` when the campaign has none that is not archived.
        """
        live = {"archived": [False, None]}
        newest = self._store.by_doc_type(
            "eval_analysis",
            scope_id,
            campaign_id=campaign_id,
            field_in=live,
            order_by="created_at",
            descending=True,
            limit=1,
            exclude=_ANALYSIS_HEAVY_FIELDS,
        )
        if not newest:
            return None
        tied = self._store.by_doc_type(
            "eval_analysis", scope_id, campaign_id=campaign_id, field_in=live, created_at=newest[0].get("created_at")
        )
        if not tied:
            # The newest was deleted or archived between the two reads: read again from the top.
            return self.load_reported_analysis(campaign_id, scope_id)
        return self._hydrate(EvalAnalysis, self._joined(max(tied, key=_analysis_order), scope_id))

    def list_analyses_by_campaign(self, campaign_id: str, scope_id: str) -> list[EvalAnalysis]:
        """Return every analysis attached to a campaign, newest first: by ``created_at``, then the greatest id
        (:func:`_analysis_order`), so two written at one instant list in one order on every store."""
        items = self._store.by_doc_type("eval_analysis", scope_id, campaign_id=campaign_id)
        joined = [self._joined(item, scope_id) for item in sorted(items, key=_analysis_order, reverse=True)]
        return self._hydrate_all(EvalAnalysis, joined)

    def list_analysis_heads_page(
        self,
        scope_id: str,
        *,
        limit: int,
        after: tuple[Any, str] | None = None,
        campaign_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], tuple[Any, str] | None]:
        """One page of the scope's stored analyses, newest first by ``(created_at, id)``, without their evidence.

        The store leaves every frozen bundle out before it ships a row, and no analysis is read through its model, so a
        page costs the same however large its analyses are. Read through
        :func:`~threetears.evals.schema.store_port.page_by_doc_type`, so a store that declares ``after`` pages in its
        backend. One row past the page is asked for, so the next page's ``after`` is None exactly when none remains.

        :param scope_id: The scope.
        :param limit: The page's size, at least 1.
        :param after: Where the page starts: the ``after`` of the page before, or None for the first.
        :param campaign_id: Only this campaign's analyses; None for every campaign's.
        :return: The page's stored rows without their evidence, and the next page's ``after``.
        """
        field_eq: dict[str, Any] = {} if campaign_id is None else {"campaign_id": campaign_id}
        rows = page_by_doc_type(
            self._store,
            "eval_analysis",
            scope_id,
            order_by="created_at",
            limit=limit + 1,
            after=after,
            exclude=_ANALYSIS_HEAVY_FIELDS,
            **field_eq,
        )
        return _cut_page(rows, limit)

    def load_analysis_heads(self, analysis_ids: Sequence[str], scope_id: str, /) -> list[dict[str, Any]]:
        """The named analyses without their evidence, in one read, in no order; one that is not stored is absent.

        :param analysis_ids: The analyses.
        :param scope_id: The scope they live in.
        :return: Their stored rows without their evidence.
        """
        return self._store.get_many("eval_analysis", list(analysis_ids), scope_id, keep=sorted(ANALYSIS_HEAD_FIELDS))

    def reported_analysis_heads(self, campaign_ids: Sequence[str], scope_id: str, /) -> dict[str, dict[str, Any]]:
        """Each named campaign's reported analysis (:meth:`load_reported_analysis`) without its evidence, in one read.

        :param campaign_ids: The campaigns. Empty asks the store nothing.
        :param scope_id: The scope they live in.
        :return: Campaign id -> the stored row, without its evidence, of its newest analysis that is not archived; a
            campaign with none is absent.
        """
        rows = self._store.by_doc_type(
            "eval_analysis",
            scope_id,
            field_in={"campaign_id": list(campaign_ids), "archived": [False, None]},
            exclude=_ANALYSIS_HEAVY_FIELDS,
        )
        # Oldest first, so the newest of each campaign is the one left.
        return {str(row["campaign_id"]): row for row in sorted(rows, key=_analysis_order)}

    def keep_analysis_listed(self, analysis_id: str, scope_id: str, listed: dict[str, Any], /) -> bool:
        """Keep what a listing says of an analysis with it, so the next listing reads it off the analysis's head.

        The one field is set in place (:data:`~threetears.evals.kernel.stored_parts.LISTED_FIELD`), so an analysis
        deleted meanwhile stays deleted and an archive landing beside it is kept.

        :param analysis_id: The analysis.
        :param scope_id: The scope it lives in.
        :param listed: What a listing says of it, as JSON.
        :return: Whether it was kept; False when no such analysis is stored.
        :raises StorageError: The write failed.
        """
        return self._set_analysis_fields(analysis_id, scope_id, {LISTED_FIELD: listed})

    def set_analysis_archived(
        self, analysis_id: str, scope_id: str, /, *, archived: bool, reason: str | None = None
    ) -> bool:
        """Set an analysis's ``archived`` flag and its reason in place, writing nothing else of it.

        The store sets the two fields on the document it holds, or writes nothing when it holds none, so an archive
        racing a delete never brings the analysis back.

        :param analysis_id: The analysis.
        :param scope_id: The scope it lives in.
        :param archived: The flag's new value.
        :param reason: Why it is archived; None for none.
        :return: Whether it was written; False when no such analysis is stored.
        :raises StorageError: The write failed.
        """
        return self._set_analysis_fields(analysis_id, scope_id, {"archived": archived, "archived_reason": reason})

    def _set_analysis_fields(self, analysis_id: str, scope_id: str, fields: dict[str, Any]) -> bool:
        """Set top-level fields of one stored analysis in place; False when none is stored under the id."""
        try:
            return self._store.merge_fields(analysis_id, scope_id, fields)
        # prawduct:ok-broad-except — DB write boundary; re-raised as a typed eval error
        except Exception as e:
            log.error("Failed to set %s on analysis %s (scope %s) — %s", sorted(fields), analysis_id, scope_id, e)
            raise StorageError(f"failed to write eval_analysis '{analysis_id}': {e}") from e

    def delete_analysis(self, analysis_id: str, scope_id: str) -> bool:
        """Delete an analysis by id within a scope, and its parts, raw, reporting whether the analysis was there.

        The parts are found by the analysis they name and deleted after it, so a failure part way leaves only parts
        no stored analysis names, which :meth:`drop_derived` sweeps. Parts of an analysis that is no longer there go too.
        """
        deleted = self._store.delete(analysis_id, scope_id)
        self._drop_unnamed_parts("eval_analysis", analysis_id, scope_id)
        return deleted

    def delete_report_plan(self, plan_id: str, scope_id: str) -> bool:
        """Delete a report plan, the retired report planner's, by id within a scope, reporting whether there was one:
        an analysis's delete sweeps the plan it stored, which nothing reads."""
        return self._store.delete(plan_id, scope_id)

    def save_report_snapshot(self, snapshot: EvalReportSnapshot) -> None:
        """Persist a report snapshot in the scope it names, only where none is stored under its id.

        A snapshot is immutable and its id is its content's (``report_snapshot_id``), so one already stored under the
        id holds the same report input and is never written over.

        :raises ConflictError: A snapshot is already stored under its id.
        :raises StorageError: Any other write failure.
        """
        self._save_in_parts(snapshot.to_dict(), create_only=True)

    def load_report_snapshot(self, snapshot_id: str, scope_id: str) -> EvalReportSnapshot | None:
        """Load a report snapshot by id within a scope, joined from its parts when it is stored in parts, or ``None``
        when none resolves.

        :raises ValidationError: The stored snapshot does not read under this build's model (a regenerable bump).
        :raises UnreadableRecordError: Its parts do not join (one is missing or altered).
        """
        data = self._of_type(EvalReportSnapshot, self._store.get(snapshot_id, scope_id))
        if data is None:
            return None
        return self._hydrate(EvalReportSnapshot, self._joined(data, scope_id))

    def report_snapshot_stored(self, snapshot_id: str, scope_id: str, /) -> bool:
        """Whether a report snapshot is stored under the id in the scope, read without shipping it.

        The cheap form of :meth:`load_report_snapshot` for a reader that only needs to know the snapshot is still
        there (an analysis listing, which marks a report document whose snapshot is gone): one ``get_many`` that
        keeps the snapshot's ``id`` alone, so its report input, most of what it weighs, is never shipped. Whether a
        stored snapshot still reads under this build is not answered; only :meth:`load_report_snapshot` answers that.

        **Provisional:** this method may change before it is declared part of the host contract.

        :param snapshot_id: The snapshot's id.
        :param scope_id: The scope it lives in.
        :return: ``True`` when a document of the snapshot's type is stored under the id; ``False`` when none is.
        :raises StorageError: The store failed to answer.
        """
        doc_type = EvalReportSnapshot.model_fields["doc_type"].default
        with _read_outage(f"report snapshot {snapshot_id!r}"):
            return bool(self._store.get_many(doc_type, [snapshot_id], scope_id, keep=("id",)))

    def report_docs_standing(
        self, snapshots: Mapping[str, str], scope_id: str, /
    ) -> tuple[dict[str, Any], frozenset[str]]:
        """Which of the named report documents, and of the snapshots they were written from, are still stored.

        Two reads that keep a field or two, whatever the number of documents, for a listing that already holds what
        each document says.

        :param snapshots: Report document id -> the id of the snapshot it was written from. Empty asks nothing.
        :param scope_id: The scope they live in.
        :return: Each stored document's id -> the version it was written under, and the snapshots stored.
        :raises StorageError: The store failed to answer.
        """
        if not snapshots:
            return {}, frozenset()
        doc_type = EvalReportSnapshot.model_fields["doc_type"].default
        with _read_outage("report documents and their snapshots"):
            docs = self._store.get_many("eval_report_doc", list(snapshots), scope_id, keep=("id", "schema_version"))
            held = self._store.get_many(doc_type, sorted(set(snapshots.values())), scope_id, keep=("id",))
        return {str(doc["id"]): doc.get("schema_version") for doc in docs}, frozenset(str(row["id"]) for row in held)

    def delete_report_snapshot(self, snapshot_id: str, scope_id: str) -> bool:
        """Delete a report snapshot by id within a scope, raw, reporting whether there was one.

        Raw, so a snapshot no model of this build reads can be deleted: the freeze deletes one stored under the id
        it would write that no longer reads or no longer matches its digest, and writes the fresh one in its place.
        Its parts go after it, as an analysis's do (:meth:`delete_analysis`).
        """
        deleted = self._store.delete(snapshot_id, scope_id)
        self._drop_unnamed_parts("eval_report_snapshot", snapshot_id, scope_id)
        return deleted

    # =========================================================================
    # Documents stored in parts — an analysis's, a snapshot's
    # =========================================================================

    def _save_in_parts(self, document: dict[str, Any], *, create_only: bool = False) -> None:
        """Write a document of a type stored in parts: whole when it fits one row, else its parts, then its head.

        The parts go first, each only where it is not already stored (a part's id names its content, so a stored one
        holds the same text), and the head last, so a stored head never names a part that was not written. Then every
        part of the head that the stored head does not name is deleted: the parts of the content it held before, or,
        when the head was not written because one is already stored (``create_only``), the parts this write added. The
        parts the stored head names are looked for once more, and any that is gone is written again. A
        write that fails part way leaves parts no head names, which the next write of the same content reuses and
        :meth:`drop_derived` sweeps.

        :param document: The document, as its model's ``to_dict`` gives it.
        :param create_only: Write the head only where nothing is stored under its id.
        :raises ConflictError: ``create_only`` and a document is already stored under the id.
        :raises StorageError: Any other write failure.
        """
        doc_type = str(document["doc_type"])
        head, parts = split_document(
            document, part_doc_type=_part_type(doc_type), head_fields=_STORED_IN_PARTS[doc_type][1]
        )
        head_id, scope_id = str(head["id"]), str(head["scope_id"])
        self._write_parts(doc_type, parts, scope_id)
        try:
            self._save(head, create_only=create_only)
        except ConflictError:
            self._drop_unnamed_parts(doc_type, head_id, scope_id)
            raise
        self._drop_unnamed_parts(doc_type, head_id, scope_id)
        # A split of the same content that lost its race may have taken these parts back before this head landed.
        self._put_back_parts(doc_type, head_id, scope_id, parts)

    def _write_parts(self, doc_type: str, parts: list[dict[str, Any]], scope_id: str) -> list[dict[str, Any]]:
        """Write each of a document's parts that is not already stored, each read through its part model first.

        A part's id names its head, its content's digest and its place, so a part stored under the id holds the same
        text: rewriting an unchanged document writes no part, and a write retried after a failure part way writes only
        the parts it did not reach. Returns the parts it wrote.
        """
        if not parts:
            return []
        part_type = _part_type(doc_type)
        wanted = [str(part["id"]) for part in parts]
        held = {str(row["id"]) for row in self._store.get_many(part_type, wanted, scope_id, keep=("id",))}
        part_model = _STORED_IN_PARTS[doc_type][0]
        unheld = [part for part in parts if part["id"] not in held]
        for part in unheld:
            self._save(part_model.model_validate(part).to_dict())
        return unheld

    def _joined(self, row: dict[str, Any], scope_id: str) -> dict[str, Any]:
        """A stored row of a type stored in parts, as the whole document its model reads: itself when stored whole, else
        its head joined to its parts, read :data:`_PARTS_PAGE` at a time; without what a listing keeps beside it
        (:data:`~threetears.evals.kernel.stored_parts.LISTED_FIELD`), which is no part of it.

        :raises UnreadableRecordError: The head's parts do not join: one is missing, or their text is not what the
            head digested.
        """
        doc_type = str(row.get("doc_type"))
        row = {field: value for field, value in row.items() if field != LISTED_FIELD}
        try:
            part_ids = manifest_part_ids(row)
            if part_ids is None:
                return row
            parts: list[dict[str, Any]] = []
            for start in range(0, len(part_ids), _PARTS_PAGE):
                parts += self._store.get_many(_part_type(doc_type), part_ids[start : start + _PARTS_PAGE], scope_id)
            return join_document(row, parts)
        except PartsUnjoined as unjoined:
            raise UnreadableRecordError(
                f"the {doc_type} {row.get('id')!r} in scope {scope_id!r} is stored in parts that do not join: {unjoined}",
                remedy=_UNJOINED_REMEDY,
                details={"doc_type": doc_type, "id": row.get("id")},
            ) from unjoined

    def _drop_unnamed_parts(self, doc_type: str, head_id: str, scope_id: str) -> int:
        """Delete every part stored for ``head_id`` that the head stored under it does not name; every one when no
        head is stored. Returns how many were deleted."""
        named = self._named_parts(doc_type, head_id, scope_id)
        rows = self._store.by_doc_type(_part_type(doc_type), scope_id, exclude=("text",), head_id=head_id)
        return sum(1 for row in rows if str(row["id"]) not in named and self._store.delete(str(row["id"]), scope_id))

    def _take_back_parts(self, doc_type: str, head_id: str, scope_id: str, written: list[dict[str, Any]]) -> None:
        """Delete the parts a refused write of ``head_id`` added, but for any its stored head names: another write of
        the same content names the same parts. A head stored while they are deleted may name them, so it is read once
        more, and what it names is written again."""
        named = self._named_parts(doc_type, head_id, scope_id)
        gone = [part for part in written if part["id"] not in named]
        for part in gone:
            self._store.delete(str(part["id"]), scope_id)
        self._put_back_parts(doc_type, head_id, scope_id, gone)

    def _put_back_parts(self, doc_type: str, head_id: str, scope_id: str, parts: list[dict[str, Any]]) -> None:
        """Write again each of ``parts`` that the head stored under ``head_id`` names and the store no longer holds; none
        where the document was deleted or replaced meanwhile, whose parts no head would name."""
        if parts:
            named = self._named_parts(doc_type, head_id, scope_id)
            self._write_parts(doc_type, [part for part in parts if part["id"] in named], scope_id)

    def _named_parts(self, doc_type: str, head_id: str, scope_id: str) -> set[str]:
        """The ids of the parts the head stored under ``head_id`` names; none when no head is stored, or it is whole."""
        stored = self._store.get_many(doc_type, [head_id], scope_id, keep=("id", MANIFEST_FIELD))
        try:
            return set(manifest_part_ids(stored[0]) or ()) if stored else set()
        except PartsUnjoined as unjoined:
            # A head whose manifest names nothing readable names no part: every part stored for it is unreachable.
            log.warning(
                "%s %s in scope=%s: its parts are deleted, as its head names none: %s",
                doc_type,
                head_id,
                scope_id,
                unjoined,
            )
            return set()

    def save_report_doc(self, report: EvalReportDoc, *, sessions: Sequence[EvalReportSession] = ()) -> None:
        """Persist a report document and the sessions that wrote it, in the scope it names, where none is stored yet.

        A report document is immutable: writing a report again stores a new one beside it, never over it. Its sessions
        are written first, each once, under the id its report and name give, and the document last, so a stored
        document's ``generation`` never names a session that was not written. A write that fails part way leaves the
        sessions written before it, which no stored document names and :meth:`drop_derived` sweeps, and no document.

        :param report: The report document.
        :param sessions: Its sessions, each naming this report and scope.
        :raises ValueError: A session names another report or another scope; nothing is written.
        :raises ConflictError: A report document, or one of its sessions, is already stored under its id.
        :raises StorageError: Any other write failure.
        """
        strays = [
            session.id
            for session in sessions
            if (session.report_doc_id, session.scope_id) != (report.id, report.scope_id)
        ]
        if strays:
            raise ValueError(
                f"report {report.id} in scope {report.scope_id} is stored with its own sessions only, not {strays}"
            )
        for session in sessions:
            self._save(session.to_dict(), create_only=True)
        self._save(report.to_dict(), create_only=True)

    def save_report_sessions(self, report_doc_id: str, scope_id: str, sessions: Sequence[EvalReportSession]) -> None:
        """Persist the sessions of a report write that ended with no document, under the id the attempt was given.

        Used when a write ends without a document to store (failed, refused, out of budget with nothing to keep), so the
        paid turns stay readable: :meth:`load_report_sessions` reads them back by ``report_doc_id`` as it reads a stored
        report's. When a document is stored, :meth:`save_report_doc` remains the path, and it writes the sessions with
        the document. Each session is written once, in the same shape a stored report's session has; no document names
        them, so :meth:`drop_derived` sweeps them and :meth:`delete_report_doc` removes them by this id.

        :param report_doc_id: The id minted for the attempt, which each session's id and ``report_doc_id`` name.
        :param scope_id: The scope the sessions are stored in.
        :param sessions: The sessions, each naming this id and scope.
        :raises ValueError: A session names another id or another scope; nothing is written.
        :raises ConflictError: A session is already stored under its id.
        :raises StorageError: Any other write failure.
        """
        strays = [
            session.id for session in sessions if (session.report_doc_id, session.scope_id) != (report_doc_id, scope_id)
        ]
        if strays:
            raise ValueError(
                f"attempt {report_doc_id} in scope {scope_id} is stored with its own sessions only, not {strays}"
            )
        for session in sessions:
            self._save(session.to_dict(), create_only=True)

    def load_report_doc(self, report_id: str, scope_id: str) -> EvalReportDoc | None:
        """Load a report document by id within a scope, or ``None`` when none resolves.

        :raises ValidationError: The stored document does not read under this build's model (a bump of
            :data:`~threetears.evals.schema.versioning.REPORT_DOC_SCHEMA_VERSION`, or a ``report-doc/1`` shape this build
            no longer accepts).
        """
        return self._load(EvalReportDoc, report_id, scope_id)

    def list_report_docs(
        self, scope_id: str, *, snapshot_id: str | None = None, campaign_id: str | None = None
    ) -> list[EvalReportDoc]:
        """Every report document in a scope, newest first, written from one snapshot or for one campaign when named.

        Newest is by ``created_at``, then the greatest id, so two written at one instant list in one order on every
        store. It reads no session: each is its own document, which :meth:`load_report_sessions` reads by its report.

        :param scope_id: The scope to read.
        :param snapshot_id: Only the documents written from this snapshot; ``None`` for any.
        :param campaign_id: Only the documents of this campaign; ``None`` for any.
        :return: The documents.
        :raises ValidationError: A stored document does not read under this build's model.
        """
        filters: dict[str, Any] = {
            field: value for field, value in (("snapshot_id", snapshot_id), ("campaign_id", campaign_id)) if value
        }
        items = self._store.by_doc_type("eval_report_doc", scope_id, **filters)
        return self._hydrate_all(EvalReportDoc, sorted(items, key=_analysis_order, reverse=True))

    def load_report_sessions(
        self, report_doc_id: str, scope_id: str, *, name: str | None = None
    ) -> dict[str, EvalReportSession]:
        """A stored report's sessions, by name: every one, or the one named.

        :param report_doc_id: The report document's id.
        :param scope_id: The scope it is stored in.
        :param name: One session's name (``analyst``, ``editor-<round>``); ``None`` for every one.
        :return: Each session found, by name, in name order; empty when none resolves.
        :raises ValidationError: A stored session does not read under this build's model (a report version bump).
        """
        if name is not None:
            session = self._load(EvalReportSession, report_session_id(report_doc_id, name), scope_id)
            return {} if session is None else {session.name: session}
        rows = self._store.by_doc_type("eval_report_session", scope_id, report_doc_id=report_doc_id)
        sessions = self._hydrate_all(EvalReportSession, rows)
        return {session.name: session for session in sorted(sessions, key=lambda session: session.name)}

    def delete_report_doc(self, report_id: str, scope_id: str) -> bool:
        """Delete a report document by id within a scope, and its sessions, raw, reporting whether the document was there.

        Raw, so a document no model of this build reads can be deleted; its sessions are found by the report they name,
        never through its generation record, and are deleted after it, so a failure part way leaves only sessions no
        document names, which :meth:`drop_derived` sweeps. Sessions of a report that is no longer there go too.
        """
        deleted = self._store.delete(report_id, scope_id)
        for row in self._store.by_doc_type(
            "eval_report_session", scope_id, exclude=("session",), report_doc_id=report_id
        ):
            self._store.delete(str(row["id"]), scope_id)
        return deleted

    def save_analyst_gap(self, gap: EvalAnalystGap) -> bool:
        """Persist one analyst gap or notice in the scope it names, only where none is stored under its id.

        A gap's id is its call's (``analyst_gap_id``), so a replay, a retried write or a second call naming the same gap
        finds the first one stored and leaves it as it is: one record per gap, the first one's provenance kept.

        :param gap: The gap.
        :return: ``True`` when it was written; ``False`` when a document was already stored under its id.
        :raises StorageError: Any other write failure.
        """
        try:
            self._save(gap.to_dict(), create_only=True)
        except ConflictError:
            return False
        return True

    def list_analyst_gaps(
        self, scope_id: str, *, limit: int, since: datetime | None = None
    ) -> tuple[list[EvalAnalystGap], bool]:
        """The newest analyst gaps and notices in a scope, at most ``limit``, oldest first, stored at or after ``since``.

        A bounded read: the store is asked for the newest ``limit + 1`` records by ``created_at`` (an addressing field)
        and nothing else, and ``since`` is read against each record's own time, so a window holding more than ``limit``
        records says so rather than reading every record the scope holds. Oldest is by ``created_at``, then the id.

        :param scope_id: The scope to read.
        :param limit: The most records returned, at least 1.
        :param since: An aware time; only the records stored at or after it. ``None`` for every one.
        :return: The records, and whether the window holds more than ``limit`` (the oldest were left unread).
        :raises ValueError: ``limit`` is below 1.
        :raises ValidationError: A stored gap does not read under this build's model.
        """
        if limit < 1:
            raise ValueError(f"a read of gaps reads at least one, not {limit}")
        rows = self._store.by_doc_type("eval_analyst_gap", scope_id, order_by="created_at", limit=limit + 1)
        gaps = self._hydrate_all(EvalAnalystGap, rows)
        if since is not None:
            gaps = [gap for gap in gaps if datetime.fromisoformat(gap.created_at) >= since]
        newest = sorted(gaps, key=lambda gap: (datetime.fromisoformat(gap.created_at), gap.id), reverse=True)
        return sorted(newest[:limit], key=lambda gap: (datetime.fromisoformat(gap.created_at), gap.id)), len(
            newest
        ) > limit

    def save_analysis_attempt(self, attempt: EvalAnalysisAttempt, *, if_match: str | None = None) -> None:
        """Persist one generation attempt's record in the scope it names; conditionally when ``if_match`` is given.

        :raises ConflictError: ``if_match`` was given and the stored record has moved on.
        :raises StorageError: Any other write failure.
        """
        self._save(attempt.to_dict(), if_match=if_match)

    def load_generation_slot_with_etag(
        self, campaign_id: str, scope_id: str
    ) -> tuple[EvalGenerationSlot | None, str | None]:
        """Load a campaign's generation slot plus the token a takeover must present; ``(None, None)`` when unclaimed."""
        return self.load_job_record(EvalGenerationSlot, generation_slot_id(campaign_id), scope_id)

    def claim_generation_slot(self, slot: EvalGenerationSlot, *, if_match: str | None) -> None:
        """Claim a campaign's generation slot: created when ``if_match`` is None, taken over with it otherwise.

        Never unconditional: a slot that does not exist is created with a create-only write, so of two processes
        creating it at once exactly one lands.

        :raises ConflictError: Another start claimed the slot first; re-read it.
        :raises StorageError: Any other write failure.
        """
        if if_match is None:
            self._save(slot.to_dict(), create_only=True)
        else:
            self._save(slot.to_dict(), if_match=if_match)

    def list_analysis_attempts_by_campaign(self, campaign_id: str, scope_id: str) -> list[EvalAnalysisAttempt]:
        """Return every generation attempt recorded against a campaign, newest first."""
        items = self._store.by_doc_type(
            "eval_analysis_attempt",
            scope_id,
            campaign_id=campaign_id,
            order_by="created_at",
            descending=True,
        )
        return self._hydrate_all(EvalAnalysisAttempt, items)

    def load_attempts_storing(self, analysis_ids: Sequence[str], scope_id: str, /) -> dict[str, EvalAnalysisAttempt]:
        """The generation attempt that stored each named analysis, in one read.

        :param analysis_ids: The analyses. Empty asks the store nothing.
        :param scope_id: The scope they live in.
        :return: Analysis id -> the attempt that stored it; an analysis no attempt records is absent.
        """
        items = self._store.by_doc_type(
            "eval_analysis_attempt", scope_id, field_in={"analysis_id": list(analysis_ids)}, order_by="created_at"
        )
        # Newest first, as a campaign's attempts list, so the newest naming an analysis is the one kept.
        attempts = self._hydrate_all(EvalAnalysisAttempt, items)
        return {str(attempt.analysis_id): attempt for attempt in reversed(attempts)}

    def save_insight(self, insight: EvalInsight) -> None:
        """Persist an insight in the scope it names."""
        self._save(insight.to_dict())

    def query_insights(
        self,
        scope_id: str,
        *,
        subject_id: str | None = None,
        source_campaign_id: str | None = None,
    ) -> list[EvalInsight]:
        """Query insights in a scope, newest first.

        ``subject_id`` / ``source_campaign_id`` are optional equality filters; both
        ``None`` returns every insight in the scope.

        **The insight's free-prose ``scope`` field is deliberately not a parameter here.** It
        matches by substring for the reason ``threetears.evals.analysis.service.list_insights``
        gives — it is free prose, so an exact match is not a filter an operator can type — and
        ``by_doc_type`` takes only ``field_eq``, which has no substring channel. Offering the name
        here with equality semantics is what made every hand-formed argument return an empty list.

        **This read is deliberately unlimited, and something depends on that.**
        ``by_doc_type`` takes ``limit``; this caller does not pass it, and
        ``threetears.evals.analysis.service.list_insights`` filters that prose by substring over
        what comes back. Paging here silently turns that into "matches within the first page"
        and reports a filtered miss as an absence — the exact defect the substring filter was
        added to end. Whoever bounds this read owes that filter a substring channel in the same
        change.

        :param scope_id: The scope whose insights to read.
        :param subject_id: Optional equality filter on the subject.
        :param source_campaign_id: Optional equality filter on the minting campaign.
        :return: The matching insights, newest observation first — all of them.
        """
        field_eq: dict[str, Any] = {}
        if subject_id is not None:
            field_eq["subject_id"] = subject_id
        if source_campaign_id is not None:
            field_eq["source_campaign_id"] = source_campaign_id
        items = self._store.by_doc_type("eval_insight", scope_id, order_by="observed_at", descending=True, **field_eq)
        return self._hydrate_all(EvalInsight, items)

    def query_insights_page(
        self,
        scope_id: str,
        *,
        limit: int,
        after: tuple[Any, str] | None = None,
        subject_id: str | None = None,
        source_campaign_id: str | None = None,
    ) -> tuple[list[EvalInsight], tuple[Any, str] | None]:
        """One page of :meth:`query_insights`, newest observation first by ``(observed_at, id)``.

        :param scope_id: The scope.
        :param limit: The page's size, at least 1.
        :param after: Where the page starts: the ``after`` of the page before, or None for the first.
        :param subject_id: As :meth:`query_insights` takes it.
        :param source_campaign_id: As :meth:`query_insights` takes it.
        :return: The page's insights, and the next page's ``after``: None when no insight remains.
        """
        asked = {"subject_id": subject_id, "source_campaign_id": source_campaign_id}
        field_eq: dict[str, Any] = {field: value for field, value in asked.items() if value is not None}
        rows = page_by_doc_type(
            self._store, "eval_insight", scope_id, order_by="observed_at", limit=limit + 1, after=after, **field_eq
        )
        page, after_page = _cut_page(rows, limit, order_by="observed_at")
        return self._hydrate_all(EvalInsight, page), after_page

    def load_insight(self, insight_id: str, scope_id: str) -> EvalInsight | None:
        """Load an insight by id within a scope."""
        return self._load(EvalInsight, insight_id, scope_id)

    def delete_insight(self, insight_id: str, scope_id: str) -> bool:
        """Delete an insight by id within a scope."""
        return self._store.delete(insight_id, scope_id)

    # =========================================================================
    # BlindRead — a drawn order of judged outputs and the answers given to it (durable v17.4)
    # =========================================================================

    def save_blind_read(self, read: BlindRead, *, if_match: str | None = None, create_only: bool = False) -> None:
        """Persist a blind read in the scope it names.

        :param read: The read.
        :param if_match: The etag the read was loaded with: the write lands only if nothing wrote since. None for none.
        :param create_only: Land only if nothing is stored under its id: a draw is written once.
        :raises ConflictError: The read moved since it was loaded, or (``create_only``) one is already stored.
        :raises StorageError: Any other write failure.
        """
        self._save(read.to_dict(), if_match=if_match, create_only=create_only)

    def load_blind_read_with_etag(self, read_id: str, scope_id: str) -> tuple[BlindRead | None, str | None]:
        """Load a blind read plus the token a conditional write of it must present (:meth:`save_blind_read`).

        :param read_id: The read's id.
        :param scope_id: The scope it lives in.
        :return: ``(read, etag)``, or ``(None, None)`` when no blind read resolves there.
        """
        data, etag = self._store.get_with_etag(read_id, scope_id)
        data = self._of_type(BlindRead, data)
        if data is None:
            return None, None
        return self._hydrate(BlindRead, data), etag

    def query_blind_reads(self, scope_id: str, *, campaign_id: str | None = None) -> list[BlindRead]:
        """The blind reads in a scope, oldest first, optionally those drawn over one campaign.

        :param scope_id: The scope to read.
        :param campaign_id: Optional equality filter on the campaign a read was drawn over.
        :return: The reads, by when they were drawn.
        """
        field_eq: dict[str, Any] = {} if campaign_id is None else {"campaign_id": campaign_id}
        items = self._store.by_doc_type("blind_read", scope_id, order_by="created_at", descending=False, **field_eq)
        return self._hydrate_all(BlindRead, items)

    def query_blind_reads_page(
        self,
        scope_id: str,
        *,
        limit: int,
        after: tuple[Any, str] | None = None,
        campaign_id: str | None = None,
    ) -> tuple[list[BlindRead], tuple[Any, str] | None]:
        """One page of the scope's blind reads, oldest first by ``(created_at, id)``, the campaign filter in the read.

        A read carries the evidence of every output it shows, so a listing reads the page it serves and no more;
        :meth:`query_blind_reads` reads them all. Read through
        :func:`~threetears.evals.schema.store_port.page_by_doc_type`, so a store that declares ``after`` pages in its
        backend. One row past the page is asked for, so the next page's ``after`` is ``None`` exactly when no read
        remains.

        :param scope_id: The scope.
        :param limit: The page's size, at least 1.
        :param after: Where the page starts: the ``after`` of the page before, or ``None`` for the first.
        :param campaign_id: Only the reads drawn over this campaign; ``None`` for every read.
        :return: The page's reads, and the last one's ``(created_at, id)``: the next page's ``after``, or ``None`` when
            no read remains past it.
        :raises UnreadableRecordError: A read on the page does not validate under this build's model.
        """
        field_eq: dict[str, Any] = {} if campaign_id is None else {"campaign_id": campaign_id}
        rows = page_by_doc_type(
            self._store,
            "blind_read",
            scope_id,
            order_by="created_at",
            descending=False,
            limit=limit + 1,
            after=after,
            **field_eq,
        )
        page, after_page = _cut_page(rows, limit)
        return self._hydrate_all(BlindRead, page), after_page

    # =========================================================================
    # ClaimRead — a stratified draw of one claim criterion's graded claims and the answers given to it (durable v17.10)
    # =========================================================================

    def save_claim_read(self, read: ClaimRead, *, if_match: str | None = None, create_only: bool = False) -> None:
        """Persist a claim read in the scope it names.

        :param read: The read.
        :param if_match: The etag the read was loaded with: the write lands only if nothing wrote since. None for none.
        :param create_only: Land only if nothing is stored under its id: a draw is written once.
        :raises ConflictError: The read moved since it was loaded, or (``create_only``) one is already stored.
        :raises StorageError: Any other write failure.
        """
        self._save(read.to_dict(), if_match=if_match, create_only=create_only)

    def load_claim_read_with_etag(self, read_id: str, scope_id: str) -> tuple[ClaimRead | None, str | None]:
        """Load a claim read plus the token a conditional write of it must present (:meth:`save_claim_read`).

        :param read_id: The read's id.
        :param scope_id: The scope it lives in.
        :return: ``(read, etag)``, or ``(None, None)`` when no claim read resolves there.
        """
        data, etag = self._store.get_with_etag(read_id, scope_id)
        data = self._of_type(ClaimRead, data)
        if data is None:
            return None, None
        return self._hydrate(ClaimRead, data), etag

    def query_claim_reads(self, scope_id: str, *, campaign_id: str | None = None) -> list[ClaimRead]:
        """The claim reads in a scope, oldest first, optionally those drawn over one campaign.

        :param scope_id: The scope to read.
        :param campaign_id: Optional equality filter on the campaign a read was drawn over.
        :return: The reads, by when they were drawn.
        """
        field_eq: dict[str, Any] = {} if campaign_id is None else {"campaign_id": campaign_id}
        items = self._store.by_doc_type("claim_read", scope_id, order_by="created_at", descending=False, **field_eq)
        return self._hydrate_all(ClaimRead, items)

    def query_claim_reads_page(
        self,
        scope_id: str,
        *,
        limit: int,
        after: tuple[Any, str] | None = None,
        campaign_id: str | None = None,
    ) -> tuple[list[ClaimRead], tuple[Any, str] | None]:
        """One page of :meth:`query_claim_reads`, oldest first by ``(created_at, id)``: a read carries the evidence of
        every claim it shows, so a listing reads the page it serves and no more.

        :param scope_id: The scope.
        :param limit: The page's size, at least 1.
        :param after: Where the page starts: the ``after`` of the page before, or None for the first.
        :param campaign_id: Only the reads drawn over this campaign; None for every read.
        :return: The page's reads, and the next page's ``after``: None when no read remains.
        """
        field_eq: dict[str, Any] = {} if campaign_id is None else {"campaign_id": campaign_id}
        rows = page_by_doc_type(
            self._store,
            "claim_read",
            scope_id,
            order_by="created_at",
            descending=False,
            limit=limit + 1,
            after=after,
            **field_eq,
        )
        page, after_page = _cut_page(rows, limit)
        return self._hydrate_all(ClaimRead, page), after_page

    def claim_read_draws(self, scope_id: str) -> list[tuple[str, str, str]]:
        """When each claim read in the scope was drawn and over what: ``(id, created_at, population digest)``, read
        without the claims, the answers or the repeats it holds."""
        rows = self._store.by_doc_type("claim_read", scope_id, exclude=("items", "answers", "repeats", "report"))
        return [
            (str(row["id"]), str(row.get("created_at")), str((row.get("draw") or {}).get("population_digest")))
            for row in rows
        ]

    # =========================================================================
    # EvalSchedule — a stored, versioned launch a host's trigger re-runs — and its slots' records
    # =========================================================================

    def save_schedule(self, schedule: EvalSchedule, *, if_match: str | None = None, create_only: bool = False) -> None:
        """Persist a schedule in the scope it names.

        :param schedule: The schedule.
        :param if_match: The etag it was loaded with: the write lands only if nothing wrote since. None for none.
        :param create_only: Land only if nothing is stored under its id: a schedule's name is declared once.
        :raises ConflictError: It moved since it was loaded, or (``create_only``) one is already stored.
        :raises StorageError: Any other write failure.
        """
        self._save(schedule.to_dict(), if_match=if_match, create_only=create_only)

    def load_schedule_with_etag(self, schedule_id: str, scope_id: str) -> tuple[EvalSchedule | None, str | None]:
        """Load a schedule plus the token a conditional write of it must present (:meth:`save_schedule`).

        :param schedule_id: Its id.
        :param scope_id: The scope it lives in.
        :return: ``(schedule, etag)``, or ``(None, None)`` when no schedule resolves there.
        """
        data, etag = self._store.get_with_etag(schedule_id, scope_id)
        data = self._of_type(EvalSchedule, data)
        if data is None:
            return None, None
        return self._hydrate(EvalSchedule, data), etag

    def query_schedules(self, scope_id: str) -> list[EvalSchedule]:
        """Every schedule in a scope, oldest first.

        :param scope_id: The scope to read.
        :return: The schedules.
        """
        items = self._store.by_doc_type("eval_schedule", scope_id, order_by="created_at", descending=False)
        return self._hydrate_all(EvalSchedule, items)

    def save_schedule_fire(
        self, fire: EvalScheduleFire, *, if_match: str | None = None, create_only: bool = False
    ) -> None:
        """Persist a schedule slot's record: create-only when a tick decides the slot, conditionally after.

        :param fire: The record.
        :param if_match: The etag it was loaded with. None for none.
        :param create_only: Land only if nothing is stored under its id: of several ticks deciding one slot, one lands.
        :raises ConflictError: It moved since it was loaded, or (``create_only``) the slot is already decided.
        :raises StorageError: Any other write failure.
        """
        self._save(fire.to_dict(), if_match=if_match, create_only=create_only)

    def load_schedule_fire_with_etag(self, fire_id: str, scope_id: str) -> tuple[EvalScheduleFire | None, str | None]:
        """Load a slot's record plus the token a conditional write of it must present.

        :param fire_id: Its id.
        :param scope_id: The scope it lives in.
        :return: ``(record, etag)``, or ``(None, None)`` when no slot record resolves there.
        """
        data, etag = self._store.get_with_etag(fire_id, scope_id)
        data = self._of_type(EvalScheduleFire, data)
        if data is None:
            return None, None
        return self._hydrate(EvalScheduleFire, data), etag

    def query_schedule_fires(
        self,
        scope_id: str,
        *,
        schedule_id: str | None = None,
        states: Sequence[str] | None = None,
        day: str | None = None,
        latest: int | None = None,
    ) -> list[EvalScheduleFire]:
        """A scope's slot records, newest due first, narrowed by schedule, state and the UTC day they were decided on.

        :param scope_id: The scope to read.
        :param schedule_id: Only this schedule's.
        :param states: Only records in one of these states (``claimed``, ``launched``, ``settled``).
        :param day: Only records decided on this UTC date (``YYYY-MM-DD``).
        :param latest: At most this many, the latest due first.
        :return: The records.
        """
        field_eq: dict[str, Any] = {}
        if schedule_id is not None:
            field_eq["schedule_id"] = schedule_id
        if day is not None:
            field_eq["day"] = day
        field_in = {"state": list(states)} if states is not None else None
        items = self._store.by_doc_type(
            "eval_schedule_fire",
            scope_id,
            order_by="due_at",
            descending=True,
            limit=latest,
            field_in=field_in,
            **field_eq,
        )
        return self._hydrate_all(EvalScheduleFire, items)

    # =========================================================================
    # CalibrationRating
    # =========================================================================

    def save_calibration_rating(self, rating: CalibrationRating) -> None:
        """Persist a rating in the scope it names, replacing that rater's earlier rating of the same thing.

        The replacement is the id's doing, not this method's: a rating's id is derived from its
        result, dimension, rater and kind of rater, so the upsert lands on the earlier rating's row — and a
        person and an agent of one name rating the same thing are two rows.
        """
        self._save(rating.to_dict())

    def query_calibration_ratings(
        self,
        scope_id: str,
        *,
        run_id: str | None = None,
        run_ids: Sequence[str] | None = None,
        result_id: str | None = None,
        label_key: LabelKey | None = None,
    ) -> list[CalibrationRating]:
        """Ratings in a scope, oldest first, optionally narrowed by run (or several), by result and by what was read.

        Unlimited, like every agreement input: a paged read would compute agreement over the first
        page and report it as the dimension's.

        :param scope_id: The scope to read.
        :param run_id: Optional equality filter on the rated result's run.
        :param run_ids: Optional filter on the rated result's run being any of these, in one read however many: the
            ratings of a campaign's runs. Empty matches nothing and asks the store nothing. Never with ``run_id``.
        :param result_id: Optional equality filter on the rated result.
        :param label_key: Optional filter on the output and criterion the rating was given on (#628): every
            label of a byte-identical judged output on the same criterion, whichever result it was given
            on — the read a frozen judge case makes (build the key with
            :func:`~threetears.evals.schema.models.label_key_of`). A rating with no key never matches.
        :return: The matching ratings, ordered by when they were rated.
        :raises ValueError: Both ``run_id`` and ``run_ids`` were given.
        """
        if run_id is not None and run_ids is not None:
            raise ValueError("query_calibration_ratings narrows by run_id or by run_ids, never both")
        if run_ids is not None and not run_ids:
            return []
        field_eq: dict[str, Any] = {}
        if run_id is not None:
            field_eq["run_id"] = run_id
        if result_id is not None:
            field_eq["result_id"] = result_id
        if label_key is not None:
            field_eq["output_fingerprint"] = label_key.output_fingerprint
            field_eq["criterion_fingerprint"] = label_key.criterion_fingerprint
        items = self._store.by_doc_type(
            "calibration_rating",
            scope_id,
            order_by="rated_at",
            descending=False,
            field_in=None if run_ids is None else {"run_id": list(run_ids)},
            **field_eq,
        )
        return self._hydrate_all(CalibrationRating, items)

    # =========================================================================
    # UnitRating — a rater's score of a unit dimension's verdict on one unit (durable v17.19)
    # =========================================================================

    def save_unit_rating(self, rating: UnitRating) -> None:
        """Persist a unit's rating in the scope it names, replacing that rater's earlier rating of the same unit on the
        same dimension of the same result, as :meth:`save_calibration_rating` replaces one of a whole result.

        :param rating: The rating.
        :raises StorageError: The write failed.
        """
        self._save(rating.to_dict())

    def query_unit_ratings(self, scope_id: str, /, *, result_id: str | None = None) -> list[UnitRating]:
        """The unit ratings in a scope, oldest first, optionally of one result. No read of calibration ratings returns
        one, and this returns no calibration rating.

        :param scope_id: The scope to read.
        :param result_id: Optional equality filter on the rated result.
        :return: The matching ratings, ordered by when they were rated.
        """
        field_eq: dict[str, Any] = {} if result_id is None else {"result_id": result_id}
        items = self._store.by_doc_type("unit_rating", scope_id, order_by="rated_at", descending=False, **field_eq)
        return self._hydrate_all(UnitRating, items)

    # =========================================================================
    # EvalJudgeProfile — a judge's measured reliability, for other campaigns to read (#628)
    # =========================================================================

    def save_judge_profile(self, profile: EvalJudgeProfile) -> None:
        """Persist a profile in the scope it names, replacing the stored profile of the same judge and criterion.

        The replacement is the id's doing: a profile's id derives from its judge and criterion, so the upsert lands
        on the earlier profile's row.
        """
        self._save(profile.to_dict())

    def load_judge_profile(self, profile_id: str, scope_id: str) -> EvalJudgeProfile | None:
        """Load a profile by id within a scope."""
        return self._load(EvalJudgeProfile, profile_id, scope_id)

    def query_judge_profiles(self, scope_id: str, *, rubric_dim: str | None = None) -> list[EvalJudgeProfile]:
        """Every profile in a scope, oldest recording first, optionally of one dim.

        Unlimited: the bundle looks a judge's profile up among them, and a paged read would miss one.

        :param scope_id: The scope to read.
        :param rubric_dim: Optional equality filter on the criterion's dim.
        :return: The matching profiles, ordered by when they were recorded.
        """
        field_eq: dict[str, Any] = {}
        if rubric_dim is not None:
            field_eq["rubric_dim"] = rubric_dim
        items = self._store.by_doc_type(
            "eval_judge_profile", scope_id, order_by="recorded_at", descending=False, **field_eq
        )
        return self._hydrate_all(EvalJudgeProfile, items)

    # =========================================================================
    # OutOfRunSpend — the ledger of calls made outside any run
    # =========================================================================

    def save_out_of_run_spend(self, spend: OutOfRunSpend) -> None:
        """Persist one out-of-run call's ledger row in the scope it names. Rows are written once, never rewritten."""
        self._save(spend.to_dict())

    def query_out_of_run_spend(
        self,
        scope_id: str,
        *,
        purpose: KnownOutOfRunPurpose | None = None,
        launch_group_id: str | None = None,
        template_id: str | None = None,
    ) -> list[OutOfRunSpend]:
        """The out-of-run calls ledgered in a scope, oldest first, optionally narrowed.

        Unlimited: a paged read summed into a spend total would report the first page as the whole.

        :param scope_id: The scope to read.
        :param purpose: Only calls made for this purpose.
        :param launch_group_id: Only the calls a launch's case generation made; its runs carry the same id.
        :param template_id: Only calls made for this template.
        :return: The matching rows, ordered by when they were written.
        """
        field_eq: dict[str, Any] = {}
        if purpose is not None:
            field_eq["purpose"] = purpose
        if launch_group_id is not None:
            field_eq["launch_group_id"] = launch_group_id
        if template_id is not None:
            field_eq["template_id"] = template_id
        items = self._store.by_doc_type(
            "eval_out_of_run_spend", scope_id, order_by="created_at", descending=False, **field_eq
        )
        return self._hydrate_all(OutOfRunSpend, items)

    # =========================================================================
    # EvalTestCase
    # =========================================================================

    def save_test_case(self, test_case: EvalTestCase, *, if_match: str | None = None) -> None:
        """Persist a test case; with ``if_match`` (from :meth:`load_test_case_with_etag`), only if nothing else wrote
        it since it was read, else :class:`ConflictError`."""
        self._save(test_case.to_dict(), if_match=if_match)

    def load_test_case(self, test_case_id: str, scope_id: str) -> EvalTestCase | None:
        """Load a test case by id + scope."""
        return self._load(EvalTestCase, test_case_id, scope_id)

    def load_test_case_with_etag(self, test_case_id: str, scope_id: str) -> tuple[EvalTestCase | None, str | None]:
        """Load a test case plus the token a conditional write of it must present (:meth:`save_test_case`)."""
        data, etag = self._store.get_with_etag(test_case_id, scope_id)
        data = self._of_type(EvalTestCase, data)
        if data is None:
            return None, None
        return self._hydrate(EvalTestCase, data), etag

    def query_test_cases(
        self,
        scope_id: str,
        *,
        template_id: str | None = None,
    ) -> list[EvalTestCase]:
        """Return test cases in a scope, optionally filtered by template."""
        field_eq: dict[str, Any] = {}
        if template_id:
            field_eq["template_id"] = template_id
        items = self._store.by_doc_type("eval_test_case", scope_id, **field_eq)
        return self._hydrate_all(EvalTestCase, items)

    def load_test_cases_by_ids(
        self,
        test_case_ids: list[str],
        scope_id: str,
    ) -> list[EvalTestCase]:
        """Load specific test cases by id list.

        Silently skips missing ids — a batch read of ids that may or may not be
        there, not an assertion that they are. One store call for the whole list;
        whether that costs one round trip is the adapter's business.
        """
        items = self._store.get_many("eval_test_case", test_case_ids, scope_id)
        return self._hydrate_all(EvalTestCase, items)

    def load_case_strata(self, test_case_ids: Sequence[str], scope_id: str, /) -> list[EvalCaseStratum]:
        """Load the id, stratum and given name of the named test cases, in one batch read.

        The store reduces each case to those three fields before it is shipped, so a reader of a
        campaign's strata pays for two short strings a case rather than the host's whole stimulus.
        Absent ids are skipped, as :meth:`load_test_cases_by_ids` skips them.

        :param test_case_ids: The cases to read. Empty asks the store nothing.
        :param scope_id: The scope they live in.
        :return: One entry per case that resolved.
        """
        if not test_case_ids:
            return []
        items = self._store.get_many(
            "eval_test_case", list(test_case_ids), scope_id, keep=list(EvalCaseStratum.model_fields)
        )
        return self._hydrate_all(EvalCaseStratum, items)

    def delete_test_case(self, test_case_id: str, scope_id: str) -> bool:
        """Delete a test case by id + scope."""
        return self._store.delete(test_case_id, scope_id)

    # =========================================================================
    # EvalRun
    # =========================================================================

    def save_eval_run(self, run: EvalRun, *, if_match: str | None = None) -> None:
        """Persist an eval run.

        When ``if_match`` is provided the write uses optimistic concurrency:
        the upsert succeeds only if the document's ``_etag`` still matches, and a
        lost race raises :class:`ConflictError` (see :meth:`_save`).

        :raises ValueError: ``run`` came from a listing that left payload paths out
            (:attr:`EvalRun.elided_payload_paths`). Writing it back would delete them from the
            stored run for good; save a run read whole with :meth:`load_eval_run`.
        """
        if run.elided_payload_paths:
            raise ValueError(
                f"eval run {run.id} was read by a listing that left {sorted(run.elided_payload_paths)} out of "
                "its host_payload; saving it would delete them — load the run whole before writing it"
            )
        self._save(run.to_dict(), if_match=if_match)

    def load_eval_run(self, run_id: str, scope_id: str) -> EvalRun | None:
        """Load an eval run by id + scope; ``None`` when the id names no run there (:meth:`_of_type`).

        :raises UnreadableRunError: The stored run does not validate under this build's model, or writing it lost did
            not.
        """
        data = self._of_type(EvalRun, self._store.get(run_id, scope_id))
        if data is None:
            return None
        (run,) = self._hydrate_runs([data], frozenset(), scope_id)
        return run

    def load_eval_run_with_etag(
        self,
        run_id: str,
        scope_id: str,
    ) -> tuple[EvalRun | None, str | None]:
        """Load an eval run plus the token a conditional write must present.

        A separate store call from :meth:`load_eval_run` because the port strips
        the token off an ordinary read along with the rest of the storage stamp —
        the models reject it — so a caller that intends a read-modify-write has
        to say so.
        """
        data, etag = self._store.get_with_etag(run_id, scope_id)
        data = self._of_type(EvalRun, data)
        if data is None:
            return None, None
        return self._hydrate(EvalRun, data), etag

    def query_eval_runs(
        self,
        scope_id: str,
        status: EvalRunStatus | None = None,
        *,
        elide_payload: frozenset[str] = frozenset(),
    ) -> list[EvalRun]:
        """Return eval runs in a scope, optionally filtered by status.

        :param scope_id: The scope whose runs to read.
        :param status: Only runs with this status; ``None`` reads every run.
        :param elide_payload: Paths relative to ``host_payload`` the store leaves out of every
            returned run — the host's declared listing elisions. Each returned run records
            them (:attr:`EvalRun.elided_payload_paths`), so a reader that needs one refuses
            instead of mistaking its absence for "never recorded".
        :return: The matching runs.
        :raises UnreadableRunError: A matched row does not validate under this build's model, or writing a run lost
            did not: the listing refuses rather than answer without it, naming every such row it matched.
            :meth:`query_eval_runs_isolating` leaves them out and names them instead.
        """
        runs = self._hydrate_runs(self._run_rows(scope_id, status, elide_payload), elide_payload, scope_id)
        return [run for run in runs if not status or run.status == status]

    def query_eval_runs_isolating(
        self,
        scope_id: str,
        status: EvalRunStatus | None = None,
        *,
        elide_payload: frozenset[str] = frozenset(),
    ) -> RunsRead:
        """:meth:`query_eval_runs`, leaving out each matched row this build's model refuses and naming it instead.

        For an inventory, whose reader is better served by every run that reads and a count of the rest than by no
        answer: ``runs_list``, the listing an operator opens to find a run. Every reader whose answer would be wrong
        without a run it matched — a comparison, a campaign's members, a cost — reads through
        :meth:`query_eval_runs`, which refuses instead. A row is refused by the isolating read the boot reclaim and
        :meth:`scan_eval_runs` go through (:meth:`_hydrate_isolating`), so the rows left out are ones
        ``runs_unreadable`` names.

        :param scope_id: The scope whose runs to read.
        :param status: As :meth:`query_eval_runs` takes it. A refused row is named when its stored status is the one
            asked for, or for any status when none is.
        :param elide_payload: As :meth:`query_eval_runs` takes it.
        :return: The runs that read, settled, and each matched row that did not.
        :raises UnreadableRunError: A run read, but writing it lost was refused by a model.
        """
        read, refused = self._hydrate_isolating(EvalRun, self._run_rows(scope_id, status, elide_payload))
        runs = self._settled_runs(read, elide_payload, scope_id)
        return RunsRead(
            runs=[run for run in runs if not status or run.status == status],
            unreadable=[row for row in refused if not status or row.status == status],
        )

    def query_eval_runs_page(
        self,
        scope_id: str,
        status: EvalRunStatus | None = None,
        *,
        limit: int,
        after: tuple[Any, str] | None = None,
        include_archived: bool = False,
        template_id: str | None = None,
        elide_payload: frozenset[str] = frozenset(),
    ) -> RunsPage:
        """One page of :meth:`query_eval_runs_isolating`: newest first by ``(created_at, id)``, the status in the read.

        The page is read through :func:`~threetears.evals.schema.store_port.page_by_doc_type`, so a store that
        declares ``after`` pages in its backend and one written before it is read whole and paged here. The status
        asked for is a predicate of the read: one status is matched by equality (an index on the field serves it), and
        the ``cancelled`` listing, which a lapsed ``pending`` or ``running`` run joins as it is settled, by membership
        over the three. The archive filter is a predicate of the read too, so archived runs never take a page's
        room: a run stored without ``archived``, or with it null, is not archived, as its model reads it. The page is
        then read and settled as :meth:`query_eval_runs_isolating` reads it, and a run whose settled status is not the
        one asked for leaves the page, which is why a page can hold fewer runs than ``rows``. One row past the page is
        asked for, so ``after`` is ``None`` exactly when no row remains.

        :param scope_id: The scope whose runs to read.
        :param status: As :meth:`query_eval_runs_isolating` takes it.
        :param limit: The page's size in stored rows, at least 1.
        :param after: Where the page starts: the ``after`` of the page before, or ``None`` for the first.
        :param include_archived: Read archived runs too. By default the read leaves them out, unreadable rows
            included, since the stored flag is matched by the store, not read by the model.
        :param template_id: Only the runs launched from this template, a predicate of the read. ``None`` for every run.
        :param elide_payload: As :meth:`query_eval_runs` takes it.
        :return: The page.
        :raises UnreadableRunError: A run read, but writing it lost was refused by a model.
        """
        field_eq: dict[str, Any] = {}
        field_in: dict[str, list[Any]] = dict(_archived_predicate(None if include_archived else False) or {})
        if template_id is not None:
            field_eq["template_id"] = template_id
        if status:
            asked = sorted({status} | (NON_TERMINAL_RUN_STATUSES if status == RUN_LOST_STATUS else set()))
            if len(asked) == 1:
                field_eq["status"] = asked[0]
            else:
                field_in["status"] = list(asked)
        rows = page_by_doc_type(
            self._store,
            "eval_run",
            scope_id,
            order_by="created_at",
            limit=limit + 1,
            after=after,
            exclude=_payload_exclusions(elide_payload) if elide_payload else (),
            field_in=field_in or None,
            **field_eq,
        )
        page, after_page = _cut_page(rows, limit)
        read, refused = self._hydrate_isolating(EvalRun, page)
        runs = self._settled_runs(read, elide_payload, scope_id)
        return RunsPage(
            runs=[run for run in runs if not status or run.status == status],
            unreadable=[row for row in refused if not status or row.status == status],
            rows=len(page),
            after=after_page,
        )

    def query_eval_runs_in_status(self, scope_id: str, statuses: Iterable[EvalRunStatus], /) -> RunsRead:
        """The scope's runs whose status is any of ``statuses``, in one read, leaving out each row the model refuses
        and naming it instead (as :meth:`query_eval_runs_isolating` does).

        Settled as every read settles a run, so the status matched is the settled one: when ``statuses`` holds
        ``cancelled``, a run still stored ``pending`` or ``running`` whose lease has lapsed is read too, written lost
        (``cancelled``), and matched. The rows are matched by the store's ``field_in``, which every backend answers.

        :param scope_id: The scope whose runs to read.
        :param statuses: The statuses to match.
        :return: The matching runs that read, settled, and each matched row that did not.
        :raises UnreadableRunError: A run read, but writing it lost was refused by a model.
        """
        wanted: set[str] = set(statuses)
        asked = wanted | (NON_TERMINAL_RUN_STATUSES if RUN_LOST_STATUS in wanted else set())
        rows = self._store.by_doc_type("eval_run", scope_id, field_in={"status": sorted(asked)}) if asked else []
        read, refused = self._hydrate_isolating(EvalRun, rows)
        runs = self._settled_runs(read, frozenset(), scope_id)
        return RunsRead(
            runs=[run for run in runs if run.status in wanted],
            unreadable=[row for row in refused if row.status in wanted],
        )

    def _run_rows(self, scope_id: str, status: str | None, elide_payload: frozenset[str]) -> list[dict[str, Any]]:
        """The stored run rows a listing by ``status`` matches, before they are read (:meth:`query_eval_runs`)."""
        field_eq: dict[str, Any] = {}
        if elide_payload:
            # Only when there is something to drop: a store written to the port before ``exclude``
            # would read it as an equality predicate and return no runs at all.
            field_eq["exclude"] = _payload_exclusions(elide_payload)
        if not status:
            return self._store.by_doc_type("eval_run", scope_id, **field_eq)
        # A run is settled as it is read, so the status asked for is the settled one: a lapsed ``running`` run reads
        # ``cancelled`` and leaves a ``running`` listing, and a ``cancelled`` listing reads the lapsed ones too.
        asked = {status} | (NON_TERMINAL_RUN_STATUSES if status == RUN_LOST_STATUS else set())
        return [
            item
            for asked_for in sorted(asked)
            for item in self._store.by_doc_type("eval_run", scope_id, status=asked_for, **field_eq)
        ]

    def load_eval_runs(
        self,
        run_ids: Sequence[str],
        scope_id: str,
        /,
        *,
        elide_payload: frozenset[str] = frozenset(),
    ) -> list[EvalRun]:
        """Load the runs named by ``run_ids`` within one scope, in one batch read.

        For a reader that needs many named runs but not every run's whole payload — a campaign's
        members, or one run whose scalars are all a surface renders. Absent ids are skipped, as a
        miss is for :meth:`load_eval_run`; the order is the store's, not ``run_ids``'.

        :param run_ids: The runs to load. Empty asks the store nothing.
        :param scope_id: The scope they live in.
        :param elide_payload: Paths relative to ``host_payload`` the store leaves out of every returned
            run, with the meaning :meth:`query_eval_runs` gives them: each returned run records
            them, and a reader that needs one refuses.
        :return: The runs that resolved.
        :raises UnreadableRunError: A resolved row does not validate under this build's model, or writing a run lost
            did not.
        """
        exclude = _payload_exclusions(elide_payload) if elide_payload else ()
        items = self._store.get_many("eval_run", list(run_ids), scope_id, exclude=exclude)
        return self._hydrate_runs(items, elide_payload, scope_id)

    def launch_group_run_ids(self, launch_group_id: str, scope_id: str, /) -> list[str]:
        """The ids of the runs one launch started together (``EvalRun.launch_group_id``), in no order.

        Read off the stored rows without reading them as runs: a caller asking how many arms shared a launch needs
        their ids alone.

        :param launch_group_id: The launch's group.
        :param scope_id: The scope its runs live in.
        :return: The runs' ids.
        """
        return [
            str(item["id"]) for item in self._store.by_doc_type("eval_run", scope_id, launch_group_id=launch_group_id)
        ]

    def load_eval_run_stamps(self, run_ids: Sequence[str], scope_id: str, /) -> list[EvalRunStamp]:
        """Load the id, archived flag and start time of the named runs, in one batch read.

        The store reduces each document to those three fields before it is shipped, so a reader
        of a many-run cohort's shape pays for three scalars a run rather than the run. Absent ids
        are skipped.

        :param run_ids: The runs to read. Empty asks the store nothing.
        :param scope_id: The scope they live in.
        :return: One stamp per run that resolved.
        """
        items = self._store.get_many("eval_run", list(run_ids), scope_id, keep=list(EvalRunStamp.model_fields))
        return self._hydrate_all(EvalRunStamp, items)

    def set_eval_run_archived(self, run_id: str, scope_id: str, /, *, archived: bool) -> bool:
        """Write a run's ``archived`` flag in place, without reading or re-sending the rest of it.

        The run document is mostly the host's frozen payload, and a whole-document rewrite to flip
        one flag reads all of it into this process and sends all of it back. This sets the one
        field; the new etag it mints refuses a conditional writer still holding the old one, which
        re-reads and keeps the flag. A writer that saves the run with no ``if_match`` is not
        refused, and can put the old flag back.

        :param run_id: The run to curate.
        :param scope_id: The scope it lives in.
        :param archived: The flag's new value.
        :return: ``True`` when the run was written; ``False`` when there is no such run.
        :raises StorageError: The write failed.
        """
        try:
            return self._store.merge_fields(run_id, scope_id, {"archived": archived})
        # prawduct:ok-broad-except — DB write boundary; re-raised as a typed eval error
        except Exception as e:
            log.error("Failed to set archived on eval run %s (scope %s) — %s", run_id, scope_id, e)
            raise StorageError(f"failed to write eval_run '{run_id}': {e}") from e

    def clear_eval_run_results_priced(self, run_id: str, scope_id: str, /) -> bool:
        """Leave unrecorded, in place, whether a run's results are priced (``EvalRun.results_priced``).

        For a caller about to change which results the run holds: unrecorded, a launch pricer counts them instead of
        trusting what the run said of others. The one field is written, as :meth:`set_eval_run_archived` writes its own.

        :param run_id: The run whose results are about to change.
        :param scope_id: The scope it lives in.
        :return: ``True`` when the run was written; ``False`` when there is no such run.
        :raises StorageError: The write failed.
        """
        try:
            return self._store.merge_fields(run_id, scope_id, {"results_priced": None})
        # prawduct:ok-broad-except — DB write boundary; re-raised as a typed eval error
        except Exception as e:
            log.error("Failed to clear results_priced on eval run %s (scope %s) — %s", run_id, scope_id, e)
            raise StorageError(f"failed to write eval_run '{run_id}': {e}") from e

    def _hydrate_runs(self, items: list[dict[str, Any]], elide_payload: frozenset[str], scope_id: str) -> list[EvalRun]:
        """Hydrate and settle stored runs, marking each with the payload paths the read left out.

        Every run read that cannot leave a run out goes through here, so a row this build's model refuses is
        refused as an engine refusal naming every such row it met, never as the model's own error for the first.
        """
        read, refused = self._hydrate_isolating(EvalRun, items)
        if refused:
            raise UnreadableRunError.of_rows(scope_id, refused) from refused[0].refused
        return self._settled_runs(read, elide_payload, scope_id)

    def _settled_runs(self, runs: list[EvalRun], elide_payload: frozenset[str], scope_id: str) -> list[EvalRun]:
        """Runs that read, settled (:meth:`_settled`) and marked with the payload paths the read left out."""
        try:
            settled = self._settled(EvalRun, runs)
        except ValidationError as refused:
            raise UnreadableRunError.of_settling(scope_id, refused) from refused
        if elide_payload:
            for run in settled:
                run.note_elided_payload(elide_payload)
        return settled

    @staticmethod
    def _hydrate_isolating[M: EvalBaseModel](
        model_cls: type[M], rows: Iterable[dict[str, Any]]
    ) -> tuple[list[M], list[RefusedRow]]:
        """Reconstruct each row (see :meth:`_hydrate`), keeping a row the model refuses as a :class:`RefusedRow`.

        The one definition of a row this build cannot read, for the reads that must survive one: what the boot
        reclaim's scan counts (:meth:`query_non_terminal_eval_runs`) and what an operator's scan names
        (:meth:`scan_eval_runs`) are the same rows because both go through here. Only the model's refusal is
        kept per row; anything else raises for the list, since it is not a fact about that row.
        """
        read: list[M] = []
        refused: list[RefusedRow] = []
        for row in rows:
            try:
                read.append(EvalStorage._hydrate(model_cls, row))
            except ValidationError as why:
                row_id, status, lease = row.get("id"), row.get("status"), row.get("lease")
                expires_at = lease.get("expires_at") if isinstance(lease, dict) else None
                refused.append(
                    RefusedRow(
                        row_id=row_id if isinstance(row_id, str) else None,
                        status=status if isinstance(status, str) else None,
                        refused=why,
                        lease_expires_at=expires_at if isinstance(expires_at, str) else None,
                        lease_stated=lease is not None,
                    )
                )
        return read, refused

    def scan_eval_runs(self, scope_id: str, *, elide_payload: frozenset[str] = frozenset()) -> EvalRunScan:
        """Read every run in one scope, whatever its status, counting what reads and naming each row that does not.

        The operator's question the boot reclaim cannot answer: which stored runs has this build's model stopped
        reading, and why. A row is refused exactly as the reclaim's scan refuses one, by the same isolating read,
        so every row that scan counts unreadable (one stored ``pending`` or ``running``) is named here, beside the
        terminal ones it never reads. Nothing is settled or written: a run read here is counted, not returned.

        :param scope_id: The scope whose runs to read.
        :param elide_payload: Paths relative to ``host_payload`` the store leaves out of every row, with the meaning
            :meth:`query_eval_runs` gives them. The payload is opaque to the model, so leaving part of it out
            never changes whether a row reads; it only keeps a scan of a large scope from holding every run's
            heavy payload at once.
        :return: How many rows read, and each refused row with why.
        :raises StorageError: The store failed to answer — never an empty scan.
        """
        store = self._store
        field_eq: dict[str, Any] = {"exclude": _payload_exclusions(elide_payload)} if elide_payload else {}
        try:
            items = store.by_doc_type("eval_run", scope_id, **field_eq)
        # prawduct:ok-broad-except — DB read boundary; re-raised as a typed eval error
        except Exception as e:
            raise StorageError(f"failed to read the eval runs of scope {scope_id!r}: {e}") from e
        read, refused = self._hydrate_isolating(EvalRun, items)
        return EvalRunScan(readable=len(read), unreadable=refused)

    def scan_eval_run(self, run_id: str, scope_id: str) -> EvalRunScan:
        """Read one run by id without letting the model's refusal raise: whether it reads, or why not, or that it is
        absent.

        :meth:`scan_eval_runs` for one id, through the same isolating read, so a run named here as refused is one
        ``runs_unreadable`` names. For a surface that must act on a run this build cannot read — its delete — where
        :meth:`load_eval_run` refuses. Nothing is settled or written.

        :param run_id: The run.
        :param scope_id: The scope it lives in.
        :return: ``readable`` 1 when it reads; one ``unreadable`` row, with why, when the model refuses it; neither when
            no run of that id is stored there.
        """
        data = self._of_type(EvalRun, self._store.get(run_id, scope_id))
        if data is None:
            return EvalRunScan(readable=0, unreadable=[])
        read, refused = self._hydrate_isolating(EvalRun, [data])
        return EvalRunScan(readable=len(read), unreadable=refused)

    def query_non_terminal_eval_runs(self, scope_id: str) -> NonTerminalRunScan:
        """Return every ``pending``/``running`` run in one scope.

        The process-restart reclaim's read. It is scoped like every other read: the reclaim
        is told by its host which scopes to sweep and asks each in turn, rather than relying
        on one backend's notion of "every scope this connection can see". It reads one status
        at a time, because ``by_doc_type`` takes equality predicates and has no disjunction.

        **Isolates a refused row — one of the few reads on this class that survive a document
        it cannot reconstruct, beside :meth:`scan_eval_runs`, which names what this one counts
        through the same isolating read (:meth:`_hydrate_isolating`).** The row is not read
        leniently: it is left out, reported, and stays as stored. (:func:`~threetears.evals.run.run_document.update_eval_run` survives a
        different thing: a read *fault*, where the document never arrived at all.)
        Every other query here hydrates through :meth:`_hydrate_all`, where one
        unreconstructable row raises for the whole list — which is correct for
        them: a listing that
        silently omits rows is a worse answer than no answer. This read is the
        exception because of who calls it. Its caller is the boot-path reclaim,
        and the process must come up far enough to serve the admin surface that
        repairs the corpus; a run left unreadable by a deliberate model change
        would otherwise stop the web process binding at all, which trades one
        stranded run for no way to reach any of them. The rows are not dropped
        silently: each is logged at ERROR with its id, and the count rides back
        on :class:`NonTerminalRunScan` so the sweep's report can disclose it, while
        :meth:`scan_eval_runs` names each one with why for an operator who asks.
        """
        runs: list[EvalRun] = []
        unreadable = 0
        for status in sorted(NON_TERMINAL_RUN_STATUSES):
            read, refused = self._hydrate_isolating(
                EvalRun, self._store.by_doc_type("eval_run", scope_id, status=status)
            )
            runs.extend(read)
            for row in refused:
                unreadable += 1
                log.error(
                    "Non-terminal eval run %s (scope=%s status=%s) cannot be read under the current "
                    "model and will NOT be reclaimed. It stays stamped %s until its document "
                    "is dropped or the model can read it again. runs_unreadable names it with why; run_delete removes it.",
                    row.row_id or "<no id on the row>",
                    scope_id,
                    status,
                    status,
                )
        return NonTerminalRunScan(runs=runs, unreadable=unreadable)

    def delete_eval_run(self, run_id: str, scope_id: str) -> bool:
        """Delete an eval run by id + scope."""
        return self._store.delete(run_id, scope_id)

    # =========================================================================
    # EvalResult
    # =========================================================================

    def save_eval_result(self, result: EvalResult, trace: EvalTrace | None = None) -> None:
        """Persist an eval result, and its trace payload as a sibling document: an upsert by id.

        For a host recording a witnessed cell, a fixture, and any other write that is not a run's own cell, which
        :meth:`save_run_cell` writes. The trace is written first, then the result, and ``has_trace`` records that the
        cell produced one. Writing the result first would leave a window where a reader sees ``has_trace=True`` and no
        document to fetch, so the payload is written first. Recording the same result id again replaces both documents.

        A failed trace write does not fail the result (:meth:`save_run_cell` says why).

        A result whose claim criteria were tallied rests those readings on the grades its trace holds, so when its trace
        is not written each tallied criterion is written lost instead (``trace_lost``): no reading rests on a grade
        that is not stored.

        :param result: The result to persist. Never mutated — the marker is applied to a copy.
        :param trace: The sibling payload, or ``None`` for a cell that produced none; an entirely empty trace writes no
            document.
        :raises StorageError: The RESULT was not persisted. A trace-write failure is logged and reads as ``missing``
            through ``has_trace``, not raised.
        """
        document = self._marked(result, trace)
        if trace is not None and document["has_trace"] and not self._save_trace(result, trace):
            document = self._marked(_claims_held_back(result, "trace_lost"), trace)
        self._save(document)

    def save_run_cell(self, result: EvalResult, trace: EvalTrace | None = None) -> None:
        """Persist a run's own cell, fenced by the run's lease, and its trace payload as a sibling document.

        **A run's own cell is written once per holding of the run.** Its id is derived from the cell
        (:func:`~threetears.evals.schema.models.cell_result_id`), so the cell has one row, and the row is written by
        this rule rather than over whatever is stored:

        - refused, with nothing written, when the run's record was written lost, or is held at a later lease epoch
          than the one the result was written under (``EvalResult.lease_epoch``): that holding of the run is over,
          and a cell finishing after it — the cancelled cells a shutdown or a fence unwinds included — is not the
          run's;
        - created when no row is stored for the cell (create-only, so two writers racing it cannot both land);
        - replacing the stored row only when that row was written at a lower epoch, conditionally on the row as
          read, so a later holding of the run writes over an earlier one's cell and never the reverse;
        - refused otherwise: the cell's row is another writer's at the same epoch or a later one.

        The result lands first and its trace after it, so a refused result writes no trace either, and a trace never
        replaces the payload of a row its result did not replace. Between the two writes the row reads as a cell
        whose trace is ``missing``, the same reading a failed trace write leaves.

        **A failed trace write does not fail the result, and is not hidden either.**
        :func:`~threetears.evals.run.runner.execute_run` treats a raise here as a lost cell
        and counts it against the run's completeness, so failing the whole write
        because a debug payload did not persist would trade the measurement for the
        thing that exists to explain it. The result lands with ``has_trace=True`` all the
        same: the cell produced a trace, and a marker written ``False`` would read on every
        surface as a cell that produced none, with the failure in the log alone. A result
        whose marker says a trace was produced and no document backs it reads ``missing``
        (:func:`~threetears.evals.run.reads.get_result_trace`, ``result_get``) — the fault it is —
        and a later re-judge of it refuses, since the judge evidence it would resend was in
        the payload that did not land.

        **A cell whose claim criteria were tallied is written pending its trace first.** Its claim readings rest on
        the grades its trace holds, and the trace lands after the row, so the row is first written with each tallied
        criterion pending (``trace_pending``: not yet known), then rewritten, conditionally on the row as read at its
        lease epoch: with its tallies once the trace has landed, or lost (``trace_lost``) once the trace write is known
        to have failed. So no reading rests on a grade that is not stored, and none is recorded lost while its grade
        may be. A read or rewrite that fails, or a process that stops between the writes, leaves the claims pending,
        logged, and never fails the write. Every
        other reading of the row is the same in both writes.

        :param result: The result to persist. Never mutated — the marker is applied to
            a copy, so a caller holding this object cannot be surprised by it.
        :param trace: The sibling payload, or ``None`` for a cell that produced none.
            An entirely empty trace writes no document: there is nothing to
            fetch, and a row per empty payload is the row count this split
            exists to keep down.
        :raises JobFenced: The rule above refused the write; nothing was written.
        :raises StorageError: The RESULT was not persisted — a cell's row included, when every attempt lost its race.
            A trace-write failure is logged and reads as ``missing`` through ``has_trace``, not raised.
        """
        document = self._marked(result, trace)
        claimed = trace is not None and document["has_trace"] and bool(result.claim_tallies)
        self._write_cell_row(
            result, self._marked(_claims_held_back(result, "trace_pending"), trace) if claimed else document
        )
        if trace is None or not document["has_trace"]:
            return
        landed = self._save_trace(result, trace)
        if claimed:
            # The trace landed: the tallies it backs are restored. It is known not to have: they are lost.
            self._rewrite_claims(
                result, document if landed else self._marked(_claims_held_back(result, "trace_lost"), trace)
            )

    @staticmethod
    def _marked(result: EvalResult, trace: EvalTrace | None) -> dict[str, Any]:
        """A result as it is written: ``has_trace`` set to whether its cell produced a trace with anything in it.

        :param result: The result; not mutated.
        :param trace: Its trace, or ``None``.
        :return: The document to write.
        """
        produced = trace is not None and bool(
            trace.trace
            or trace.otel_trace
            or trace.judge_evidence is not None
            or trace.call_ledger is not None
            or trace.end_state is not None
            or trace.claim_evidence is not None
            or bool(trace.claim_grades)
        )
        return result.model_copy(update={"has_trace": produced}).to_dict()

    def _write_cell_row(self, result: EvalResult, document: dict[str, Any]) -> None:
        """Write a run cell's result row by :meth:`save_run_cell`'s rule.

        :raises JobFenced: The run's record was written lost or is held at a later epoch, or the cell's stored row was
            written at the result's epoch or a later one.
        :raises StorageError: Every attempt lost its race, or a write failed.
        """
        # The rule reads two fields of the run's record, so it reads them off the stored document rather than
        # validating the whole run on every cell: a large run's record is costly to hydrate, and a record this build's
        # model would refuse still says whether it was lost and at which epoch it is held.
        run = self._of_type(EvalRun, self._store.get(result.eval_run_id, result.scope_id)) or {}
        if run.get("lost") is not None:
            raise JobFenced(
                f"eval run '{result.eval_run_id}' was written lost; its cell (case {result.test_case_id}, model "
                f"{result.model}, k {result.k_iteration}) is not written"
            )
        lease = run.get("lease")
        held_at = int(lease.get("epoch", 0)) if isinstance(lease, dict) else None
        if held_at is not None and held_at > result.lease_epoch:
            raise JobFenced(
                f"eval run '{result.eval_run_id}' is held at lease epoch {held_at}; a cell written under epoch "
                f"{result.lease_epoch} (case {result.test_case_id}, model {result.model}, k {result.k_iteration}) "
                "is not written"
            )
        for _ in range(CELL_WRITE_ATTEMPTS):
            data, etag = self._store.get_with_etag(result.id, result.scope_id)
            stored = self._of_type(EvalResult, data)
            try:
                if stored is None:
                    self._save(document, create_only=True)
                    return
                stored_epoch = int(stored.get("lease_epoch", 0))
                if stored_epoch >= result.lease_epoch:
                    raise JobFenced(
                        f"eval result '{result.id}' (run {result.eval_run_id}, case {result.test_case_id}, model "
                        f"{result.model}, k {result.k_iteration}) is already stored under lease epoch {stored_epoch}; "
                        f"a writer at epoch {result.lease_epoch} does not replace it"
                    )
                self._save(document, if_match=etag)
                return
            except ConflictError:
                # NOSILENT: another writer reached the cell's row between the read and the write; re-read and decide
                # again from what it wrote. Exhausting the attempts raises below.
                continue
        raise StorageError(
            f"eval result '{result.id}' (run {result.eval_run_id}) kept changing while its cell was being written"
        )

    def _rewrite_claims(self, result: EvalResult, document: dict[str, Any]) -> None:
        """Rewrite a run cell's row, written with its claims pending its trace (``trace_pending``), once the trace
        write is decided: with its tallies when the trace landed, or with them lost (``trace_lost``) when it is known
        not to have.

        Conditional on the row as read here: one stored under another lease epoch, which only a later holding of
        the run writes, is left as it stands, and so is one that changed between the read and the rewrite. Every
        failure of the read or the rewrite is logged and leaves the claims pending, which the row itself records: not
        yet known, never a loss, since a trace that landed still holds every grade. It never fails the write: the
        row has landed.

        :param result: The result as the cell produced it, its tallies on it.
        :param document: The row to write, marked.
        """
        try:
            with _read_outage(f"eval result '{result.id}'"):
                data, etag = self._store.get_with_etag(result.id, result.scope_id)
            stored = self._of_type(EvalResult, data)
            if stored is None or int(stored.get("lease_epoch", 0)) != result.lease_epoch:
                return
            self._save(document, if_match=etag)
        except (ConflictError, StorageError) as unwritten:
            # NOSILENT: the row stands with its claim criteria pending their trace, which the result itself records.
            log.error(
                "eval_result %s (run %s, scope %s) keeps its claim criteria %s pending their trace (trace_pending): "
                "the row's rewrite once its trace write was decided did not land — %s",
                result.id,
                result.eval_run_id,
                result.scope_id,
                ", ".join(sorted(result.claim_tallies)),
                unwritten,
            )

    def _save_trace(self, result: EvalResult, trace: EvalTrace) -> bool:
        """Write a result's trace payload; a failure is logged, never raised (see :meth:`save_eval_result`).

        :return: Whether it was written.
        """
        try:
            self._save(trace.to_dict())
        except StorageError as unstored:
            # NOSILENT: the result is written with has_trace=True and no document backs it, which reads
            # ``missing`` on every surface and is refused by a re-judge — the fault it is, never "no trace".
            log.error(
                "eval_result %s (run %s, scope %s) is stored with has_trace=True and its trace was NOT: it reads "
                "missing on every surface — %s",
                result.id,
                result.eval_run_id,
                result.scope_id,
                unstored,
            )
            return False
        return True

    def load_eval_result(self, result_id: str, scope_id: str) -> EvalResult | None:
        """Load an eval result by id + scope. Never carries the trace — see :meth:`load_eval_trace`.

        ``None`` when the id names no result there, a run's or a trace's id among them (:meth:`_of_type`).
        """
        return self._load(EvalResult, result_id, scope_id)

    def load_eval_result_with_etag(self, result_id: str, scope_id: str) -> tuple[EvalResult | None, str | None]:
        """Load an eval result plus the token a conditional rewrite of it must present.

        The result counterpart of :meth:`load_eval_run_with_etag`, for the one caller that
        rewrites a stored result after its cell has finished (a re-judge).
        """
        data, etag = self._store.get_with_etag(result_id, scope_id)
        data = self._of_type(EvalResult, data)
        if data is None:
            return None, None
        return self._hydrate(EvalResult, data), etag

    def replace_eval_result(self, result: EvalResult, *, if_match: str | None) -> None:
        """Rewrite a stored result in place, only if nothing else wrote it since it was read.

        Distinct from :meth:`save_eval_result` because that method derives ``has_trace``
        from the trace it is handed, and a rewrite hands none: it would mark every
        rewritten result as having no trace while its trace document still exists. Here
        the result's own ``has_trace`` is written as read.

        :param result: The result as it should now stand.
        :param if_match: The token :meth:`load_eval_result_with_etag` returned with it. ``None`` writes
            unconditionally; every store hands a found document's token back
            (:meth:`~threetears.evals.schema.store_port.DocumentStore.get_with_etag`), so a
            rewrite of a result just read is always conditional.
        :raises ConflictError: Something else wrote the result since it was read.
        :raises StorageError: The write failed for any other reason.
        """
        self._save(result.to_dict(), if_match=if_match)

    def load_eval_trace_with_etag(self, result_id: str, scope_id: str) -> tuple[EvalTrace | None, str | None]:
        """Load one result's trace plus the token a conditional rewrite of it must present.

        The trace counterpart of :meth:`load_eval_result_with_etag`, for a claims re-judge, which rewrites a finished
        cell's trace before its result.

        :return: The trace and its token; ``(None, None)`` when none is stored.
        """
        data, etag = self._store.get_with_etag(eval_trace_doc_id(result_id), scope_id)
        data = self._of_type(EvalTrace, data)
        if data is None:
            return None, None
        return self._hydrate(EvalTrace, data), etag

    def replace_eval_trace(self, trace: EvalTrace, *, if_match: str | None) -> None:
        """Rewrite a stored result's trace in place, only if nothing else wrote it since it was read, raising when it
        does not land.

        For a rewrite of a finished result whose claim tallies rest on grades its trace does not hold yet (a claims
        re-judge): the trace is written first, and the result only once it has landed, so a tally never stands before
        the grade it is read from. Two writes conditional on two documents cannot stop a second re-judge's trace write
        landing between the first's two; the result's re-grade guard (:meth:`load_regrade_guard_with_etag`), which a
        re-judge holds around both, does. Unlike a cell's own trace write (:meth:`save_eval_result`), a failure is
        raised, since the caller has not written the result yet and must not.

        :param trace: The trace as it should now stand.
        :param if_match: The token :meth:`load_eval_trace_with_etag` returned with it; ``None`` writes unconditionally.
        :raises ConflictError: Something else wrote the trace since it was read.
        :raises StorageError: The write failed for any other reason.
        """
        self._save(trace.to_dict(), if_match=if_match)

    def load_regrade_guard_with_etag(self, result_id: str, scope_id: str) -> tuple[EvalRegradeGuard | None, str | None]:
        """Load a result's re-grade guard plus the token a conditional write of it must present.

        :param result_id: The result the guard admits re-grades of.
        :param scope_id: The scope the result lives in.
        :return: The guard and its token; ``(None, None)`` when no re-grade has taken it yet.
        """
        data, etag = self._store.get_with_etag(regrade_guard_doc_id(result_id), scope_id)
        data = self._of_type(EvalRegradeGuard, data)
        if data is None:
            return None, None
        return self._hydrate(EvalRegradeGuard, data), etag

    def save_regrade_guard(self, guard: EvalRegradeGuard, *, if_match: str | None, create_only: bool = False) -> None:
        """Write a result's re-grade guard: created with ``create_only``, otherwise conditionally on ``if_match``.

        Never unconditional in use: a guard that does not exist is created with a create-only write, so of two re-grades
        taking it at once exactly one lands, and every later write presents the token it was read with, so a holder never
        writes over a guard another re-grade has taken since.

        :param guard: The guard as it should now stand; it carries its own scope.
        :param if_match: The token :meth:`load_regrade_guard_with_etag` returned with it; ``None`` with ``create_only``.
        :param create_only: Write only if nothing is stored under the guard's id.
        :raises ConflictError: The guard was written since it was read, or ``create_only`` found one stored.
        :raises StorageError: The write failed for any other reason.
        """
        self._save(guard.to_dict(), if_match=if_match, create_only=create_only)

    def load_eval_trace(self, result_id: str, scope_id: str) -> EvalTrace | None:
        """Load one result's trace payload; ``None`` when it has none.

        A point read on the result's own partition, so a detail view costs one extra
        lookup and every other read path costs nothing. Callers that only need to
        know whether detail EXISTS should read ``EvalResult.has_trace`` instead —
        that is what the marker is for.
        """
        return self._load(EvalTrace, eval_trace_doc_id(result_id), scope_id)

    def load_judge_evidence(self, result_ids: Sequence[str], scope_id: str, /) -> dict[str, JudgeEvidence]:
        """What each named result's judge was handed, read off their traces in one batch read.

        For a reader of many results' evidence at once (a campaign's trials): one store call however many results
        are named, where a :meth:`load_eval_trace` per result is one round trip each. The store reduces each trace to
        the fields that locate and version it and the judge evidence with the declaration stored beside it, so the
        turns and spans that are most of a trace's weight are never shipped. The reduced trace is read as an
        :class:`EvalTrace`, upgraded and validated as a whole one is, and never leaves this method: only its evidence
        is returned, so nothing downstream can take the reduced trace for the whole one.

        :param result_ids: The results whose evidence to read. Empty asks the store nothing; one named twice is read
            once.
        :param scope_id: The scope they live in.
        :return: Result id → the evidence its judge was handed, for each result whose trace resolves and carries
            evidence. A result with no stored trace, or whose trace holds no evidence (an unjudged kind), is absent.
        :raises ValidationError: A stored trace this build cannot read, as :meth:`load_eval_trace` raises for one.
        """
        if not result_ids:
            return {}
        trace_ids = [eval_trace_doc_id(result_id) for result_id in dict.fromkeys(result_ids)]
        items = self._store.get_many("eval_trace", trace_ids, scope_id, keep=list(_JUDGE_EVIDENCE_FIELDS))
        return {
            trace.result_id: trace.judge_evidence
            for trace in self._hydrate_all(EvalTrace, items)
            if trace.judge_evidence is not None
        }

    def load_unit_evidence(
        self, result_ids: Sequence[str], scope_id: str, /
    ) -> dict[str, tuple[JudgeEvidence, ClaimEvidence]]:
        """What each named result's unit dimensions were judged from, read off their traces in one batch read.

        Each unit's judge read one unit of it
        (:func:`~threetears.evals.kernel.unit_rubric.unit_judge_evidence` of the two). One store call however many
        results are named, shipping neither turns, spans nor claim grades, as :meth:`load_judge_evidence` does, nor the
        claim evidence's documents and session: a page of many results would carry megabytes no unit's judge read.

        :param result_ids: The results whose evidence to read. Empty asks the store nothing; one named twice is read
            once.
        :param scope_id: The scope they live in.
        :return: Result id → the judge evidence and the claim evidence its trace stores, for each result whose trace
            resolves and carries both. One whose trace lacks either is absent. The claim evidence holds no document and
            no session whatever the trace holds: it is for showing units, never for grading or digesting claims.
        :raises ValidationError: A stored trace this build cannot read, as :meth:`load_eval_trace` raises for one.
        """
        if not result_ids:
            return {}
        trace_ids = [eval_trace_doc_id(result_id) for result_id in dict.fromkeys(result_ids)]
        items = self._store.get_many("eval_trace", trace_ids, scope_id, exclude=_UNIT_EVIDENCE_EXCLUDED)
        return {
            trace.result_id: (trace.judge_evidence, trace.claim_evidence)
            for trace in self._hydrate_all(EvalTrace, items)
            if trace.judge_evidence is not None and trace.claim_evidence is not None
        }

    def query_eval_results(
        self,
        scope_id: str,
        *,
        run_id: str | None = None,
        test_case_id: str | None = None,
        model: str | None = None,
        elide: Sequence[str] = (),
    ) -> list[EvalResult]:
        """Return eval results with optional filters (unpaginated).

        There is no ``include_trace`` switch: the stored ``eval_result`` document does not contain the turn-by-turn
        record or the OTel spans at all. The parameter that switch was defaulted to True and was passed ``False`` by all
        eighteen production call sites — it existed only to ask the database to haul less of a row than the model
        claimed the row held. What a row does hold verbatim (a world's event log, a kind's payload) a reader of figures
        leaves out with ``elide`` (as :meth:`query_eval_results_by_runs` does).
        """
        items = self._store.by_doc_type(
            "eval_result", scope_id, exclude=tuple(elide), **self._result_filters(run_id, test_case_id, model)
        )
        return self._hydrate_all(EvalResult, items)

    def query_eval_results_by_run(
        self, run_id: str, scope_id: str, /, *, elide: Sequence[str] = ()
    ) -> list[EvalResult]:
        """Return all results for a specific eval run, without the fields ``elide`` names
        (:meth:`query_eval_results`)."""
        return self.query_eval_results(scope_id, run_id=run_id, elide=elide)

    def query_eval_results_by_runs(
        self, run_ids: Sequence[str], scope_id: str, /, *, elide: Sequence[str] = ()
    ) -> list[EvalResult]:
        """Return every result of the named runs, in one store call however many runs are named.

        The batch form of :meth:`query_eval_results_by_run`, for a reader of a whole campaign's results: one
        ``by_doc_type`` whose ``field_in`` names every run, where a read per run is a round trip each.

        :param run_ids: The runs. Empty asks the store nothing; one named twice is read once.
        :param scope_id: The scope they live in.
        :param elide: Fields of each result the store leaves out (``exclude``), so they are never shipped; each reads as
            none. A reader of figures elides the verbatim ones
            (:data:`~threetears.evals.kernel.run_pages.VERBATIM_RESULT_FIELDS`), which hold most of a result's bytes.
        :return: Their results, in the store's order; a caller that needs them by run groups them by ``eval_run_id``.
        """
        if not run_ids:
            return []
        items = self._store.by_doc_type(
            "eval_result", scope_id, exclude=tuple(elide), field_in={"eval_run_id": list(dict.fromkeys(run_ids))}
        )
        return self._hydrate_all(EvalResult, items)

    def query_eval_result_keys_by_run(self, run_id: str, scope_id: str, /) -> list[ResultKey]:
        """The key of every result stored for one run (:class:`~threetears.evals.kernel.run_pages.ResultKey`), in one
        read that ships no other field.

        The one pass over a run a paged walk of it makes (:mod:`~threetears.evals.kernel.run_pages`): the same
        ``by_doc_type`` a whole read of the run is, with the fields of a result that grow with what its cell did left
        out (``exclude``, heaviest first), so the store filters the scope's results by the run once and ships each
        result's scalars. The results are then read by id, a page at a time (:meth:`load_eval_results`). The keys are
        read off the stored rows without reconstructing them; every field they name is one a result carries at every
        schema version, and every other field shipped is ignored.

        :param run_id: The run.
        :param scope_id: The scope it lives in.
        :return: Each result row's key, in the store's order.
        :raises StorageError: The store failed to answer.
        :raises UnreadableResultKey: A row matched carries no readable key.
        """
        store = self._store
        try:
            items = store.by_doc_type("eval_result", scope_id, exclude=_RESULT_KEY_EXCLUDED, eval_run_id=run_id)
        # prawduct:ok-broad-except — DB read boundary; re-raised as a typed eval error
        except Exception as e:
            raise StorageError(f"failed to read the results of eval run {run_id!r}: {e}") from e
        return [_result_key(item, run_id) for item in items]

    def query_eval_result_keys_by_runs(self, run_ids: Sequence[str], scope_id: str, /) -> dict[str, list[ResultKey]]:
        """The key of every result stored for each of several runs, in one read that ships no other field.

        :meth:`query_eval_result_keys_by_run` for many runs at once: one ``by_doc_type`` with the runs as a ``field_in``
        predicate (which every store answers, so a host store needs nothing new), the same fields left out, and each
        row read into its key by the same checks. For a reader that needs the keys of every run of a set (a
        campaign's arms read each run's first result), which otherwise asks the store once per run: a round trip each
        on a database store. A key row still ships the result's scalars and its score objects, so a caller bounds
        how many results one call covers.

        **Provisional:** this method may change before it is declared part of the host contract.

        :param run_ids: The runs. Empty asks the store nothing; one named twice is read once.
        :param scope_id: The scope they live in.
        :return: Each run's keys, in the store's order within the run (the order :meth:`query_eval_result_keys_by_run`
            gives), under every run asked (an empty list for a run with none stored), in the order first asked.
        :raises StorageError: The store failed to answer, or answered with a result of a run not asked for.
        :raises UnreadableResultKey: A row matched carries no readable key.
        """
        keys: dict[str, list[ResultKey]] = {run_id: [] for run_id in run_ids}
        if not keys:
            return keys
        store = self._store
        try:
            items = store.by_doc_type(
                "eval_result", scope_id, exclude=_RESULT_KEY_EXCLUDED, field_in={"eval_run_id": list(keys)}
            )
        # prawduct:ok-broad-except — DB read boundary; re-raised as a typed eval error
        except Exception as e:
            raise StorageError(f"failed to read the results of eval runs {list(keys)!r}: {e}") from e
        for item in items:
            run_id = item.get("eval_run_id")
            held = keys.get(run_id) if isinstance(run_id, str) else None
            if held is None:
                raise StorageError(
                    f"the store answered a read of eval runs {list(keys)!r} with a result ({item.get('id')!r}) of run "
                    f"{run_id!r}, none of them"
                )
            held.append(_result_key(item, run_id))
        return keys

    def load_eval_results(
        self, result_ids: Sequence[str], scope_id: str, /, *, elide: Sequence[str] = ()
    ) -> list[EvalResult]:
        """The named results, in one store read by id; an id naming no result there is skipped.

        The page read of a run walked a page at a time (:mod:`~threetears.evals.kernel.run_pages`), after its keys
        (:meth:`query_eval_result_keys_by_run`): one ``get_many``, which a store answers from its key.

        :param result_ids: The results. Empty asks the store nothing; one named twice is read once.
        :param scope_id: The scope they live in.
        :param elide: Fields of each result the store leaves out (``exclude``), so they are never shipped; each reads as
            none. The bundle's kept trials elide the verbatim ones
            (:data:`~threetears.evals.kernel.run_pages.VERBATIM_RESULT_FIELDS`), which their rows never show.
        :return: The results, in the store's order.
        """
        if not result_ids:
            return []
        items = self._store.get_many("eval_result", list(dict.fromkeys(result_ids)), scope_id, exclude=tuple(elide))
        return self._hydrate_all(EvalResult, items)

    def iter_result_readings(
        self, run_ids: Sequence[str] | None, scope_id: str, /, *, in_store_order: bool = False
    ) -> ReadingsRead:
        """Every result of the runs (or of the scope), as its compact reading
        (:class:`~threetears.evals.kernel.result_reading.ResultReading`), walked a page at a time.

        Each result is hydrated as every read hydrates it (upgrades and strict validation unchanged), its reading
        built, and the result dropped before the next page. Readings are never built from a stored row: only from the
        result it hydrates to. Repeated values are held once across the read
        (:class:`~threetears.evals.kernel.result_reading.SharedValues`). Every stored result is asked for without
        fields no reading carries: its verbatim fields (:data:`~threetears.evals.kernel.run_pages.VERBATIM_RESULT_FIELDS`)
        and the judge's prose (its narration, the reserved axes' reasoning and, on the store's path, each score's
        reasoning), which hydrate as none or empty on a result dropped once its reading is built.

        **The path** is picked by the store, once per read, and reported (:attr:`ReadingsRead.path`, and the
        ``eval.read_tier`` line's ``path=`` and ``store_calls=`` through
        :func:`~threetears.evals.kernel.phase_log.served_by`). Each store call is counted when it is made, so a call
        that raises is counted too.

        - ``store``, when the store offers :class:`~threetears.evals.schema.store_port.ResultReadings`: ONE
          ``iter_narrowed`` call, made when the walk begins, with the runs as a ``field_in`` predicate, the verbatim
          fields and the judge's prose left out (``exclude``, and ``exclude_in_items`` for each score's reasoning),
          its rows hydrated a page at a time as they arrive. :attr:`ReadingsRead.store_calls` is 1 (0 for no runs
          named). A store that offers the capability and fails raises a :class:`StorageError`, as the engine's path
          does; the read is never retried on the engine's path.
        - ``engine``, otherwise: the results' keys first, then the results by id, :data:`READINGS_PAGE` at a time, each
          page when the one before it has been walked. :attr:`ReadingsRead.store_calls` counts the key reads (one per
          run named, or one for the scope or with ``in_store_order``) and one ``get_many`` per page.

        **Order and what a walk holds.** By default, run by run, in the order the runs are named (each once), and
        within a run in the store's order, the order a read of the run hands its results out in; with no runs named,
        the scope's in the store's order. The engine's path, and the store's path for one run or the scope, hold one
        page of results and its readings at a time. The store's path for several runs holds every reading until the
        store's last row has arrived, since the store answers in its own order across the runs, and hands them out
        run by run then. With ``in_store_order``, the readings come in the store's own order across every run named
        (as one ``by_doc_type`` with the runs as a ``field_in`` predicate orders them), on both paths, and each page is
        handed out as it is read: a walk holds one page at a time whatever it reads, and the engine's path reads every
        run's keys in one call. A caller asking for it must not depend on the order of results across runs; it gets
        the same readings as the default, in another order. On the engine's path a result removed since its key was
        read is absent.

        :param run_ids: The runs, or ``None`` for every result of the scope. An empty sequence asks the store nothing.
        :param scope_id: The scope they live in.
        :param in_store_order: Hand the readings out in the store's order across the runs, a page at a time, rather
            than run by run: for a reader that folds page by page and never depends on the order across runs.
        :return: The readings, walked once.
        :raises StorageError: The store failed to answer, on either path, or answered a read of runs with a result of
            a run not asked for (the store's path), before any reading of the page holding it is handed out.
        :raises UnreadableResultKey: A row matched carries no readable key (the engine's path).
        """
        store = self._store
        runs = None if run_ids is None else list(dict.fromkeys(run_ids))
        if isinstance(store, ResultReadings):
            served_by("store", store_calls=0)
            pages = self._narrowed_pages(store, runs, scope_id, in_store_order=in_store_order)
            return ReadingsRead("store", store_calls=0, pages=pages)
        served_by("engine", store_calls=0)
        if runs == []:
            keys, key_calls = [], 0
        elif in_store_order or runs is None:
            keys, key_calls = self._keys_in_store_order(runs, scope_id), 1
        else:
            keys, key_calls = self._keys_run_by_run(runs, scope_id), len(runs)
        return ReadingsRead("engine", store_calls=key_calls, pages=self._reading_pages(keys, scope_id))

    def result_groups(
        self,
        run_ids: Sequence[str] | None,
        scope_id: str,
        /,
        *,
        by: Sequence[str],
        measures: Mapping[str, GroupMeasure],
        exclude_in_items: Mapping[str, Sequence[str]] = MappingProxyType({}),
    ) -> GroupsRead:
        """The results of the runs (or of the scope) grouped by ``by``, each measure computed per group, as the store's
        :meth:`~threetears.evals.schema.store_port.ResultReadings.grouped` answers over the same rows.

        **The path** is picked by the store, as :meth:`iter_result_readings` picks it, and reported the same way:

        - ``store``, when the store offers :class:`~threetears.evals.schema.store_port.ResultReadings`: ONE ``grouped``
          call, with the runs as a ``field_in`` predicate. A store that offers the capability and fails raises what it
          raised; the read is never retried on the engine's path.
        - ``engine``, otherwise: one key read of the runs (or the scope), in the store's order, then the stored rows by
          id, a page at a time, each kept only as the top-level fields ``by`` and the measures read (``keep``) and
          then only as their paths, and folded by the port's own fold
          (:func:`~threetears.evals.schema.store_port.fold_groups`), so every measure means here what it means on a
          capable store, and ``values`` come in the store's order, as a capable store hands them. A stored row is
          folded as stored, as a store folds it, not hydrated. Each page's rows are folded into their groups before
          the next page is read, so the read holds its groups and one page of rows, never every row.

        A grouping the port does not define (:func:`~threetears.evals.schema.store_port.check_grouping`) is refused on
        either path before the store is asked anything.

        :param run_ids: The runs, or ``None`` for every result of the scope. An empty sequence asks the store nothing.
        :param scope_id: The scope they live in.
        :param by: Dotted paths to group by.
        :param measures: Measure name → the measure.
        :param exclude_in_items: List-field path → the dotted paths left out of each object item of that list, in every
            ``values`` value (:meth:`~threetears.evals.schema.store_port.ResultReadings.grouped`'s meaning). On the
            store's path it is asked of the store, or applied after it answers where its ``grouped`` predates it
            (:func:`~threetears.evals.schema.store_port.grouped_narrowed`); on the engine's, applied to each row as it
            is folded.
        :return: The groups, the path and the store calls made: one ``grouped`` on the store's path; one key read and
            one ``get_many`` per page on the engine's; none for no runs named.
        :raises StorageError: The store failed to answer, on either path.
        :raises ValueError: The grouping is refused, as a store refuses it.
        :raises TypeError: A measure met a value its kind refuses, as a store refuses it.
        """
        # Refused before the store is asked anything, on either path: a grouping the port does not define never costs
        # a read, and the engine's path never reads every page to learn it was refused.
        check_grouping(by, measures)
        store = self._store
        runs = None if run_ids is None else list(dict.fromkeys(run_ids))
        if isinstance(store, ResultReadings):
            if runs == []:
                served_by("store", store_calls=0)
                return GroupsRead("store", 0, [])
            # Counted before it is made, so a call that raises is counted on the line too.
            served_by("store", store_calls=1)
            # A refused grouping is the read's answer, raised as the engine's path raises it; anything else the store
            # raises is an outage.
            with charged("store"), _read_outage("the grouped results", refusals=(TypeError, ValueError)):
                groups = grouped_narrowed(
                    store,
                    "eval_result",
                    scope_id,
                    by=by,
                    measures=measures,
                    exclude_in_items=exclude_in_items,
                    field_in=_runs_in(runs),
                )
            return GroupsRead("store", 1, groups)
        if runs == []:
            served_by("engine", store_calls=0)
            return GroupsRead("engine", 0, [])
        # Each id once, in the keys' order: a result the key read named twice is one row, where it was first seen.
        ids = list(dict.fromkeys(key.id for key in self._keys_in_store_order(runs, scope_id)))
        pages = range(0, len(ids), READINGS_PAGE)
        paths = [*by, *(path for _, path in measures.values() if path is not None)]
        kept = tuple(dict.fromkeys(["id", *(path.split(".", 1)[0] for path in paths)]))

        def rows() -> Iterator[dict[str, Any]]:
            # A page at a time, each row folded into its group as it is handed on: the fold holds the groups, never
            # the rows, so a read of many results holds one page of rows at once.
            for start in pages:
                page = ids[start : start + READINGS_PAGE]
                served_by("engine", store_calls=1)
                with charged("store"), _read_outage("the results to group"):
                    read = {
                        row.get("id"): row for row in self._store.get_many("eval_result", page, scope_id, keep=kept)
                    }
                for result_id in page:
                    if (row := read.get(result_id)) is not None:
                        kept_row = _projected(row, paths, scope_id)
                        yield narrow_items(kept_row, exclude_in_items) if exclude_in_items else kept_row
                # Let go before the next page is read, so two pages of rows are never held at once.
                del read, row

        return GroupsRead("engine", 1 + len(pages), fold_groups(rows(), by=by, measures=measures))

    def _keys_in_store_order(self, runs: list[str] | None, scope_id: str) -> list[ResultKey]:
        """The keys of the runs' results (or the scope's), in one key read, in the store's own order across them; the
        call is reported (engine's path) before it is made."""
        store = self._store
        served_by("engine", store_calls=1)
        try:
            with charged("store"):
                items = store.by_doc_type(
                    "eval_result", scope_id, exclude=_RESULT_KEY_EXCLUDED, field_in=_runs_in(runs)
                )
        # prawduct:ok-broad-except — DB read boundary; re-raised as a typed eval error
        except Exception as e:
            asked = f"scope {scope_id!r}" if runs is None else f"eval runs {runs!r}"
            raise StorageError(f"failed to read the results of {asked}: {e}") from e
        return [_result_key(item, item.get("eval_run_id")) for item in items]

    def _keys_run_by_run(self, runs: list[str], scope_id: str) -> list[ResultKey]:
        """The keys of each run's results, a key read per run, run by run in the order named; each call is reported
        (engine's path) before it is made."""
        keys: list[ResultKey] = []
        for run_id in runs:
            served_by("engine", store_calls=1)
            with charged("store"):
                keys.extend(self.query_eval_result_keys_by_run(run_id, scope_id))
        return keys

    def _reading_pages(self, keys: list[ResultKey], scope_id: str) -> Iterator[tuple[int, list[ResultReading]]]:
        """Each page of ``keys``' results as readings, in the keys' order, read when the walk reaches it: one
        ``get_many`` a page, without the fields no reading carries, counted before it is made. The store's time and the
        hydration's are charged inside each page's reads, never around a ``yield``."""
        shared = SharedValues()
        # The read's interned texts: this function's own, grown with its results and gone with it (held_text).
        texts: dict[str, str] = {}
        for start in range(0, len(keys), READINGS_PAGE):
            page = keys[start : start + READINGS_PAGE]
            place = {key.id: index for index, key in enumerate(page)}
            served_by("engine", store_calls=1)
            yield 1, []
            with charged("store"), _read_outage("the results as readings"):
                items = self._store.get_many("eval_result", list(place), scope_id, exclude=_READING_EXCLUDED)
            with charged("hydrate"):
                results = self._hydrate_all(EvalResult, items)
                results.sort(key=lambda result: place.get(result.id, len(place)))
                readings = [ResultReading.of(result, shared, texts) for result in results]
            # Dropped before the walk goes on, so the next page is read with only this one's readings held.
            del items, results
            yield 0, readings

    def _narrowed_pages(
        self, store: ResultReadings, runs: list[str] | None, scope_id: str, *, in_store_order: bool
    ) -> Iterator[tuple[int, list[ResultReading]]]:
        """The store's path of :meth:`iter_result_readings`: one ``iter_narrowed`` call, counted and then made when the
        walk begins, its rows hydrated :data:`READINGS_PAGE` at a time as they arrive.

        One run, the scope, or any read ``in_store_order``, is handed out a page at a time as it is read. Several runs
        in the default order come in the store's order across them, so their readings are held by run until the last
        row has arrived, then handed out run by run. A row of a run not named raises before any reading of its page
        is handed out. The store's time (each page's rows drawn from the call) and the hydration's are charged inside
        each page's reads, never around a ``yield``. A walk left part way closes the store's rows when it is closed or
        collected."""
        if runs == []:
            return
        # Counted before it is made: a call that raises, or matches nothing, was still made.
        served_by("store", store_calls=1)
        yield 1, []
        refuse_on_event_loop()
        with charged("store"), _read_outage("the results as readings"):
            rows = store.iter_narrowed(
                "eval_result",
                scope_id,
                exclude=_READING_EXCLUDED,
                exclude_in_items=_READING_PROSE_IN_ITEMS,
                field_in=_runs_in(runs),
            )
        shared = SharedValues()
        # The read's interned texts: this function's own, grown with its results and gone with it (held_text).
        texts: dict[str, str] = {}
        by_run: dict[str, list[ResultReading]] | None = None
        if runs is not None and len(runs) > 1 and not in_store_order:
            by_run = {run_id: [] for run_id in runs}
        asked = None if runs is None else frozenset(runs)
        try:
            while True:
                refuse_on_event_loop()
                with charged("store"), _read_outage("the results as readings"):
                    items = list(islice(rows, READINGS_PAGE))
                if not items:
                    break
                with charged("hydrate"):
                    readings = [
                        ResultReading.of(result, shared, texts) for result in self._hydrate_all(EvalResult, items)
                    ]
                del items
                if asked is not None:
                    stray = next((reading for reading in readings if reading.eval_run_id not in asked), None)
                    if stray is not None:
                        raise StorageError(
                            f"the store answered a read of eval runs {runs!r} with a result ({stray.id!r}) of run "
                            f"{stray.eval_run_id!r}, none of them"
                        )
                if by_run is None:
                    yield 0, readings
                    continue
                for reading in readings:
                    by_run[reading.eval_run_id].append(reading)
        finally:
            close = getattr(rows, "close", None)
            if callable(close):
                close()
        if by_run is not None:
            yield 0, [reading for held in by_run.values() for reading in held]

    def query_eval_result_ids_by_run(self, run_id: str, scope_id: str) -> list[str]:
        """The ids of every result stored for one run, read off the rows without reconstructing them.

        For a run's delete, whether this build can read the run or not (a run it cannot read had its results written
        by the same model, and they may not read either): :meth:`delete_eval_result` works from the stored row, so
        finding them by the run id they carry is all the cascade needs, and a refused result never stops it. The
        read is the one a read of the run's keys makes (:meth:`query_eval_result_keys_by_run`), with the fields that
        grow with what a cell did left out, so it ships each result's scalars and never its whole row; only the id
        is read of them, so a row this build cannot reconstruct is still found.

        :param run_id: The run.
        :param scope_id: The scope it lives in.
        :return: Each result row's id, in the store's order.
        :raises StorageError: The store failed to answer, or a row matched carries no id as text.
        """
        store = self._store
        try:
            items = store.by_doc_type("eval_result", scope_id, exclude=_RESULT_KEY_EXCLUDED, eval_run_id=run_id)
        # prawduct:ok-broad-except — DB read boundary; re-raised as a typed eval error
        except Exception as e:
            raise StorageError(f"failed to read the results of eval run {run_id!r}: {e}") from e
        ids = [item.get("id") for item in items]
        if not all(isinstance(result_id, str) for result_id in ids):
            raise StorageError(f"a stored result of eval run {run_id!r} carries no id as text, so it cannot be deleted")
        return cast(list[str], ids)

    @staticmethod
    def _result_filters(
        run_id: str | None,
        test_case_id: str | None,
        model: str | None,
    ) -> dict[str, Any]:
        """Build the shared eval-result equality predicates (run/test-case/model)."""
        field_eq: dict[str, Any] = {}
        if run_id:
            field_eq["eval_run_id"] = run_id
        if test_case_id:
            field_eq["test_case_id"] = test_case_id
        if model:
            field_eq["model"] = model
        return field_eq

    def delete_eval_result(self, result_id: str, scope_id: str) -> bool:
        """Delete an eval result and its trace sibling, refusing to orphan the trace.

        The trace is deleted first, and the result's own ``has_trace`` decides what that
        delete's outcome means. ``save_eval_result`` stamps the marker when the cell produced
        a trace, so it is the stored record of whether a trace document should be there:

        - ``has_trace`` false: no trace was written, a trace delete that removes nothing is the
          expected case, and the result is deleted as before.
        - ``has_trace`` true and the trace delete removed nothing: the trace is read
          back. Still there means the delete did not take, and deleting the result
          would leave the largest row a result has unreachable for good (nothing finds
          a trace but its result's id), so the result is **kept** and this raises.
          Gone means the marker already disagreed with storage (the ``missing`` state
          :func:`~threetears.evals.run.reads.get_result_trace` logs: the trace write failed, or
          the trace was deleted without its result); there is nothing
          to orphan, so the result is deleted and the disagreement logged, rather than
          leaving a result no delete can ever remove.

        An id naming no result deletes nothing of another type and returns ``False``; a
        stray trace under it is still removed. A raising trace delete or read propagates
        before the result is touched.

        :return: ``True`` when the result was deleted; ``False`` when there was no result.
        :raises StorageError: The result says it has a trace, and the trace survived its
            delete. The result was not deleted; a retry is safe.
        """
        stored = self._of_type(EvalResult, self._store.get(result_id, scope_id))
        has_trace = bool(stored.get("has_trace")) if stored is not None else False
        trace_id = eval_trace_doc_id(result_id)
        if not self._store.delete(trace_id, scope_id) and has_trace:
            if self._store.get(trace_id, scope_id) is not None:
                log.error(
                    "eval_result %s (scope %s) left intact: it is stamped has_trace=True and its "
                    "trace %s survived the delete, so deleting the result would orphan the trace",
                    result_id,
                    scope_id,
                    trace_id,
                )
                raise StorageError(
                    f"result '{result_id}' left intact: its trace '{trace_id}' could not be deleted, and "
                    f"deleting the result alone would leave the trace unreachable — retry the delete"
                )
            log.warning(
                "eval_result %s (scope %s) is stamped has_trace=True but has no trace document; "
                "deleting the result (nothing to orphan)",
                result_id,
                scope_id,
            )
        if stored is None:
            # The id names no result here; a document of another type under it is not ours to delete.
            return False
        return self._store.delete(result_id, scope_id)

    # =========================================================================
    # EvalCassette — one capture run's corpus of recorded answers
    # =========================================================================

    def save_cassette(self, cassette: EvalCassette) -> None:
        """Persist a cassette in the scope it names, replacing any recording of the same key.

        :raises StorageError: The write failed.
        """
        self._save(cassette.to_dict())

    def get_cassette(self, key: CassetteKey, scope_id: str) -> EvalCassette | None:
        """The recording of one key, or ``None`` when the corpus has none.

        A point read by the key's deterministic id. Strict like every read: a stored row that no
        longer loads raises rather than reaching a replay half-understood.

        :param key: The ask whose recording to read.
        :param scope_id: The scope the corpus lives in.
        :return: The recording, or ``None``.
        :raises StorageError: The store failed to answer.
        :raises ValueError: The stored row does not load as this build's :class:`EvalCassette`.
        """
        try:
            data = self._store.get(key.doc_id, scope_id)
        # prawduct:ok-broad-except — DB read boundary; re-raised as a typed eval error
        except Exception as e:
            raise StorageError(f"failed to read eval_cassette '{key.doc_id}': {e}") from e
        data = self._of_type(EvalCassette, data)
        if data is None:
            return None
        return self._hydrate(EvalCassette, data)

    def list_cassettes_for_template(
        self,
        template_id: str,
        scope_id: str,
        *,
        limit: int | None = None,
    ) -> list[EvalCassette]:
        """Return every cassette captured for a template within a scope, newest first.

        The operator's inspection read — when a replay misses, list what the corpora hold for the
        template and bisect from there. ``limit`` is a safety cap (``None`` = unbounded; an operator
        surface should pass one). ``captured_at`` is an ISO-8601 string ordered lexicographically.
        """
        items = self._store.by_doc_type(
            "eval_cassette",
            scope_id,
            template_id=template_id,
            order_by="captured_at",
            descending=True,
            limit=limit,
        )
        return self._hydrate_all(EvalCassette, items)

    def list_case_cassettes(
        self, *, corpus_id: str, template_id: str, test_case_id: str, scope_id: str
    ) -> list[EvalCassette]:
        """Every recording one corpus holds for one case, in no particular order.

        Reads this case's rows only, so a stale row recorded for another case cannot break a read
        of this one.

        :param corpus_id: The capture run whose corpus to read.
        :param template_id: The template it ran.
        :param test_case_id: The case.
        :param scope_id: The scope the corpus lives in.
        :return: The case's recordings.
        """
        items = self._store.by_doc_type(
            "eval_cassette",
            scope_id,
            corpus_id=corpus_id,
            template_id=template_id,
            test_case_id=test_case_id,
        )
        return self._hydrate_all(EvalCassette, items)

    def read_case_cassettes(
        self, *, corpus_id: str, template_id: str, test_case_id: str, scope_id: str
    ) -> CaseRecordings:
        """Every recording one corpus holds for one case, each row read on its own — what a replay cell is served from.

        One read of the case's rows, made before the cell starts so that nothing the cell serves touches the store.
        A row that does not load as this build's :class:`EvalCassette` is returned as why (:class:`CaseRecordings`),
        so it fails the call that asks for it and no other, as a point read of it would.

        :param corpus_id: The capture run whose corpus to read.
        :param template_id: The template it ran.
        :param test_case_id: The case.
        :param scope_id: The scope the corpus lives in.
        :return: The case's rows, read and refused.
        :raises StorageError: The store failed to answer.
        """
        try:
            items = self._store.by_doc_type(
                "eval_cassette",
                scope_id,
                corpus_id=corpus_id,
                template_id=template_id,
                test_case_id=test_case_id,
            )
        # prawduct:ok-broad-except — DB read boundary; re-raised as a typed eval error
        except Exception as e:
            raise StorageError(
                f"failed to read the {test_case_id!r} recordings of cassette corpus {corpus_id!r}: {e}"
            ) from e
        readable: dict[str, EvalCassette] = {}
        unreadable: dict[str, str] = {}
        for item in items:
            try:
                readable[item["id"]] = self._hydrate(EvalCassette, item)
            except ValueError as refused:
                # NOSILENT: kept, not dropped: returned as this row's why, and the cell raises it as CassetteCorrupt
                # for the call that asks for this recording, as a point read of the row would.
                unreadable[item["id"]] = str(refused)
        return CaseRecordings(readable=readable, unreadable=unreadable)

    def delete_case_cassettes(self, *, corpus_id: str, template_id: str, test_case_id: str, scope_id: str) -> int:
        """Delete everything one corpus recorded for one case, so a capture of it starts clean.

        Deletes by id without loading a row, so a row this build can no longer read — written
        under another schema, say — is cleared like any other rather than blocking the clear.

        :param corpus_id: The capture run whose corpus to clear.
        :param template_id: The template it ran.
        :param test_case_id: The case.
        :param scope_id: The scope the corpus lives in.
        :return: How many recordings were deleted.
        :raises StorageError: The store failed to list or delete them.
        """
        try:
            items = self._store.by_doc_type(
                "eval_cassette",
                scope_id,
                corpus_id=corpus_id,
                template_id=template_id,
                test_case_id=test_case_id,
            )
            return sum(1 for item in items if self._store.delete(item["id"], scope_id))
        # prawduct:ok-broad-except — DB boundary; re-raised as a typed eval error
        except Exception as e:
            raise StorageError(
                f"failed to clear the {test_case_id!r} recordings of cassette corpus {corpus_id!r}: {e}"
            ) from e

    # =========================================================================
    # Documents as stored — an export's read
    # =========================================================================

    def stored_documents(
        self,
        doc_type: str,
        scope_id: str,
        /,
        *,
        ids: Sequence[str] | None = None,
        exclude: Sequence[str] = (),
        **field_eq: Any,
    ) -> list[dict[str, Any]]:
        """The engine's documents of one type in a scope, as the store returns them, never hydrated: verbatim but for
        what a listing keeps beside an analysis (:data:`~threetears.evals.kernel.stored_parts.LISTED_FIELD`), which is
        no part of it and is worked out again wherever it is listed.

        For an export, which hands a document on as stored (under its id, with every field it holds) rather than as
        this build's model reads it: nothing is validated, settled or projected, so a document this build would
        refuse is returned too. ``ids`` reads those documents by id (an id the scope does not hold is skipped);
        otherwise the documents whose scalar fields equal ``field_eq``, every one of the type when none is named.

        :param doc_type: One of the engine's own types (:data:`EVAL_DOC_TYPES`).
        :param scope_id: The scope read.
        :param ids: The ids to read; ``None`` to read by ``field_eq``.
        :param exclude: Dotted paths the store leaves out of every document it returns, as
            :meth:`DocumentStore.by_doc_type` drops them before a document is shipped: for a read of ids alone, ahead
            of reading the documents themselves a few at a time. Empty, the default, returns each whole.
        :param field_eq: Scalar fields every document returned holds, as :meth:`DocumentStore.by_doc_type` compares
            them; given with ``ids``, refused.
        :return: The documents, in no guaranteed order.
        :raises ValueError: ``doc_type`` is not one of the engine's own (a host's documents are never read here), or
            both ``ids`` and ``field_eq`` are given.
        """
        if doc_type not in DOC_TYPE_FACTS:
            raise ValueError(f"{doc_type!r} is not one of the engine's document types; a host's own are its to read")
        if doc_type == "eval_analysis":
            exclude = (*exclude, LISTED_FIELD)
        if ids is not None:
            if field_eq:
                raise ValueError("stored_documents reads by ids or by fields, not both")
            return self._store.get_many(doc_type, list(ids), scope_id, exclude=exclude) if ids else []
        return self._store.by_doc_type(doc_type, scope_id, exclude=exclude, **field_eq)

    # =========================================================================
    # Operator action — nuke all eval data
    # =========================================================================

    def nuke_all_eval_data(self, scopes: Iterable[str], *, include_durable: bool) -> dict[str, int]:
        """Delete every eval document in the scopes named; what people author too only when asked by name.

        Sweeps every type in :data:`EVAL_DOC_TYPES` plus the host's own documents named at construction, less the
        durable types (:data:`~threetears.evals.schema.versioning.DURABLE_DOC_TYPES`: templates, rubric dims, judge
        configs and their tombstones, case sets, test cases, calibration and unit ratings, campaigns) unless
        ``include_durable`` is true. ``include_durable`` has no default, so every caller decides, in its own source, whether the labels
        and definitions people wrote go too: they are what no engine can make again. With it true the two name
        **every** ``doc_type`` the store can hold, which is what makes this a wipe rather than a partial sweep. A
        core baseline is not this operation: it is :meth:`reset_core`, which leaves the host's documents alone too.

        The scopes are the host's to name: the engine has no way to enumerate them and does not
        assume the store can. A scope the store holds nothing in is swept to zero, which is
        indistinguishable from a wipe that found it already empty — so naming the wrong scope
        is answered with honest zeroes, not a refusal.

        Callers must gate this behind explicit operator confirmation — the
        action is unrecoverable.

        :param scopes: The scopes to wipe.
        :param include_durable: Whether the durable types are deleted too. Required.
        :return: ``{doc_type: count_deleted, ...}`` for each swept doc_type, summed over the scopes. A durable type
            kept is not a key; how many of each were kept is logged.
        """
        swept = [*EVAL_DOC_TYPES, *self._host_doc_types]
        if not include_durable:
            swept = [doc_type for doc_type in swept if doc_type not in DURABLE_DOC_TYPES]
        return self._sweep("nuke_all_eval_data", list(scopes), swept)

    def reset_core(self, scopes: Iterable[str]) -> dict[str, int]:
        """The core baseline operation: delete every core and regenerable document in the scopes named, nothing else.

        A core baseline reset (``schema/versioning.py``) refuses every core document below the new baseline, so
        they are deleted, with the regenerable documents derived from them; what people author (the durable types)
        is never touched, and neither is a host's own document or anything outside the named scopes (a routed
        store's placement record lives in its routing scope, never a document scope). It goes through the store
        port, so a host names no table, and the store is bootable as soon as it returns. On a
        :class:`~threetears.evals.storage.RoutedDocumentStore` that may not start (the durable types newly placed
        apart), call :meth:`~threetears.evals.storage.RoutedDocumentStore.reset_core` instead, with the engine
        stopped: it is this call over the router's stores, followed by the relocation that re-adopts them.

        Callers must gate this behind explicit operator confirmation — the action is unrecoverable for the core.

        :param scopes: The scopes to reset.
        :return: ``{doc_type: count_deleted, ...}`` for each core and regenerable type, summed over the scopes. How many
            durable documents were kept is logged, per type.
        """
        swept = [doc_type for doc_type in EVAL_DOC_TYPES if doc_type in CORE_RESET_DOC_TYPES]
        return self._sweep("reset_core", list(scopes), swept)

    def _sweep(self, operation: str, scopes: list[str], doc_types: list[str]) -> dict[str, int]:
        """Delete every document of ``doc_types`` in ``scopes``, logging each drop and every durable type kept."""
        counts: dict[str, int] = dict.fromkeys(doc_types, 0)
        for scope_id in scopes:
            for doc_type in counts:
                deleted = self._delete_every(doc_type, scope_id)
                counts[doc_type] += deleted
                if deleted:
                    log.warning("%s: dropped %d %s docs from scope=%s", operation, deleted, doc_type, scope_id)
            for doc_type in sorted(DURABLE_DOC_TYPES - set(counts)):
                kept = sum(1 for _ in self._store.iter_by_doc_type(doc_type, scope_id))
                if kept:
                    log.info("%s: kept %d %s docs (durable) in scope=%s", operation, kept, doc_type, scope_id)
        return counts

    def drop_all_analyses(self, scopes: Iterable[str]) -> int:
        """Delete every stored analysis in the scopes named, with the parts of those stored in parts, leaving every
        other eval document in place.

        The operator step for a boundary that retires only the analysis shape: analyses
        regenerate from their campaigns, and nothing depends on one existing — an insight names
        its source analysis as provenance, a reporter case pins its recorded memo as text. It
        iterates ids and deletes raw, like :meth:`nuke_all_eval_data` and :meth:`reset_core`, because the documents it
        exists to remove are exactly the ones no current model can read.

        Callers must gate this behind explicit operator confirmation — the action is unrecoverable.

        :param scopes: The scopes whose analyses to drop.
        :return: How many analyses were deleted (their parts are not counted).
        """
        deleted = 0
        for scope_id in scopes:
            dropped = self._delete_every("eval_analysis", scope_id)
            parts = self._delete_every("eval_analysis_part", scope_id)
            deleted += dropped
            if dropped or parts:
                log.warning(
                    "drop_all_analyses: dropped %d eval_analysis docs and %d of their parts from scope=%s",
                    dropped,
                    parts,
                    scope_id,
                )
        return deleted

    def split_stored_documents(self, scopes: Iterable[str]) -> DocumentsSplit:
        """Store in parts every analysis and report snapshot in the scopes named that was stored whole and exceeds one
        stored row's bound, leaving every other document as it is.

        Every analysis and snapshot written now is stored in parts when it is larger than one row's bound
        (``kernel/stored_parts.py``), and one stored whole, by this build or an earlier one, still reads whole. This is
        the one-time step that shrinks the rows written whole before parts existed: each such document is read raw,
        one at a time, its parts are written, and its head replaces the whole row only if nothing wrote it since the
        read (``if_match``), so it is safe while the engine runs. One written meanwhile is read and split again; one
        written again every time is left whole, handed back and named in a warning, for the next run. A document already in parts,
        one that fits a row, and one written under another regenerable version (refused on read; :meth:`drop_derived`
        clears it) are left as they are. Running it again splits nothing it split before, and two may run at
        once.

        :param scopes: The scopes whose documents to split.
        :return: How many documents of each type were split, summed over the scopes, and each document left whole
            because another writer changed it every time it was read.
        :raises StorageError: A write failed; the documents split before it stay split, and running it again resumes.
        """
        counts: dict[str, int] = dict.fromkeys(_STORED_IN_PARTS, 0)
        left_whole: list[DocumentLeftWhole] = []
        for scope_id in scopes:
            for doc_type in _STORED_IN_PARTS:
                split = 0
                for doc_id in list(self._store.iter_by_doc_type(doc_type, scope_id)):
                    outcome = self._split_whole(doc_type, doc_id, scope_id)
                    if outcome == "split":
                        split += 1
                    elif outcome == "left_whole":
                        left_whole.append(DocumentLeftWhole(scope_id=scope_id, doc_type=doc_type, doc_id=doc_id))
                counts[doc_type] += split
                if split:
                    log.warning(
                        "split_stored_documents: stored %d %s docs in parts in scope=%s", split, doc_type, scope_id
                    )
        return DocumentsSplit(counts=counts, left_whole=left_whole)

    def _split_whole(self, doc_type: str, doc_id: str, scope_id: str) -> Literal["split", "nothing", "left_whole"]:
        """Store one document written whole in parts when it exceeds a row's bound: whether it was, had nothing to split,
        or was left whole because another writer changed it every time it was read."""
        for _ in range(_SPLIT_ATTEMPTS):
            row, etag = self._store.get_with_etag(doc_id, scope_id)
            if row is None or row.get("doc_type") != doc_type or MANIFEST_FIELD in row:
                return "nothing"
            if row.get("schema_version") != REGENERABLE_SCHEMA_VERSION:
                return "nothing"
            head, parts = split_document(
                row, part_doc_type=_part_type(doc_type), head_fields=_STORED_IN_PARTS[doc_type][1]
            )
            if not parts:
                return "nothing"
            written = self._write_parts(doc_type, parts, scope_id)
            try:
                self._save(head, if_match=etag)
            except ConflictError:
                # Written since the read, so the parts written here go, and only those: another writer may have stored
                # its own and not yet the head that names them. The document may still be whole (archiving one rewrites
                # a field), so it is read again.
                self._take_back_parts(doc_type, doc_id, scope_id, written)
                continue
            # Another split of the same content may have taken these parts back before the head that names them landed.
            self._put_back_parts(doc_type, doc_id, scope_id, parts)
            return "split"
        log.warning(
            "split_stored_documents: %s %s in scope=%s was written each of the %d times it was read, so it is still "
            "stored whole; run the split again",
            doc_type,
            doc_id,
            scope_id,
            _SPLIT_ATTEMPTS,
        )
        return "left_whole"

    def drop_derived(self, scopes: Iterable[str]) -> DerivedDropped:
        """Delete every derived document in the scopes named — analyses, insights, report plans, snapshots, the parts
        of analyses and snapshots stored in parts, report documents and their sessions, judge profiles — and nothing
        else.

        The operator step for a regenerable bump (:data:`~threetears.evals.schema.versioning.REGENERABLE_SCHEMA_VERSION`,
        or :data:`~threetears.evals.schema.versioning.REPORT_DOC_SCHEMA_VERSION` for report documents and their sessions):
        a document written under the old version is refused on read, and assembling a campaign's evidence reads the
        subject's insight ledger, so one old insight refuses every generation, estimate and code-only report over the
        subject until it is gone. Every derived type regenerates from the kept core — an analysis by generating it
        again, an insight with the analysis that mints it — so dropping them loses nothing that is not rebuilt. A judge
        profile is the one that does not come back by itself: it is recorded only when an operator runs
        ``judge_profiles_record`` over its judge campaign's runs, and until then every campaign that took its judges'
        tier from it falls back to its own evidence's tier. So each dropped profile's runs are returned
        (:attr:`DerivedDropped.judge_profiles`), read raw before the delete, to record it again from. A drop that fails
        part-way returns nothing, so the profiles go last, after every scope's other documents, and each one's runs are
        logged before it is deleted: running the drop again returns the profiles still there, and the log holds the
        rest. Cassettes, which are regenerable records rather than derived ones, are left
        in place: a corpus is re-captured only when the cassette's own format moves. It iterates ids and deletes raw,
        like :meth:`drop_all_analyses`, because the documents it exists to remove are the ones no current model can
        read.

        Callers must gate this behind explicit operator confirmation — the action is unrecoverable.

        :param scopes: The scopes whose derived documents to drop.
        :return: The count deleted of each derived type, summed over the scopes, and each dropped judge profile's
            runs.
        """
        derived = sorted(doc_type for doc_type, facts in DOC_TYPE_FACTS.items() if facts.origin == "derived")
        counts: dict[str, int] = dict.fromkeys(derived, 0)
        profiles: list[DroppedJudgeProfile] = []
        named = list(scopes)
        # Everything that regenerates by itself first, then the one kind that does not.
        for doc_type in sorted(derived, key=lambda held: held == "eval_judge_profile"):
            for scope_id in named:
                if doc_type == "eval_judge_profile":
                    held = self._judge_profile_runs(scope_id)
                    for profile in held:
                        log.warning(
                            "drop_derived: dropping judge profile %s from scope=%s, recorded from runs %s",
                            profile.profile_id,
                            scope_id,
                            profile.run_ids,
                        )
                    profiles += held
                    # Those read here and no other: one recorded since is of this build, and nobody was told its runs.
                    dropped = sum(1 for profile in held if self._store.delete(profile.profile_id, scope_id))
                else:
                    dropped = self._delete_every(doc_type, scope_id)
                counts[doc_type] += dropped
                if dropped:
                    log.warning("drop_derived: dropped %d %s docs from scope=%s", dropped, doc_type, scope_id)
        if profiles:
            log.warning(
                "drop_derived: %d judge profile(s) dropped; each is recorded again only by judge_profiles_record over "
                "its runs (DerivedDropped.judge_profiles)",
                len(profiles),
            )
        return DerivedDropped(counts=counts, judge_profiles=profiles)

    def _judge_profile_runs(self, scope_id: str) -> list[DroppedJudgeProfile]:
        """Each judge profile in one scope with the runs it was recorded from, read raw: no current model may read it."""
        profiles: list[DroppedJudgeProfile] = []
        for doc_id in list(self._store.iter_by_doc_type("eval_judge_profile", scope_id)):
            raw = self._store.get(doc_id, scope_id) or {}
            runs = raw.get("run_ids")
            profiles.append(
                DroppedJudgeProfile(
                    scope_id=scope_id,
                    profile_id=doc_id,
                    run_ids=[str(run) for run in runs] if isinstance(runs, list) else [],
                )
            )
        return profiles

    def _delete_every(self, doc_type: str, scope_id: str) -> int:
        """Delete every document of one type in one scope, by id, without reading any of them."""
        return sum(
            1
            for doc_id in list(self._store.iter_by_doc_type(doc_type, scope_id))
            if self._store.delete(doc_id, scope_id)
        )


@dataclass(frozen=True)
class DocumentLeftWhole:
    """A document :meth:`EvalStorage.split_stored_documents` left whole: another writer changed it each time it was read,
    so the split is to be run again."""

    scope_id: str
    doc_type: str
    doc_id: str


@dataclass(frozen=True)
class DocumentsSplit:
    """What :meth:`EvalStorage.split_stored_documents` did: a count of the documents split per type, a type with none at 0,
    and each document it left whole."""

    counts: dict[str, int]
    left_whole: list[DocumentLeftWhole]


@dataclass(frozen=True)
class DroppedJudgeProfile:
    """A judge profile :meth:`EvalStorage.drop_derived` deleted, with the runs to record it again from.

    ``run_ids`` are read raw off the deleted document (empty when it named none readable); recording again is
    ``judge_profiles_record`` over them.
    """

    scope_id: str
    profile_id: str
    run_ids: list[str]


@dataclass(frozen=True)
class DerivedDropped:
    """What :meth:`EvalStorage.drop_derived` deleted: a count per derived type, and each judge profile with its runs."""

    counts: dict[str, int]
    judge_profiles: list[DroppedJudgeProfile]


if TYPE_CHECKING:

    def _eval_storage_satisfies_every_port(storage: EvalStorage) -> None:
        """Hold :class:`EvalStorage` to each run-side port, so a drifted signature fails typecheck."""
        ports: tuple[
            JobStore,
            RunStore,
            ResultStore,
            RunRecordStore,
            DefinitionStore,
            CassetteStore,
            OutOfRunSpendStore,
            CaseSetStore,
            JudgeProfileStore,
            JobRecordStore,
            LeaseStore,
        ] = (
            storage,
            storage,
            storage,
            storage,
            storage,
            storage,
            storage,
            storage,
            storage,
            storage,
            storage,
        )
        del ports


__all__ = [
    "CaseSetStore",
    "CassetteStore",
    "DefinitionStore",
    "DerivedDropped",
    "DocumentLeftWhole",
    "DocumentsSplit",
    "DroppedJudgeProfile",
    "EvalRunScan",
    "EvalStorage",
    "JobRecordStore",
    "JobStore",
    "LeaseClock",
    "LeaseStore",
    "NonTerminalRunScan",
    "CampaignsPage",
    "RefusedRow",
    "ResultStore",
    "RunsPage",
    "RunsRead",
    "UnreadableRecordError",
    "UnreadableRunError",
    "RunRecordStore",
    "RunStore",
]
