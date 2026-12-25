"""NATS-based L3 backend proxy for agent pods.

drop-in replacement for direct asyncpg pool. routes all L3 queries
through Hub's L3 Broker via NATS request-reply. collections use
this transparently without knowing queries are proxied.

errors keep the drop-in contract where the database itself refused the statement: the asyncpg
exception a direct pool raises, rebuilt from the fields the broker forwards, for a read as for a
write. :meth:`NatsProxyL3Backend.raise_for_failed_reply` is the one home of which refusals those are,
and of the subclasses of :class:`DataLayerUnavailableError` a refusal on the pod's data version
raises; every method here raises what it raises. anything else -- a broker refusal, a timeout, an
exhausted pool, an unreachable broker -- is :class:`DataLayerUnavailableError`.

a reply that ends a commit may name the write generation the broker advanced for each switched-on
table the commit wrote, or the tables it could not advance; the proxy keeps them for the collection
that made the request (:mod:`threetears.core.backends.broker_generation`), and a reply that names
none changes nothing.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import os
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Final, Literal, NoReturn
from uuid import UUID, uuid7

import asyncpg

from threetears.core.loop_turns import STEP_ITEMS, LoopTurns, stepped
from threetears.core.backends.arrow_copy import (
    CONFLICT_COLUMNS_FIELD,
    COPY_ARROW_FIELD,
    APPEND_FIELD,
    DELETE_FIELD,
    JSON_COLUMNS_FIELD,
    ON_CONFLICT_FIELD,
    ROWS_DIGEST_FIELD,
    UPDATE_COLUMNS_FIELD,
    NO_JSON_VECTOR_DOOR,
    WRITE_ARROW_FIELD,
    WRITE_ARROW_JSON_VECTOR_FIELD,
    ArrowCopyRows,
    ArrowWriteDoorClosedError,
    arrow_copy_available,
    copy_rows_arrow,
    first_request_rows,
    framed_copy_request,
    write_request_rows,
)
from threetears.core.backends.arrow_reply import arrow_schema_text, read_reply, reply_rows
from threetears.core.backends.json_in_turns import loads_in_turns
from threetears.core.backends.broker_generation import (
    CHANGED_ROWS_FIELD,
    CLEANUP_DELETE_FIELD,
    COMMIT_LISTED_FIELD,
    COMMIT_S_MAX_FIELD,
    COMMIT_S_MIN_FIELD,
    COMMIT_SCOPES_FIELD,
    COPY_PREFIXES_FIELD,
    DELTA_FILES_FIELD,
    GENERATION_UNAVAILABLE_ERROR_CODE,
    GENERATIONS_FAILED_REPLY_FIELD,
    GENERATIONS_REPLY_FIELD,
    LOAD_LANE_FIELD,
    LOAD_WRITE_VERSION_FIELD,
    HUB_CAPABILITIES_FIELD,
    forget_reply_generations,
    named_changed_rows,
    named_commit_s_max,
    named_commit_s_min,
    named_commit_scopes,
    named_copy_prefixes,
    named_delta_files,
    named_listed_tables,
    note_load_answer,
    note_sent_request,
    refuse_cleanup_non_delete,
    stamp_fields,
    record_reply_generations,
)
from threetears.core.backends.read_bounds import read_setting_fields
from threetears.core import request_timing
from threetears.core.request_timing import built_here, note_round_trip, timed_build
from threetears.core.ddl.row_epoch import lane_record
from threetears.core.backends.protocol import (
    L3AnswerCutError,
    L3_RAIL_ROW_CAP,
    L3Page,
    LOAD_FILES_MAX_WAIT_SECONDS,
    FileLoad,
    LoadAnswer,
    LoadFile,
    LoadOutcome,
    LoadResult,
    RowcountUnreadableError,
    load_wait_seconds,
)
from threetears.core.backends.schema_sql import json_default, transport_param
from threetears.core.backends.statement_operation import is_resendable, statement_operation
from threetears.core.collections.noted_keys import (
    NotedKeysCursor,
    NotedKeysPage,
    noted_keys_cursor,
    noted_keys_cursor_wire,
)
from threetears.core.exceptions import (
    DataLayerUnavailableError,
    DataVersionNotReadyError,
    DataVersionSupersededError,
    LoadCountMismatchError,
    LoadFilesBusyError,
)
from threetears.core.utils._run_again import committing_in_parts, committing_in_parts_if_several
from threetears.core.namespaces import PLURAL_PREFIX_AGENT, build_namespace_name
from threetears.core.security.delegated_token import L3_DOOR
from threetears.core.security.door_request import (
    DOOR_PROOF_FIELD,
    DOOR_TOKEN_FIELD,
    DoorCredential,
    PopKey,
    l3_request_op,
)

# Subject comes from its own module, and the client protocol only under TYPE_CHECKING.
# `threetears.core.collections` MUST import with nats-py absent -- that is the
# whole point of the `[client]` extra, and `test_l1_surface_imports_without_the_client`
# holds it. A plain `from threetears.nats import NatsClient` triggers the package's
# lazy loader and raises at import time on an L1-only install. `subjects` pulls in
# no client, so it is safe eagerly, as is `errors`; the annotation needs no runtime
# object because this module has `from __future__ import annotations`.
from threetears.nats.errors import NoRespondersError, RequestError, RequestTimeoutError
from threetears.nats.subjects import Subject, Subjects
from threetears.observe import contain, get_logger, slow_path

if TYPE_CHECKING:
    from threetears.nats import BoundedRequester

__all__ = [
    "CONSTRAINT_VIOLATION_ERROR_CODE",
    "DATA_VERSION_NOT_READY_ERROR_CODE",
    "CHANGED_ROWS_FIELD",
    "DATA_VERSION_SUPERSEDED_ERROR_CODE",
    "GENERATIONS_FAILED_REPLY_FIELD",
    "GENERATIONS_REPLY_FIELD",
    "GENERATION_UNAVAILABLE_ERROR_CODE",
    "LOCK_NOT_AVAILABLE_ERROR_CODE",
    "NatsProxyL3Backend",
]

_logger = get_logger(__name__)

#: the thread a copy's rows are laid out on (Arrow or JSON), started here, at import: a thread's start waits for the
#: thread to run (``Thread.start``), 1-2 ms on a loaded host, which on the caller's event loop held a process's first
#: copy that much longer than every later one. One thread: a build holds the interpreter lock but for its turns, so two
#: at once would only share it
#: the roll-backs of transactions begun for a caller that was cancelled while it waited for the begin's answer
#: (:meth:`_ProxyTransaction.__aenter__`): each a task of its own, held here until it is done
_BEGUN_FOR_NO_ONE: frozenset[asyncio.Task[None]] = frozenset()


def _hold_begun(task: asyncio.Task[None]) -> None:
    """hold a roll-back task in :data:`_BEGUN_FOR_NO_ONE` until it is done, the set replaced whole each time.

    :param task: the roll-back
    :ptype task: asyncio.Task[None]
    :return: nothing
    :rtype: None
    """
    global _BEGUN_FOR_NO_ONE
    _BEGUN_FOR_NO_ONE = _BEGUN_FOR_NO_ONE | {task}
    task.add_done_callback(_forget_begun)


def _forget_begun(task: asyncio.Task[None]) -> None:
    """drop a finished roll-back from :data:`_BEGUN_FOR_NO_ONE`, replaced whole.

    :param task: the finished roll-back
    :ptype task: asyncio.Task[None]
    :return: nothing
    :rtype: None
    """
    global _BEGUN_FOR_NO_ONE
    _BEGUN_FOR_NO_ONE = _BEGUN_FOR_NO_ONE - {task}


_COPY_BUILDS: Final = ThreadPoolExecutor(max_workers=1, thread_name_prefix="l3-copy-build")
_COPY_BUILDS.submit(int).result()


async def _on_copy_thread(build: Callable[..., Any], *args: Any) -> Any:
    """``build(*args)`` on the copy build thread, in the caller's context (as ``asyncio.to_thread`` runs it), timed as
    an encode: its wait for the thread and its run (:mod:`~threetears.core.request_timing`).

    :param build: the build
    :ptype build: Callable[..., Any]
    :param args: its arguments
    :ptype args: Any
    :return: what it returns
    :rtype: Any
    """
    context = contextvars.copy_context()
    loop = asyncio.get_running_loop()
    return await timed_build(
        lambda timed: loop.run_in_executor(_COPY_BUILDS, functools.partial(context.run, timed)), build, *args
    )


#: the most bytes one ``l3.tx.copy`` request carries, whatever cap the hub announces: well under the
#: platform's 16 MiB NATS ``max_payload``, so a request never meets the broker's refusal
_COPY_REQUEST_CEILING_BYTES = 12 * 1024 * 1024


def _copy_request_budget(cap: int | None, max_payload: int | None) -> int | None:
    """the bytes one ``l3.tx.copy`` request is sized to: the cap a hub announced, under
    :data:`_COPY_REQUEST_CEILING_BYTES` and three quarters of the server's ``max_payload``; None when no cap is announced.

    :param cap: the announced request cap, or the reply cap when the hub announces none apart; None when neither
    :ptype cap: int | None
    :param max_payload: the NATS server's ``max_payload``, or None when unknown
    :ptype max_payload: int | None
    :return: the budget, or None
    :rtype: int | None
    """
    if cap is None:
        return None
    budget = min(cap, _COPY_REQUEST_CEILING_BYTES)
    if max_payload is not None:
        budget = min(budget, max_payload * 3 // 4)
    return budget


#: what an Arrow copy request's envelope may take beside its rows (its token, proof and column names), with room
#: to spare: the rows go as Arrow only when they and this fit the request's budget
_COPY_ENVELOPE_ALLOWANCE_BYTES = 64 * 1024


#: the broker's ``error_code`` for a statement the database refused with an SQLSTATE in class
#: 23 (integrity constraint violation). a reply carrying it also carries the server's fields
#: -- ``sqlstate``, ``constraint_name``, ``table_name``, ``schema_name``, ``column_name`` and,
#: optionally, ``detail`` -- from which the proxy rebuilds the asyncpg exception a direct pool
#: raises. the hub imports this name, so the two halves of the contract spell it once.
CONSTRAINT_VIOLATION_ERROR_CODE = "CONSTRAINT_VIOLATION"

#: the hub's answer to an ``l3.load_files`` request that queued on its broker replica past its pod's whole wait: nothing
#: ran (no file fetched, no row committed, no record written), and the same request may be sent again as it is. The
#: pod raises it, :class:`~threetears.core.exceptions.LoadFilesBusyError`, its answer saying nothing landed, and never
#: sends it again itself: the hub dates a request's whole-load deadline from that request's own arrival and answers
#: busy only once less than half a second of it is left, so the answer comes at the end of the pod's wait, with no time
#: left in it for a second send, and a send past the wait could commit rows after the pod stopped waiting. The caller
#: sends it again after a wait of its own. A hub before it never answers it
_LOAD_FILES_BUSY_ERROR_CODE: Final = "LOAD_FILES_BUSY"

#: what a load answered busy left in the table: nothing (no file begun, nothing committed, nothing in doubt)
_BUSY_OUTCOME: Final = LoadOutcome(
    rows_committed=0, whole_files=0, stopped_file=None, stopped_file_rows=0, rows_in_doubt=0, not_started_from=0
)

#: the broker's ``error_code`` for a statement whose ``NOWAIT`` lock another transaction holds
#: (SQLSTATE 55P03). a reply carrying it also carries that ``sqlstate``; the proxy rebuilds the
#: ``asyncpg.LockNotAvailableError`` a direct pool raises, so a caller that refuses rather than waits
#: tells the refusal from an outage by its type. the hub imports this name.
LOCK_NOT_AVAILABLE_ERROR_CODE = "LOCK_NOT_AVAILABLE"

#: SQLSTATE for "could not obtain lock" (``NOWAIT``)
_LOCK_NOT_AVAILABLE_SQLSTATE = "55P03"

#: the broker's ``error_code`` for a pod whose identity token carries a data version OLDER than
#: its space's target. fatal: the proxy raises :class:`DataVersionSupersededError` and hands it to
#: the backend's ``on_superseded`` callback first. the hub imports this name.
DATA_VERSION_SUPERSEDED_ERROR_CODE = "DATA_VERSION_SUPERSEDED"

#: the broker's ``error_code`` for a pod AT its space's target while the upgrade to that target
#: has not finished. transient: the proxy raises :class:`DataVersionNotReadyError` and the pod
#: waits. the hub imports this name.
DATA_VERSION_NOT_READY_ERROR_CODE = "DATA_VERSION_NOT_READY"

#: the broker's ``error_code`` for a request the hub replica running it shut down before finishing: the
#: replica's bound on leaving its L3 doors ran out with the request still running. Whether a write took
#: effect is unknown, so a write raises it; a read is sent again. The hub answers it
#: (``aibots.hub.broker.proxy.REPLICA_LEAVING_ERROR_CODE``); the wire value is the contract.
_REPLICA_LEAVING_ERROR_CODE = "BROKER_REPLICA_LEAVING"

#: how many times one request is sent, at most, when it may be sent again: unanswered (a hub replica
#: that received it stopped), routed to no hub, or cut off by a leaving replica. The reply bound applies
#: to each, so a request is bounded by this many of them.
_UNANSWERED_ATTEMPTS: Final = 3

#: the pause before a request is sent again, in seconds; doubled before each later attempt
_UNANSWERED_BACKOFF_SECONDS: Final = 0.2

#: a reply this long or longer is never a refusal, so it is never read for :data:`_REPLICA_LEAVING_ERROR_CODE`
_REFUSAL_REPLY_MAX_BYTES: Final = 4096

#: the SQLSTATEs with which a database refuses a transaction it asks its client to run again: 40001 (a serialization
#: conflict, YugabyteDB's answer to a contended write) and 40P01 (a deadlock). Never an outage, and never in doubt: the
#: transaction was aborted, so nothing of it landed, a refused COMMIT's too. (A request that commits several
#: transactions, a load or a batch of several statements run one by one, raises neither: ``committing_in_parts``.) Read by
#: the ``sqlstate``, whichever ``error_code`` the refusing door gives (but the two that name another refusal); a hub
#: that names no ``sqlstate`` on it is read as before
_RUN_AGAIN_SQLSTATES: Final = frozenset({"40001", "40P01"})

#: SQLSTATE class 23, integrity constraint violation: a deterministic refusal of this statement,
#: never an infrastructure fault, so it is rebuilt as its asyncpg error rather than reported as
#: unavailability.
_INTEGRITY_CONSTRAINT_CLASS = "23"

#: each violation field the broker sends, and the server-message field letter asyncpg reads it from.
_VIOLATION_FIELDS: tuple[tuple[str, str], ...] = (
    ("sqlstate", "C"),
    ("error_message", "M"),
    ("detail", "D"),
    ("constraint_name", "n"),
    ("table_name", "t"),
    ("schema_name", "s"),
    ("column_name", "c"),
)


def _raise_for_failed_reply(
    response: dict[str, Any],
    what: str,
    *,
    report_superseded: Callable[[DataVersionSupersededError], None],
) -> NoReturn:
    """raise the error a failed broker reply stands for.

    a data-version refusal is typed by its code, and only by its code: the broker answers
    :data:`DATA_VERSION_SUPERSEDED_ERROR_CODE` or :data:`DATA_VERSION_NOT_READY_ERROR_CODE`, and
    the pod must respond to the two in opposite ways -- exit, or wait -- so neither may arrive as a
    bare :class:`DataLayerUnavailableError` the caller cannot tell apart. a supersession is passed
    to ``report_superseded`` before it is raised, so the pod runtime learns of it whichever caller
    issued the refused request.

    a constraint violation -- :data:`CONSTRAINT_VIOLATION_ERROR_CODE` with a class-23
    ``sqlstate`` -- is rebuilt as the asyncpg exception a direct pool raises for that SQLSTATE
    (``UniqueViolationError`` for 23505, and so on), carrying the server's fields. this proxy is
    a drop-in for an asyncpg pool, so code that detects a duplicate with ``except
    asyncpg.UniqueViolationError`` must see the same type through the broker; reporting it as
    :class:`DataLayerUnavailableError` made every such branch dead in a broker-backed pod and
    told the caller a conflict was an outage.

    a refusal whose ``sqlstate`` asks for the transaction to be run again
    (:data:`_RUN_AGAIN_SQLSTATES`) is rebuilt too (``SerializationError``,
    ``DeadlockDetectedError``): :func:`~threetears.core.utils.retry_serialization_conflicts` runs
    its unit again on those types alone, so reported as unavailability a contended write through
    the broker stopped at its first refusal where a direct pool's was run again.

    every other failure -- including a violation code without a class-23 SQLSTATE, which is a
    broker fault rather than a statement the database refused -- stays
    :class:`DataLayerUnavailableError`.

    :param response: the parsed failed reply
    :ptype response: dict[str, Any]
    :param what: the operation that failed, for the unavailability message
    :ptype what: str
    :param report_superseded: told of a supersession before it is raised; the backend's once-only
        hand-off to its ``on_superseded`` callback
    :ptype report_superseded: Callable[[DataVersionSupersededError], None]
    :return: never returns
    :rtype: NoReturn
    :raises DataVersionSupersededError: for :data:`DATA_VERSION_SUPERSEDED_ERROR_CODE`
    :raises DataVersionNotReadyError: for :data:`DATA_VERSION_NOT_READY_ERROR_CODE`
    :raises asyncpg.IntegrityConstraintViolationError: for a well-formed constraint violation
    :raises asyncpg.LockNotAvailableError: for :data:`LOCK_NOT_AVAILABLE_ERROR_CODE` with SQLSTATE 55P03
    :raises asyncpg.SerializationError: for SQLSTATE 40001
    :raises asyncpg.DeadlockDetectedError: for SQLSTATE 40P01
    :raises DataLayerUnavailableError: for every other failed reply
    """
    error_code = response.get("error_code")
    message = f"{what} failed: {error_code or 'UNKNOWN'}: {response.get('error_message', 'no details')}"
    if error_code == DATA_VERSION_SUPERSEDED_ERROR_CODE:
        superseded = DataVersionSupersededError(message)
        report_superseded(superseded)
        raise superseded
    if error_code == DATA_VERSION_NOT_READY_ERROR_CODE:
        _logger.debug(
            "broker reported this pod's data version is not ready",
            extra={"extra_data": {"operation": what}},
        )
        raise DataVersionNotReadyError(message)
    sqlstate = response.get("sqlstate")
    if (
        response.get("error_code") == CONSTRAINT_VIOLATION_ERROR_CODE
        and isinstance(sqlstate, str)
        and sqlstate.startswith(_INTEGRITY_CONSTRAINT_CLASS)
    ):
        fields = {letter: response[name] for name, letter in _VIOLATION_FIELDS if isinstance(response.get(name), str)}
        _logger.debug(
            "broker reported a constraint violation",
            extra={
                "extra_data": {"operation": what, "sqlstate": sqlstate, "constraint": response.get("constraint_name")}
            },
        )
        raise asyncpg.PostgresError.new(fields)
    refused_lock = error_code == LOCK_NOT_AVAILABLE_ERROR_CODE and sqlstate == _LOCK_NOT_AVAILABLE_SQLSTATE
    # a reply whose code says another refusal than its SQLSTATE does contradicts itself: a broker fault
    run_again = (
        isinstance(sqlstate, str)
        and sqlstate in _RUN_AGAIN_SQLSTATES
        and error_code not in (CONSTRAINT_VIOLATION_ERROR_CODE, LOCK_NOT_AVAILABLE_ERROR_CODE)
    )
    if refused_lock or run_again:
        _logger.debug(
            "broker reported a refusal the database's own error names",
            extra={"extra_data": {"operation": what, "sqlstate": sqlstate, "error_code": error_code}},
        )
        raise asyncpg.PostgresError.new({"C": sqlstate, "M": str(response.get("error_message", ""))})
    raise DataLayerUnavailableError(message)


#: a statement binding more values than this (a multi-row write's page) has its request built and encoded
#: on a thread: each value is converted in Python and the request passes through JSON several times, tens of
#: milliseconds for a page that on the event loop held every call the process answers
_OFFLOAD_PARAMS = 256


def _offloaded(params: Sequence[Any]) -> bool:
    """whether a statement's request is built and encoded on a thread rather than the event loop.

    Counted by the values bound, an array parameter's each one of them: a key-led delete binds one array a key
    column (``= ANY($1)``), seven arrays of 1,000 keys for a table of seven key columns, and counted as seven
    parameters its 7,000 values were converted and encoded on the loop, ~5 ms a statement there (the 33,786-key
    delete's loop-timing test held the loop 5.3-7.9 ms against its 5 ms bound, 2026-11-21).

    :param params: the statement's parameters
    :ptype params: Sequence[Any]
    :return: whether it binds more than :data:`_OFFLOAD_PARAMS` values
    :rtype: bool
    """
    bound = 0
    for value in params:
        bound += len(value) if isinstance(value, (list, tuple)) else 1
        if bound > _OFFLOAD_PARAMS:
            return True
    return False


def _may_send_again(error: RequestError, *, idempotent: bool) -> bool:
    """whether a request that got no reply may be sent again.

    One no hub received (:class:`NoRespondersError`) ran nowhere, so any request may be. One that timed
    out may have run on the replica that received it before it stopped, so only a request that changes
    nothing -- a read -- may be; a write raises, and its caller's own retry decides.

    :param error: why the request got no reply
    :ptype error: RequestError
    :param idempotent: whether running the request twice is the same as running it once
    :ptype idempotent: bool
    :return: whether to send it again
    :rtype: bool
    """
    return isinstance(error, NoRespondersError) or (idempotent and isinstance(error, RequestTimeoutError))


#: the bus payload a noted-keys page is held under when the client does not know the announced one: NATS's default
_NOTED_KEYS_ASSUMED_PAYLOAD: Final = 1024 * 1024

#: how long past the statement's own bound a noted-keys page waits for its reply, in seconds
_NOTED_KEYS_GRACE_SECONDS: Final = 1.0

#: how long past a transaction's own deadline (``conn.transaction(timeout_ms=...)``) the pod waits for each of its
#: ``l3.tx.*`` replies: the two seconds every request waits past the backend's ``timeout_ms``
#: (:meth:`NatsProxyL3Backend.nats_request_bytes`), so the hub's answer -- a refusal of a request that queued past the
#: deadline included -- arrives while the pod still waits for it
_TX_REPLY_GRACE_SECONDS: Final = 2.0

#: the ``l3.tx.*`` doors whose every request writes (a copy, a key-prefix delete), and those carrying one statement,
#: which writes unless it is a select: the requests a ``CallerTransaction`` is told of before they are sent
#: (``note_sent_request``), so cleanup's delete never shares a commit with another write
_TX_WRITE_DOORS: Final = frozenset({"copy", "delete_prefixes"})
_TX_STATEMENT_DOORS: Final = frozenset({"execute", "fetchrow", "fetch"})


def _statement_verbs(query: str) -> tuple[str, ...]:
    """the row-changing verb of one statement, as its main clause's label names it (``statement_operation``); none
    for a read.

    :param query: the statement
    :ptype query: str
    :return: its verb, or nothing
    :rtype: tuple[str, ...]
    """
    operation = statement_operation(query)
    return () if operation == "select" else (operation,)


def _tx_request_verbs(door: str, payload: Mapping[str, Any]) -> tuple[str, ...]:
    """the row-changing verbs one ``l3.tx.*`` request carries: a statement's own; a copy's ``insert``, or ``delete``
    for an Arrow write of keys to delete (:data:`~threetears.core.backends.arrow_copy.DELETE_FIELD`), ``upsert`` for
    one with a conflict target; a key-prefix delete's ``delete``, and ``insert`` too for a versioned table's run
    markers (its ``epoch``).

    :param door: the door, the subject's last part
    :ptype door: str
    :param payload: the request
    :ptype payload: Mapping[str, Any]
    :return: the verbs, none for a read
    :rtype: tuple[str, ...]
    """
    if door == "copy":
        if payload.get(DELETE_FIELD) is True:
            return ("delete",)
        return ("upsert",) if payload.get(ON_CONFLICT_FIELD) else ("insert",)
    if door == "delete_prefixes":
        return ("delete", "insert") if payload.get("epoch") is not None else ("delete",)
    return _statement_verbs(str(payload.get("query", "")))


def _noted_keys_answer(response: Mapping[str, Any], table: str) -> NotedKeysPage | str:
    """an ``l3.noted_keys`` reply as a page, or as why the notes cannot say.

    :param response: the parsed reply
    :ptype response: Mapping[str, Any]
    :param table: the table asked of, for the log
    :ptype table: str
    :return: the page; ``"notes_unavailable"`` or ``"not_covered"`` as the broker answered; ``"not_covered"`` for a
        refusal or an unreadable reply, logged at WARNING
    :rtype: NotedKeysPage | str
    """
    answer = response.get("answer")
    if response.get("success", False) and answer in ("not_covered", "notes_unavailable"):
        return str(answer)
    if not response.get("success", False) or answer != "page":
        _logger.warning(
            "l3.noted_keys refused or unreadable; not covered",
            extra={
                "extra_data": {
                    "table": table,
                    "error_code": response.get("error_code"),
                    "error_message": response.get("error_message"),
                }
            },
        )
        return "not_covered"
    raw_next = response.get("next")
    return NotedKeysPage(
        keys=tuple(tuple(str(value) for value in key) for key in response.get("keys") or ()),
        columns=tuple(None if held is None else dict(held) for held in response.get("columns") or ()),
        whole_table=bool(response.get("whole_table", False)),
        next=None if raw_next is None else noted_keys_cursor(raw_next),
    )


def _cut_off_by_a_leaving_replica(reply: bytes) -> bool:
    """whether ``reply`` is the broker's :data:`_REPLICA_LEAVING_ERROR_CODE` refusal.

    :param reply: the reply's body
    :ptype reply: bytes
    :return: whether the replica running the request stopped before it finished
    :rtype: bool
    """
    if len(reply) >= _REFUSAL_REPLY_MAX_BYTES or _REPLICA_LEAVING_ERROR_CODE.encode() not in reply:
        return False
    try:
        parsed = json.loads(reply)
    except ValueError:
        return False
    return (
        isinstance(parsed, dict)
        and parsed.get("success") is False
        and parsed.get("error_code") == _REPLICA_LEAVING_ERROR_CODE
    )


def _encode_request(payload: dict[str, Any]) -> bytes:
    """encode a request payload as the proxy puts it on the bus.

    The one encoder every request goes through (:meth:`NatsProxyL3Backend.nats_request`, through
    :meth:`NatsProxyL3Backend.encode_request`, which adds the proof of possession), and so the one
    :meth:`NatsProxyL3Backend.statement_request_bytes` measures with.

    :param payload: the request payload
    :ptype payload: dict[str, Any]
    :return: the message body
    :rtype: bytes
    """
    return json.dumps(payload, default=json_default).encode("utf-8")


def _with_proof(encoded: bytes, body: Mapping[str, Any], sent: Mapping[str, Any]) -> bytes:
    """the wire bytes of ``sent``: ``body``'s encoding ``encoded``, with the proof ``sent`` adds spliced on its end.

    :meth:`DoorCredential.present` answers ``body`` with its token kept in place and the proof
    appended as the last key, so ``_encode_request(sent)`` is ``encoded`` up to its closing brace,
    then the proof field. Splicing it on skips encoding the whole body a second time -- a page of a
    thousand rows each request. Any other shape of ``sent`` is encoded whole, as before.

    :param encoded: ``_encode_request`` of the request, the bytes ``body`` was parsed from
    :ptype encoded: bytes
    :param body: ``encoded`` parsed back to JSON values
    :ptype body: Mapping[str, Any]
    :param sent: what the credential presents for ``body``
    :ptype sent: Mapping[str, Any]
    :return: the bytes ``_encode_request(sent)`` answers
    :rtype: bytes
    """
    splices = (
        DOOR_PROOF_FIELD not in body
        and list(sent) == [*body, DOOR_PROOF_FIELD]
        and sent.get(DOOR_TOKEN_FIELD) == body.get(DOOR_TOKEN_FIELD)
        and all(sent[key] is value for key, value in body.items() if key != DOOR_TOKEN_FIELD)
        and encoded.endswith(b"}")
    )
    if not splices:
        return _encode_request(dict(sent))
    # the field encoded as ``_encode_request`` encodes a one-key object, braces dropped
    field = _encode_request({DOOR_PROOF_FIELD: sent[DOOR_PROOF_FIELD]})[1:-1]
    return encoded[:-1] + b", " + field + b"}"


#: a reply longer than this has its JSON decoded and its rows read (:func:`_rows_reply`) on a worker thread taking turns
#: with the loop: a ``DELETE ... RETURNING`` of 1,000 rows of 49 columns (a megabyte) decoded in 3.5 ms and its rows
#: read in 3.1 ms more, on the loop for each statement of a 33,786-key delete (2026-11-16); this many bytes decode in
#: about a quarter of a millisecond. Measured 2026-11-16 (quiet host): a 64,602-byte reply of 64 rows read on the loop
#: in 0.59 ms against a 0.72 ms round trip to a thread, 32 KB in 0.28 ms; the loop is held no longer than about one
#: turn (0.5 ms) below this size, and a thread's round trip costs more than the read it saves
READ_ON_THREAD_BYTES: Final = 64 * 1024


def _rows_reply(
    subject: str, reply: bytes, loop: asyncio.AbstractEventLoop | None = None, keep: int | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """a reply's JSON and, when it succeeded, its rows each read as :func:`deserialize_row` reads it; pure, for a
    thread, the thread's turns taken between rows as they are decoded and as they are read.

    ``json.loads`` decodes in one C call: on a thread, a megabyte's 3.5 ms held the loop as long, under load 8.5 ms
    (2026-11-16), and first makes the whole reply text in one more (a 12 MB reply's 3-9 ms, 26-30 ms with every core
    busy, 2026-12-02). On a thread the reply is made text and decoded a piece at a time
    (:func:`~threetears.core.backends.json_in_turns.loads_in_turns`), and an ``object_hook`` brings each decoded object
    back to Python, the object itself unchanged, where the thread takes its turn.

    The reply's ``rows`` become the rows read (when any are), and the rows as decoded are freed here, on the thread
    when there is one: a 10,000-row reply's decoded rows freed as the caller dropped the reply held the loop 5 ms
    (2026-11-16).

    :param subject: the request's subject, named in the error
    :ptype subject: str
    :param reply: the reply's body
    :ptype reply: bytes
    :param loop: the caller's event loop, handed the thread's turns (:class:`LoopTurns`); None on the loop itself
    :ptype loop: asyncio.AbstractEventLoop | None
    :param keep: the most rows read, the first in the reply's order (``fetchrow``'s one); every row when None
    :ptype keep: int | None
    :return: the reply, its ``rows`` those read, and its rows read (none for a reply that did not succeed)
    :rtype: tuple[dict[str, Any], list[dict[str, Any]]]
    :raises DataLayerUnavailableError: when the reply is not JSON
    """
    turns = LoopTurns(loop) if loop is not None else None

    def decoded(value: dict[str, Any]) -> dict[str, Any]:
        if turns is not None:
            turns.take()
        return value

    try:
        # on a thread, made text and decoded a piece at a time: json.loads makes a 12 MB reply text in one C call
        response: dict[str, Any] = (
            json.loads(reply) if turns is None else loads_in_turns(reply, turns, object_hook=decoded)
        )
    except ValueError as exc:
        raise DataLayerUnavailableError(f"NATS request failed: subject={subject}: {exc}") from exc
    if not response.get("success", False):
        return response, []
    decoded_rows: list[dict[str, Any]] = response.get("rows") or []
    if keep == 0 or not decoded_rows:
        return response, []
    raw = decoded_rows if keep is None else decoded_rows[:keep]
    if turns is None:
        rows = [deserialize_row(row) for row in raw]
        response["rows"] = rows
        return response, rows
    # a turn looked at every STEP_ITEMS values, not rows: a row of 49 values read in 3 us
    every = max(1, STEP_ITEMS // max(1, len(raw[0])))
    rows = [deserialize_row(row) for row in stepped(raw, turns, every)]
    response["rows"] = rows
    del raw
    # their last holder: freed a slice a turn, a slice of rows of ``every``'s values
    while decoded_rows:
        del decoded_rows[-every:]
        turns.take()
    return response, rows


async def _read_rows_reply(
    subject: str, reply: bytes, keep: int | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """:func:`_rows_reply` of a reply, read on a worker thread taking turns with the loop when the reply is longer than
    :data:`READ_ON_THREAD_BYTES`, on the loop when shorter: every read of rows a reply answers, a transaction's
    (``tx.fetch``) and the backend's own (``fetch``, ``fetchrow``, ``fetch_page``), reads them here.

    :param subject: the request's subject, named in the error
    :ptype subject: str
    :param reply: the reply's body
    :ptype reply: bytes
    :param keep: the most rows read; every row when None
    :ptype keep: int | None
    :return: the reply, and its rows read (none for a reply that did not succeed)
    :rtype: tuple[dict[str, Any], list[dict[str, Any]]]
    :raises DataLayerUnavailableError: when the reply is not JSON
    """
    if len(reply) > READ_ON_THREAD_BYTES:
        return await asyncio.to_thread(_rows_reply, subject, reply, asyncio.get_running_loop(), keep)
    return _rows_reply(subject, reply, None, keep)


def deserialize_row(row: dict[str, Any]) -> dict[str, Any]:
    """deserialize row values returned from L3 broker proxy.

    three conversions run per row:

    - hex-encoded byte strings (``"\\xHEX"`` prefix) are restored to
      :class:`bytes`; the broker's :func:`_serialize_row` produces
      this shape for ``BYTEA`` columns
    - ``date_*`` columns arriving as ISO-8601 strings are rehydrated
      to timezone-aware :class:`datetime` instances. asyncpg returns
      ``TIMESTAMP`` values as native datetimes on direct connections,
      but when the broker round-trips them through JSON they collapse
      to strings. agent-side entity classes call ``.isoformat()`` on
      ``date_*`` fields expecting datetime objects; the normalization
      keeps their code path unchanged regardless of the backing pool
    - every other value passes through unchanged

    the date rehydration defers on parse failure (leaves value as a
    string) so columns happening to start with ``date_`` but holding
    non-ISO content do not corrupt on the wire.

    :param row: row dictionary from broker response
    :ptype row: dict[str, Any]
    :return: row with bytes + datetime values restored
    :rtype: dict[str, Any]
    """
    result: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, str) and value.startswith("\\x"):
            result[key] = bytes.fromhex(value[2:])
        elif isinstance(value, str) and key.startswith("date_") and value:
            result[key] = _parse_iso_datetime(value)
        else:
            result[key] = value
    return result


def _parse_iso_datetime(raw: str) -> Any:
    """parse an ISO-8601 string to a timezone-aware datetime.

    :func:`datetime.fromisoformat` accepts both timezone-aware
    (``"...+00:00"``, ``"...Z"``) and naive (``"..."``) forms. naive
    inputs are attached to UTC defensively so callers that expect
    ``.tzinfo is not None`` do not blow up; aware inputs pass through
    with their original offset. on parse failure the raw string is
    returned so the caller sees the payload they shipped rather than
    a silent :class:`None`.

    :param raw: candidate ISO-8601 string
    :ptype raw: str
    :return: parsed datetime or the original string on failure
    :rtype: Any
    """
    candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return raw
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


#: the operation labels whose tag reports rows affected; a broker reply without a count for one of
#: these is not a zero.
_DML_VERBS: frozenset[str] = frozenset({"INSERT", "UPDATE", "DELETE", "UPSERT"})


def check_reply_row_count(query: str, reply: Mapping[str, Any]) -> None:
    """check that a broker's reply to ``query`` says how many rows a DML statement touched.

    The reply contract for ``l3.query`` and ``l3.tx.execute``, for the broker to check before it
    replies and in its tests: a successful reply to an ``insert``, ``update``, ``delete`` or ``upsert`` carries ``row_count``,
    a non-negative integer. Without it the proxy can only answer the bare verb, and a fenced save
    raises :class:`~threetears.core.backends.protocol.RowcountUnreadableError`. A failed reply, and
    a reply to any other statement, is not checked. The statement is labelled as the proxy labels
    it, so the broker needn't know the labels.

    :param query: the SQL the reply answers
    :ptype query: str
    :param reply: the decoded reply body
    :ptype reply: Mapping[str, Any]
    :return: None
    :rtype: None
    :raises RowcountUnreadableError: a successful DML reply has no ``row_count``, or one that is not
        a non-negative integer
    """
    if not reply.get("success", False):
        return
    operation = statement_operation(query)
    if operation.upper() not in _DML_VERBS:
        return
    row_count = reply.get("row_count")
    if isinstance(row_count, bool) or not isinstance(row_count, int) or row_count < 0:
        raise RowcountUnreadableError(
            f"a successful {operation} reply must carry row_count as a non-negative integer; it carries {row_count!r}"
        )


def _format_execute_tag(operation: str, row_count: Any) -> str:
    """build an asyncpg-shape status tag for a given operation + row count.

    asyncpg conventions:

    - ``INSERT``: ``"INSERT {oid} {count}"`` with ``oid`` always 0 on
      modern postgres; we emit ``"INSERT 0 {count}"`` so splits land
      the count at index -1
    - ``UPDATE`` / ``DELETE`` / ``UPSERT``: ``"{VERB} {count}"``
    - ``SELECT`` (rare for execute): ``"SELECT {count}"``

    ``row_count`` may be ``None`` when the broker did not populate it. for a
    statement labelled ``select`` (which is also how DDL and other verbless
    statements are labelled) that reads as zero. for a DML statement --
    ``insert``, ``update``, ``delete``, ``upsert`` -- it does NOT: the tag is
    the bare verb, with no count, so :func:`~threetears.core.backends.protocol.parse_rowcount`
    raises :class:`~threetears.core.backends.protocol.RowcountUnreadableError`
    rather than a fenced update reading as a lost race. a caller that never
    reads the count is unaffected.

    :param operation: detected op verb (select/insert/update/delete/upsert)
    :ptype operation: str
    :param row_count: affected row count from the broker response
    :ptype row_count: Any
    :return: asyncpg-compatible status tag
    :rtype: str
    """
    verb = operation.upper()
    if row_count is None and verb in _DML_VERBS:
        # the statement ran and the broker did not say how many rows it touched: no count is invented
        return "INSERT" if verb == "UPSERT" else verb
    count = 0 if row_count is None else int(row_count)
    if verb == "INSERT":
        return f"INSERT 0 {count}"
    if verb == "UPSERT":
        # postgres never emits "UPSERT"; asyncpg reports INSERT for
        # ON CONFLICT DO UPDATE. preserve that convention.
        return f"INSERT 0 {count}"
    return f"{verb} {count}"


def _load_answer(response: Mapping[str, Any], files: int) -> LoadAnswer:
    """the broker's answer to an ``l3.load_files`` request, success or failure, read defensively: a count that is not
    one is read as 0 rows (as before), each file's counts as none unless the reply names exactly one count per file of
    the request, and the stopped load's outcome as none unless the reply names one whole
    (:meth:`LoadOutcome.from_wire`). A reply from a hub before a field is read as it was before it.

    :param response: the broker's reply
    :ptype response: Mapping[str, Any]
    :param files: the request's file count
    :ptype files: int
    :return: the answer
    :rtype: LoadAnswer
    """
    committed = response.get("row_count")
    rows = committed if isinstance(committed, int) and not isinstance(committed, bool) and committed >= 0 else 0
    named = response.get("files")
    each: tuple[int, ...] | None = None
    if isinstance(named, list) and len(named) == files:
        counts = [0] * files
        seen: set[int] = set()  # function-local: the indexes named, each once
        for entry in named:
            index = entry.get("index") if isinstance(entry, Mapping) else None
            loaded = entry.get("rows_loaded") if isinstance(entry, Mapping) else None
            if (
                isinstance(index, int)
                and not isinstance(index, bool)
                and 0 <= index < files
                and index not in seen
                and isinstance(loaded, int)
                and not isinstance(loaded, bool)
                and loaded >= 0
            ):
                counts[index] = loaded
                seen.add(index)
        each = tuple(counts) if len(seen) == files else None
    return LoadAnswer(rows=rows, files=each, outcome=LoadOutcome.from_wire(response.get("outcome")))


def _load_result(response: Mapping[str, Any]) -> LoadResult:
    """the :class:`LoadResult` an ``l3.load_files`` reply carries.

    :param response: the successful reply
    :ptype response: Mapping[str, Any]
    :return: the rows written, every file's and each file's
    :rtype: LoadResult
    :raises DataLayerUnavailableError: when the reply's counts are not counts
    """

    def count(value: Any, what: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise DataLayerUnavailableError(f"L3 load_files answered {what} {value!r}, which is not a count")
        return value

    files = response.get("files", [])
    if not isinstance(files, list) or not all(isinstance(entry, Mapping) for entry in files):
        raise DataLayerUnavailableError(f"L3 load_files answered files {files!r}, which is not a list of files")
    return LoadResult(
        row_count=count(response.get("row_count"), "row_count"),
        files=tuple(
            FileLoad(
                index=count(entry.get("index"), "a file index"),
                rows_loaded=count(entry.get("rows_loaded"), "rows_loaded"),
            )
            for entry in files
        ),
    )


def _uncut(response: Mapping[str, Any], query: str, what: str) -> None:
    """refuse a reply the broker cut at its row cap: a read that is not paged under the cap fails loud, never short.

    A statement that writes (an ``UPDATE ... RETURNING``) has written by the time its answer comes back cut: raising
    would hide that it ran, so its answer comes back short, said at ERROR naming the statement.

    :param response: the broker's reply
    :ptype response: Mapping[str, Any]
    :param query: the statement, its head named in the error
    :ptype query: str
    :param what: the call, for the error
    :ptype what: str
    :return: nothing
    :rtype: None
    :raises L3AnswerCutError: when the reply says ``truncated``
    """
    if response.get("truncated"):
        rows = len(response.get("rows") or ())
        if statement_operation(query) != "select":
            _logger.error(
                "%s: the L3 rail cut a writing statement's answer at %d rows; it ran, and its caller sees only those",
                what,
                rows,
                extra={"extra_data": {"rows": rows, "statement": " ".join(query.split())[:200]}},
            )
            return
        raise L3AnswerCutError(
            f"{what}: the L3 rail cut the answer at {rows} rows (its cap is {L3_RAIL_ROW_CAP}); a statement that may "
            f"match more pages under the cap: {' '.join(query.split())[:200]}",
            rows=rows,
        )


class NatsProxyL3Backend:
    """L3 backend that routes queries through NATS-based broker.

    drop-in replacement for direct asyncpg pool. collections use
    this without knowing queries are proxied through Hub.

    :ivar ns: NATS subject namespace prefix; collaborator proxies
        (``_ProxyConnection``, ``_ProxyTransaction``) read this to
        compose tx subject names
    :ivar agent_id: the agent this backend belongs to, when it belongs to one.
        Its ONLY remaining job is deriving :ivar:`default_namespace`: the broker
        reads its principal off a signed token now, so no request carries it
    :ivar default_namespace: the namespace this principal OWNS, applied to every
        query that did not name one. THE key this backend is built around -- see
        the constructor for why a principal may supply it instead of an agent id
    :ivar timeout_ms: query-side timeout threaded into outgoing
        envelopes and used to compute the NATS-level response timeout

    :param nats_client: connected NATS client wrapper, or what it is of one here (``request_raw``, ``max_payload``)
    :ptype nats_client: BoundedRequester
    :param namespace_prefix: NATS subject namespace prefix
    :ptype namespace_prefix: str
    :param agent_id: agent UUID string, or ``None`` for a principal that is not
        an agent
    :ptype agent_id: str | None
    :param default_namespace: the namespace this principal owns
    :ptype default_namespace: str | None
    :param timeout_ms: default query timeout in milliseconds
    :ptype timeout_ms: int

    :cvar accepts_scoped_reads: capability marker read by :class:`SqlL3Backend` when
        this backend is wrapped. ``True`` declares that the transport methods
        (``fetch`` / ``fetchrow`` / ``fetchval`` / ``execute``) accept ``namespace``
        and ``customer_scope`` and route them to the broker, so the wrapper forwards
        those kwargs instead of dropping them. a bare asyncpg pool does not carry the
        marker, so wrapping it is unchanged (the kwargs are dropped, as before).
    """

    #: see the class docstring -- declares the namespace + customer_scope routing
    #: capability so a wrapping SqlL3Backend forwards those kwargs rather than dropping
    #: them. capability-sniffed (``getattr(pool, "accepts_scoped_reads", False)``), never
    #: isinstance-checked: NatsProxyL3Backend does not satisfy the L3Backend protocol
    #: structurally (it omits ``fetchval``), so an isinstance gate would silently fail.
    accepts_scoped_reads: bool = True

    #: the most rows the broker answers one statement: the rail's cap, read by a wrapping
    #: :class:`SqlL3Backend` so its key-led reads know when an answer may have been cut
    rows_per_statement: int | None = L3_RAIL_ROW_CAP

    def __init__(
        self,
        nats_client: BoundedRequester,
        namespace_prefix: str,
        agent_id: str | None = None,
        default_namespace: str | None = None,
        timeout_ms: int | None = None,
        identity_token: Callable[[], str | None] | None = None,
        on_superseded: Callable[[DataVersionSupersededError], None] | None = None,
        pop_key: Callable[[], PopKey | None] | None = None,
    ) -> None:
        """initialize NatsProxyL3Backend.

        **This backend is keyed on the namespace its principal OWNS.** For an
        agent that namespace is ``agents.<agent_id>``, so passing ``agent_id``
        alone still derives it and every existing agent call site is unchanged.
        For a principal that is not an agent -- a tool pod holding its own durable
        state under the interior provider node ``tools.<provider>``, a platform
        service -- there is no id the namespace can be derived from, so it is
        supplied directly and ``agent_id`` is omitted.

        ``agent_id`` became optional rather than being removed because it is not
        dead: it is still the derivation for the overwhelmingly common case. What
        it is NOT any more is an identity. It stopped riding on the wire when the
        broker moved to reading its principal off a signed token, so nothing
        downstream sees it; deriving a default namespace is its whole remaining
        job. That is why a caller with a namespace of its own needs no id at all,
        and why passing a made-up one to satisfy the parameter -- which is what a
        sentinel id was for -- is no longer necessary.

        :param nats_client: connected :class:`~threetears.nats.NatsClient`.

            The canonical wrapper, NOT a bare nats-py client. This parameter was
            typed ``Any`` and consumed the nats-py surface directly, so callers
            holding a wrapper passed its ``.raw`` escape hatch to satisfy it --
            three sites in the agent SDK did exactly that, each with a comment
            saying it was waiting on this migration. Requests now go through
            ``request_raw``, which turns transport failures into the typed
            ``RequestTimeoutError`` / ``NoRespondersError`` / ``RequestError`` the
            rest of the platform already handles, instead of raw nats-py
            exceptions. Passing a bare nats-py client now fails at the call site
            with ``AttributeError: request_raw``, which is the intended break --
            there is no dual path. Typed by :class:`~threetears.nats.BoundedRequester`, the two things this
            backend uses of the client (``request_raw`` and ``max_payload``), which a ``NatsClient`` is.
        :ptype nats_client: BoundedRequester
        :param namespace_prefix: NATS subject namespace prefix
        :ptype namespace_prefix: str
        :param agent_id: agent UUID string, or ``None`` when this principal is
            not an agent and supplies ``default_namespace`` instead
        :ptype agent_id: str | None
        :param default_namespace: the namespace this principal owns, applied to
            every query that names none. Required when ``agent_id`` is absent
        :ptype default_namespace: str | None
        :param timeout_ms: default query timeout in milliseconds.
            sourced from THREETEARS_NATS_PROXY_TIMEOUT_MS env var if not provided (default 5000).
        :ptype timeout_ms: int | None
        :param identity_token: zero-arg PROVIDER returning this principal's CURRENT
            hub-minted identity token, forwarded on every request so the broker can
            read the principal off a signature instead of off the request body.

            A provider rather than a string, following the ``auth_token`` precedent
            on :class:`~threetears.agent.tools.server.ToolServer`: the token is
            short-lived and re-minted by the refresh loop, so a value captured at
            construction is expired within the hour and every L3 call then fails.

            ``None`` only for a caller that has no hub-minted token at all. The
            broker REFUSES such a request -- ``identity_token`` is required on its
            side and the models are ``extra="forbid"`` -- so this raises at the
            call site rather than sending a request that cannot be authorized.
        :ptype identity_token: Callable[[], str | None] | None
        :param on_superseded: called with the :class:`DataVersionSupersededError` the FIRST time
            the broker refuses this principal's data version as older than its space's target,
            immediately before that error is raised. The pod runtime passes its exit here, so
            the exit is the runtime's to own rather than whichever caller's query happened to be
            refused. At most ONCE per backend: every request in flight is refused the same way
            once a pod is superseded, and one exit is what the runtime needs. A callback that
            raises is logged and does not replace the error the caller receives. ``None`` means
            no one is told, and the error is still raised.
        :ptype on_superseded: Callable[[DataVersionSupersededError], None] | None
        :param pop_key: zero-arg PROVIDER of the key the identity token binds (its ``cnf``), read
            per request like the token. When it answers a key, every request also carries a proof
            of possession over its body (:mod:`threetears.core.security.door_request`), so the token
            is useless to anyone who lifts it from the wire. ``None``, or a provider answering
            ``None``, sends the token alone, which the broker accepts until its window closes
        :ptype pop_key: Callable[[], PopKey | None] | None
        :raises ValueError: when neither an agent id nor an owned namespace was
            supplied, so there is no namespace to send anything to
        """
        # the ``or`` is the ORIGINAL fallback, unchanged: an explicit namespace
        # wins, otherwise it is derived from the agent id. What is new is only the
        # case that was previously impossible to reach, because ``agent_id`` was
        # required -- neither supplied, and therefore no namespace to send to.
        resolved_namespace = default_namespace or (
            build_namespace_name(PLURAL_PREFIX_AGENT, agent_id) if agent_id is not None else None
        )
        if not resolved_namespace:
            # fail HERE rather than on the first query. the namespace rides on every
            # request, so a backend built without one would be refused per call --
            # an authorization-shaped error arriving nowhere near the wiring that
            # caused it.
            raise ValueError(
                "NatsProxyL3Backend needs the namespace its principal owns: pass "
                "default_namespace, or agent_id to derive it from"
            )
        self._nc = nats_client
        self.ns = namespace_prefix
        self.agent_id = agent_id
        self._identity_token = identity_token
        #: the writer's tables with a durable list of delta files, asked on each commit and load
        #: (:meth:`tell_listed_tables`); None names none, and the requests carry no such field, as before
        self._listed_tables: Callable[[], Collection[str]] | None = None
        self._pop_key = pop_key
        self._unproven_logged = False
        self._on_superseded = on_superseded
        self._superseded_reported = False
        self.default_namespace = resolved_namespace
        if timeout_ms is not None:
            self.timeout_ms = timeout_ms
        else:
            raw = os.environ.get("THREETEARS_NATS_PROXY_TIMEOUT_MS")
            self.timeout_ms = int(raw) if raw is not None else 5000
        #: the reply cap the hub last announced (``max_reply_bytes``), and the request cap when it announces one
        #: apart (``max_request_bytes``): they size a copy's requests (:meth:`_ProxyConnection.copy_budget_bytes`);
        #: None until a reply names one
        self.announced_reply_cap: int | None = None
        self.announced_request_cap: int | None = None

    async def fetch(
        self,
        query: str,
        *params: Any,
        namespace: str | None = None,
        customer_scope: UUID | None = None,
    ) -> list[dict[str, Any]]:
        """execute SELECT query and return all rows.

        :param query: parameterized SQL query
        :ptype query: str
        :param params: query parameter values
        :ptype params: Any
        :param namespace: target namespace (default: agent's private namespace)
        :ptype namespace: str | None
        :param customer_scope: conversation's hub-authenticated customer for
            the broker to clamp customer-scoped (Class-B) reads on the
            ``system.platform.rbac`` carve-out to (broker-isolation-task-01).
            ``None`` (the default) ships no scope, leaving the broker's
            behaviour for every non-rbac caller byte-for-byte unchanged.
        :ptype customer_scope: UUID | None
        :return: list of row dictionaries
        :rtype: list[dict[str, Any]]
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        response, rows = await self._query_reply(
            query, list(params), "select", namespace, customer_scope=customer_scope, keep=None
        )
        _uncut(response, query, "L3 query")
        return rows

    async def hub_capabilities(self) -> frozenset[str]:
        """what the hub's broker says it can do: the capability names its ``l3.query`` reply carries
        (:data:`~threetears.core.backends.broker_generation.HUB_CAPABILITIES_FIELD`), asked with a read that touches
        no table. A broker built before the field answers none.

        :return: the capability names
        :rtype: frozenset[str]
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        response = await self._send_query("SELECT 1 AS one", [], "select", None)
        named = response.get(HUB_CAPABILITIES_FIELD) or ()
        return frozenset(str(name) for name in named)

    async def fetch_arrow(
        self,
        query: str,
        *params: Any,
        types: Mapping[str, Any],
        namespace: str | None = None,
    ) -> Any:
        """execute a SELECT and answer its rows as one Arrow table: the rows :meth:`fetch` answers, never made
        Python objects.

        The reply's bytes are parsed by Arrow's JSON reader on a thread, which lets go of the interpreter lock
        while it parses (:func:`~threetears.core.backends.arrow_reply.reply_rows`), so neither the event loop nor
        any other thread waits on a reply's rows. It asks the hub for the rows as Arrow (:meth:`_arrow_reply`): a hub
        that answers so sends an IPC stream, read in place with no parse; an older one answers JSON. ``types`` names each column the statement selects and its Arrow
        type, in order, as the reply's JSON carries it
        (:func:`~threetears.core.collections.complete_copy.rail_arrow_types`); ``table.to_pylist()`` equals what
        :meth:`fetch` answers for the same reply. A read only: the rail's cap and paging are the caller's, as
        with :meth:`fetch` (:func:`~threetears.core.keyset.keyset_arrow_pages`). Needs ``pyarrow``.

        :param query: parameterized SQL query, a SELECT
        :ptype query: str
        :param params: query parameter values
        :ptype params: Any
        :param types: column name -> its Arrow type, every column selected, in order
        :ptype types: Mapping[str, pyarrow.DataType]
        :param namespace: target namespace (default: this principal's own)
        :ptype namespace: str | None
        :return: the rows
        :rtype: pyarrow.Table
        :raises ValueError: when the statement is not a SELECT
        :raises ReplyNotArrowError: when a value is not of its column's type
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        if statement_operation(query) != "select":
            raise ValueError("fetch_arrow reads: its statement is a SELECT")
        reply, parsed = await self._arrow_reply(query, params, types, namespace)
        if not parsed.success:
            self._raise_for_failed_arrow(reply, parsed)
        if parsed.truncated:
            raise L3AnswerCutError(
                f"L3 query: the L3 rail cut the answer at {parsed.rows.num_rows} rows (its cap is {L3_RAIL_ROW_CAP}); "
                f"a statement that may match more pages under the cap: {' '.join(query.split())[:200]}",
                rows=parsed.rows.num_rows,
            )
        return parsed.rows

    async def fetch_page(self, query: str, *params: Any, namespace: str | None = None) -> L3Page:
        """a keyset page's SELECT: its rows, whether the broker cut them, and its reply's bytes.

        :meth:`fetch` refuses a cut answer; a keyset read takes one, because its rows are the statement's first
        in key order, and sizes its next page to the cap the reply announces (:mod:`threetears.core.keyset`).

        :param query: parameterized SQL query, a SELECT
        :ptype query: str
        :param params: query parameter values
        :ptype params: Any
        :param namespace: target namespace (default: this principal's own)
        :ptype namespace: str | None
        :return: the page
        :rtype: L3Page
        :raises ValueError: when the statement is not a SELECT
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        if statement_operation(query) != "select":
            raise ValueError("fetch_page reads: its statement is a SELECT")
        payload = self._query_payload(query, list(params), "select", namespace)
        subject = Subjects.l3_query(namespace=self.ns).path
        reply = await self.nats_request_bytes(subject, payload, idempotent=is_resendable(query))
        response, rows = await _read_rows_reply(subject, reply)
        if not response.get("success", False):
            self.raise_for_failed_reply(response, "L3 query")
        record_reply_generations(response, ends_write=False)
        return L3Page(
            rows=rows,
            truncated=bool(response.get("truncated")),
            reply_bytes=len(reply),
            reply_cap=self.remember_reply_cap(response.get("max_reply_bytes")),
        )

    @property
    def broker_max_payload(self) -> int | None:
        """the largest message the NATS server takes, as its connection says; None when it has not said.

        :return: the server's ``max_payload``, or None
        :rtype: int | None
        """
        payload = getattr(self._nc, "max_payload", None)
        if isinstance(payload, int) and not isinstance(payload, bool) and payload > 0:
            return payload
        return None

    def remember_reply_cap(self, cap: Any) -> int | None:
        """keep the reply cap a reply announced, for sizing later requests; the cap, or None when it named none.

        :param cap: the reply's ``max_reply_bytes``
        :ptype cap: Any
        :return: the cap, when a positive integer
        :rtype: int | None
        """
        if not isinstance(cap, int) or isinstance(cap, bool) or cap <= 0:
            return None
        self.announced_reply_cap = cap
        return cap

    async def fetch_arrow_page(
        self, query: str, *params: Any, types: Mapping[str, Any], namespace: str | None = None
    ) -> L3Page:
        """:meth:`fetch_page`, its rows one Arrow table as :meth:`fetch_arrow` reads them.

        :param query: parameterized SQL query, a SELECT
        :ptype query: str
        :param params: query parameter values
        :ptype params: Any
        :param types: column name -> its Arrow type, every column selected, in order
        :ptype types: Mapping[str, pyarrow.DataType]
        :param namespace: target namespace (default: this principal's own)
        :ptype namespace: str | None
        :return: the page, its rows a ``pyarrow.Table``
        :rtype: L3Page
        :raises ValueError: when the statement is not a SELECT
        :raises ReplyNotArrowError: when a value is not of its column's type
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        if statement_operation(query) != "select":
            raise ValueError("fetch_arrow_page reads: its statement is a SELECT")
        reply, parsed = await self._arrow_reply(query, params, types, namespace)
        if not parsed.success:
            self._raise_for_failed_arrow(reply, parsed)
        # the broker cuts by the bytes of its JSON reply: an Arrow reply says what they would be
        reply_bytes = len(reply) if parsed.json_bytes is None else parsed.json_bytes
        return L3Page(
            rows=parsed.rows,
            truncated=parsed.truncated,
            reply_bytes=reply_bytes,
            reply_cap=self.remember_reply_cap(parsed.reply_cap),
        )

    async def _arrow_reply(
        self, query: str, params: Sequence[Any], types: Mapping[str, Any], namespace: str | None
    ) -> tuple[bytes, Any]:
        """send a SELECT asking for its rows as Arrow, and read the reply on a thread, whichever form it came in.

        The request carries ``reply_format: "arrow"`` and the schema of ``types`` (``arrow_schema``). A hub that
        answers Arrow sends the rows as an IPC stream behind a JSON envelope
        (``L3ARROW1``), read in place; an older hub, a refusal,
        and rows not of ``types`` come as JSON, read as before (:func:`reply_rows`). No announcement is needed: an
        older hub ignores the two fields.

        :param query: the SELECT
        :ptype query: str
        :param params: its parameters
        :ptype params: Sequence[Any]
        :param types: column name -> its Arrow type, every column selected, in order
        :ptype types: Mapping[str, pyarrow.DataType]
        :param namespace: target namespace
        :ptype namespace: str | None
        :return: the reply's bytes, and its parse
        :rtype: tuple[bytes, Any]
        """
        payload = self._query_payload(query, list(params), "select", namespace)
        payload["reply_format"] = "arrow"
        payload["arrow_schema"] = arrow_schema_text(types)
        reply = await self.nats_request_bytes(
            Subjects.l3_query(namespace=self.ns).path, payload, idempotent=is_resendable(query)
        )
        # reply_rows looked up here, at the call: the JSON parse is this module's
        parsed = await asyncio.to_thread(read_reply, reply, types, reply_rows)
        return reply, parsed

    def _raise_for_failed_arrow(self, reply: bytes, parsed: Any) -> NoReturn:
        """raise a failed read's error as :meth:`fetch` raises it: from an Arrow reply's envelope, or the JSON.

        :param reply: the reply's bytes
        :ptype reply: bytes
        :param parsed: its parse (:func:`~threetears.core.backends.arrow_reply.read_reply`)
        :ptype parsed: Any
        :return: never
        :rtype: NoReturn
        :raises DataLayerUnavailableError: always, or what the failure names
        """
        if parsed.envelope is not None:
            self.raise_for_failed_reply(parsed.envelope, "L3 query")
        # a refusal is a short reply: decoded as every other is, and raised as fetch raises it
        try:
            response: dict[str, Any] = json.loads(reply)
        except ValueError as exc:
            raise DataLayerUnavailableError(f"L3 query: an unreadable reply: {exc}") from exc
        self.raise_for_failed_reply(response, "L3 query")

    async def fetchrow(
        self,
        query: str,
        *params: Any,
        namespace: str | None = None,
        customer_scope: UUID | None = None,
    ) -> dict[str, Any] | None:
        """execute SELECT query and return first row.

        :param query: parameterized SQL query
        :ptype query: str
        :param params: query parameter values
        :ptype params: Any
        :param namespace: target namespace
        :ptype namespace: str | None
        :param customer_scope: conversation customer for the broker to clamp
            Class-B reads to (broker-isolation-task-01); ``None`` ships no
            scope. see :meth:`fetch`.
        :ptype customer_scope: UUID | None
        :return: first row dictionary or None
        :rtype: dict[str, Any] | None
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        # the first row alone: a cut answer still carries it
        _response, rows = await self._query_reply(
            query, list(params), "select", namespace, customer_scope=customer_scope, keep=1
        )
        return rows[0] if rows else None

    async def fetchval(
        self,
        query: str,
        *params: Any,
        namespace: str | None = None,
        customer_scope: UUID | None = None,
    ) -> Any:
        """execute SELECT query and return first column of first row (scalar).

        mirrors asyncpg's :meth:`Connection.fetchval`: the value of the first column
        of the first row, or ``None`` when the result is empty. completes the
        :class:`~threetears.core.backends.protocol.L3Backend` transport surface (the
        protocol requires ``fetchval``; this backend previously omitted it, so it did
        not structurally conform despite the protocol docstring claiming it does).

        :param query: parameterized SQL query
        :ptype query: str
        :param params: query parameter values
        :ptype params: Any
        :param namespace: target namespace
        :ptype namespace: str | None
        :param customer_scope: conversation customer for the broker to clamp
            Class-B reads to (broker-isolation-task-01); ``None`` ships no
            scope. see :meth:`fetch`.
        :ptype customer_scope: UUID | None
        :return: first column of first row, or None when no rows
        :rtype: Any
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        row = await self.fetchrow(query, *params, namespace=namespace, customer_scope=customer_scope)
        result = next(iter(row.values())) if row else None
        return result

    async def execute(
        self,
        query: str,
        *params: Any,
        namespace: str | None = None,
    ) -> str:
        """execute INSERT/UPDATE/DELETE and return an asyncpg-shape tag.

        asyncpg's :meth:`Connection.execute` returns a status string
        of the shape ``"INSERT 0 1"`` / ``"UPDATE 3"`` /
        ``"DELETE 2"``. collection implementations in agent-workspace,
        agent-tools, and agent-memory all parse the final integer via
        ``int(result.split()[-1])``. the previous proxy implementation
        returned a bare ``int``, which silently crashed every one of
        those callers with ``'int' has no attribute 'split'`` the
        moment a real workspace_create / context-item write landed in
        production. the fix aligns the return shape with asyncpg so
        collections behave identically whether the pool is a real
        asyncpg pool or this proxy.

        :param query: parameterized SQL query
        :ptype query: str
        :param params: query parameter values
        :ptype params: Any
        :param namespace: target namespace
        :ptype namespace: str | None
        :return: asyncpg-style status tag (e.g. ``"UPDATE 3"``)
        :rtype: str
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        operation = statement_operation(query)
        response = await self._send_query(query, list(params), operation, namespace)
        return _format_execute_tag(operation, response.get("row_count"))

    async def truncate(self, table: str, *, namespace: str | None = None, reason: str | None = None) -> None:
        """empty one of this principal's tables: the ``l3.truncate`` request, outside any transaction.

        the broker runs ``TRUNCATE TABLE`` alone, under the database's DDL lock, and only for a
        declared table of the caller's own data space; ``table`` is named as a statement names it,
        and ``namespace`` is bound as it is for ``l3.query``. ``TRUNCATE`` fires no row trigger, so
        a reply naming the generation the broker advanced for the table is kept as a write's is
        (:func:`~threetears.core.backends.broker_generation.record_reply_generations`). an empty
        table is not an error.

        :param table: the table to empty
        :ptype table: str
        :param namespace: target namespace (default: this principal's own)
        :ptype namespace: str | None
        :param reason: ``"reset"`` for an operator's reset: the request names it, and the broker's epoch record too
        :ptype reason: str | None
        :return: nothing
        :rtype: None
        :raises DataLayerUnavailableError: when the broker does not answer, on a failed reply, or as
            :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        payload = self._truncate_payload(table, namespace)
        if reason is not None:
            payload["reason"] = reason
        named = named_delta_files()
        if named:
            # a reset's file, saved before the request (the clear alone, the empty prefix): a broker that knows the field
            # names it in the reset's record, as for a commit's (DELTA_FILES_FIELD); one that does not ignores it, and its
            # record names none, read as before (expand only)
            payload[DELTA_FILES_FIELD] = named
        subject = Subjects.l3_truncate(namespace=self.ns).path
        response = await self.nats_request(subject, payload)
        if not response.get("success", False):
            self.raise_for_failed_reply(response, "L3 truncate")
        record_reply_generations(response, ends_write=True)

    def _truncate_payload(self, table: str, namespace: str | None) -> dict[str, Any]:
        """the ``l3.truncate`` request for ``table``.

        :param table: the table to empty
        :ptype table: str
        :param namespace: target namespace
        :ptype namespace: str | None
        :return: the request payload
        :rtype: dict[str, Any]
        """
        return {
            "correlation_id": str(uuid7()),
            "identity_token": self.forwarded_identity_token(),
            "namespace": namespace or self.default_namespace,
            "table": table,
            "timeout_ms": self.timeout_ms,
        }

    async def noted_keys(
        self,
        table: str,
        *,
        noted_between: tuple[datetime, datetime],
        cursor: NotedKeysCursor | None,
        limit: int,
        max_bytes: int,
    ) -> NotedKeysPage | str:
        """a page of the keys one of this principal's tables' change notes name in a commit's bracket: ``l3.noted_keys``.

        For a keys-unknown epoch record whose commit named too many rows to record
        (:attr:`~threetears.core.collections.epoch_change.EpochChange.noted_between`). The broker reads the notes of
        ``table`` in the caller's own schema, of that schema's tenant only, a page at a time
        (:func:`~threetears.core.collections.change_notes.noted_keys_page`). A page holds at most ``max_bytes`` of
        keys, and at most half the payload the bus announces, so its reply always fits one message.

        Never raises for a broker that cannot answer: no broker answering the door (a hub built before it), no
        answer within the backend's bound, or a refusal, is ``"not_covered"``, logged at WARNING; the registry is
        then behind on the table and asks again on its next pass.

        :param table: the table, as a statement names it
        :ptype table: str
        :param noted_between: the commit's bracket, on the database's clock
        :ptype noted_between: tuple[datetime, datetime]
        :param cursor: where the last page ended; ``None`` for the first
        :ptype cursor: NotedKeysCursor | None
        :param limit: the most notes a page reads
        :ptype limit: int
        :param max_bytes: the most bytes of keys a page holds
        :ptype max_bytes: int
        :return: the page; ``"notes_unavailable"`` when the database holds no ring; ``"not_covered"`` otherwise
        :rtype: NotedKeysPage | str
        """
        announced = self._nc.max_payload
        payload: dict[str, Any] = {
            "correlation_id": str(uuid7()),
            "identity_token": self.forwarded_identity_token(),
            "namespace": self.default_namespace,
            "table": table,
            "noted_between": [noted_between[0].isoformat(), noted_between[1].isoformat()],
            "cursor": None if cursor is None else noted_keys_cursor_wire(cursor),
            "limit": limit,
            "max_bytes": min(max_bytes, (announced or _NOTED_KEYS_ASSUMED_PAYLOAD) // 2),
            "timeout_ms": self.timeout_ms,
        }
        subject = Subjects.l3_noted_keys(namespace=self.ns).path
        try:
            # a page is one indexed read the broker answers within the statement's bound: a second past it is
            # long enough, and a hub that never answers costs the catch-up pass a few seconds, never a hang
            response = await self.nats_request(
                subject, payload, timeout_s=self.timeout_ms / 1000 + _NOTED_KEYS_GRACE_SECONDS, idempotent=True
            )
        except DataLayerUnavailableError as exc:
            _logger.warning(
                "l3.noted_keys got no answer: the broker has no such door, or did not answer; not covered",
                extra={"extra_data": {"table": table, "error": str(exc)}},
            )
            return "not_covered"
        return _noted_keys_answer(response, table)

    async def load_files(
        self,
        table: str,
        files: Sequence[LoadFile],
        *,
        columns: Sequence[str],
        constants: Mapping[str, Any],
        rows_per_transaction: int,
        timeout_ms: int,
        namespace: str | None = None,
        key_prefixes: Sequence[Mapping[str, Any]] | None = None,
        lane: str | None = None,
        write_version: int | None = None,
    ) -> LoadResult:
        """load one of this principal's tables from files: the ``l3.load_files`` request.

        under a ``ScopeEpochs`` writer lane (``lane``, with its ``write_version``) the request names both
        (:data:`~threetears.core.backends.broker_generation.LOAD_LANE_FIELD`,
        :data:`~threetears.core.backends.broker_generation.LOAD_WRITE_VERSION_FIELD`) and goes on
        ``l3.load_lane_files`` instead, whose broker touches the load's scopes on the lane's marks. a hub before lanes
        serves no such subject, so the request is refused there (no responder, or the subject not granted), never
        loaded with its scopes stamped as the default lane's (``Subjects.l3_load_lane_files``' why).

        outside any transaction. the broker fetches each file's URL itself (a presigned GET of the
        pod's own warehouse export), reads its parquet, and copies the rows with ``COPY`` into ``table`` --
        a declared table of the caller's own data space -- committing every
        ``rows_per_transaction`` rows, so the rows never cross the bus. ``constants`` supply a
        column no file holds; their values cross as a statement's parameters do
        (:func:`~threetears.core.backends.schema_sql.transport_param`). insert-only: a key already
        held fails the load, raised as the ``asyncpg.UniqueViolationError`` a direct pool raises.

        the load runs for as long as its transactions take, far past one statement's bound, so the
        request waits ``timeout_ms`` for each transaction the files need (each file's rows over
        ``rows_per_transaction``, rounded up; a file with no rows still one, for its fetch), plus
        two seconds' grace (:func:`~threetears.core.backends.protocol.load_wait_seconds`). a request
        whose wait would pass :data:`~threetears.core.backends.protocol.LOAD_FILES_MAX_WAIT_SECONDS`
        is refused before anything is sent, never sent with a shorter wait (the pod would give up
        while the broker kept committing);
        :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.load_files` cuts a
        load into requests that fit (:func:`~threetears.core.backends.protocol.load_requests`), so
        this refusal is the guard for a caller of the store itself. the request's start is logged with its wait, and a reply
        that never comes is logged as a load the broker may have lost or may still be running.

        the broker fetches only a presigned ``https`` URL of a file of the caller's own recorded
        export, and refuses the request otherwise
        (:class:`~threetears.core.backends.protocol.LoadingStore` states the rule in full).

        a reply naming the generation the broker advanced for the table is kept as a write's is
        (:func:`~threetears.core.backends.broker_generation.record_reply_generations`). the reply's
        count is held to the files' own: a load that wrote any other number of rows is raised.

        :param table: the table
        :ptype table: str
        :param files: the files, in order
        :ptype files: Sequence[LoadFile]
        :param columns: the table's columns each file supplies
        :ptype columns: Sequence[str]
        :param constants: column -> the value every row takes for it
        :ptype constants: Mapping[str, Any]
        :param rows_per_transaction: the most rows one committed transaction writes
        :ptype rows_per_transaction: int
        :param timeout_ms: the broker's bound on each transaction, in milliseconds
        :ptype timeout_ms: int
        :param namespace: target namespace (default: this principal's own)
        :ptype namespace: str | None
        :param key_prefixes: the key prefixes the load's rows fall in: the request names them (``key_prefixes``), and
            the broker's epoch record too, so a follower reads each as a key range
        :ptype key_prefixes: Sequence[Mapping[str, Any]] | None
        :param lane: the writer lane the load writes in; None for the default lane (``l3.load_files``, as ever)
        :ptype lane: str | None
        :param write_version: the lane's write in progress; required with ``lane``
        :ptype write_version: int | None
        :return: the rows written, every file's and each file's
        :rtype: LoadResult
        :raises ValueError: when no column is named, ``rows_per_transaction`` or ``timeout_ms`` is
            under one, or the load's wait would pass ``LOAD_FILES_MAX_WAIT_SECONDS``; when ``lane`` is not a
            lane's name or comes without ``write_version``
        :raises asyncpg.UniqueViolationError: when a row names a key the table already holds
        :raises DataLayerUnavailableError: if the broker refuses or does not answer (a hub before lanes, for a lane's
            load); :class:`~threetears.core.exceptions.LoadFilesBusyError` (one) if it answers ``LOAD_FILES_BUSY``: the
            request queued past its wait and nothing ran, so the caller may send it again after a wait of its own;
            :class:`~threetears.core.exceptions.LoadCountMismatchError` (one) if it answers a count other than the
            files', carrying each file's declared and committed rows
        """
        if lane is not None:
            lane_record(lane)
            if write_version is None:
                raise ValueError(
                    f"{table}: a load under lane {lane!r} names the lane's write in progress (write_version)"
                )
        payload = self._load_files_payload(
            table,
            files,
            columns=columns,
            constants=constants,
            rows_per_transaction=rows_per_transaction,
            timeout_ms=timeout_ms,
            namespace=namespace,
        )
        if key_prefixes:
            payload["key_prefixes"] = [
                {column: transport_param(value) for column, value in prefix.items()} for prefix in key_prefixes
            ]
        # the writer's listed tables: the broker keeps the load's records of them until each list holds them (T7b)
        self.name_listed_tables(payload)
        named = named_delta_files()
        if named:
            # saved before this request (a table that opts in to delta files): the broker names it in the epoch record
            # it writes for the load, as for a commit's (DELTA_FILES_FIELD)
            payload[DELTA_FILES_FIELD] = named
            copied = named_copy_prefixes()
            if copied:
                # the load's last request (SchemaBackedCollection.load_files): the key prefixes the load drops from the
                # copy only, and its reach. The broker runs no statement for them, and names them on the request's
                # record (EpochChange.copy_prefixes) only when every transaction of the request committed
                payload[COPY_PREFIXES_FIELD] = {table: dict(entry) for table, entry in copied.items()}
        if lane is None:
            subject = Subjects.l3_load_files(namespace=self.ns).path
        else:
            payload[LOAD_LANE_FIELD] = lane
            payload[LOAD_WRITE_VERSION_FIELD] = write_version
            subject = Subjects.l3_load_lane_files(namespace=self.ns).path
        wait = load_wait_seconds(files, rows_per_transaction=rows_per_transaction, timeout_ms=timeout_ms)
        if wait > LOAD_FILES_MAX_WAIT_SECONDS:
            raise ValueError(
                f"{table}: a load of {len(files)} files and {sum(file.rows for file in files)} rows can take "
                f"{wait:.0f} s at {timeout_ms} ms a transaction of {rows_per_transaction} rows, past the "
                f"{LOAD_FILES_MAX_WAIT_SECONDS} s a pod waits for one l3.load_files reply; send it as several "
                f"requests (load_requests), as SchemaBackedCollection.load_files does"
            )
        detail = {
            "table": table,
            "namespace": payload["namespace"],
            "files": len(files),
            "rows": sum(file.rows for file in files),
            "wait_s": wait,
            **({} if lane is None else {"lane": lane}),
        }
        _logger.info("l3.load_files sent; waiting for the broker's reply", extra={"extra_data": detail})
        try:
            response = await self.nats_request(subject, payload, timeout_s=wait)
        except DataLayerUnavailableError:
            _logger.error(
                "l3.load_files got no reply within its wait: the broker may have lost it (a restart) or may "
                "still be loading; rows it committed stay committed"
                + (
                    ""
                    if lane is None
                    else "; or, for a lane's load, the hub predates lanes and serves no l3.load_lane_files (nothing "
                    "was loaded: upgrade the hub)"
                ),
                extra={"extra_data": detail},
            )
            raise
        # the broker answered, success or failure: it owns the request's epoch record (a failure that committed rows
        # names the request's delta file unconfirmed), and the caller is told the rows it committed, each file's, and,
        # from a hub that names it, exactly what of a stopped request landed
        answer = _load_answer(response, len(files))
        if response.get("error_code") == _LOAD_FILES_BUSY_ERROR_CODE and answer.outcome is None and not answer.rows:
            # the hub's word for nothing ran: no row landed and no record names the request
            answer = LoadAnswer(rows=0, files=answer.files, outcome=_BUSY_OUTCOME)
        note_load_answer(answer.rows, files=answer.files, outcome=answer.outcome)
        if not response.get("success", False):
            if response.get("error_code") == _LOAD_FILES_BUSY_ERROR_CODE:
                _logger.warning(
                    "l3.load_files answered busy: it queued on its broker past its wait and nothing ran; raised for the "
                    "caller to send again",
                    extra={"extra_data": detail},
                )
                raise LoadFilesBusyError(
                    f"L3 load_files of {table!r} answered LOAD_FILES_BUSY: nothing ran (no file fetched, no row "
                    f"committed); the same request may be sent again: {response.get('error_message', '')}"
                )
            # the database refused ONE of the request's transactions; those before it stay committed, so the request
            # is not the unit that may be run again, and must not read as one
            with committing_in_parts("L3 load_files"):
                self.raise_for_failed_reply(response, "L3 load_files")
        record_reply_generations(response, ends_write=True)
        result = _load_result(response)
        expected = sum(file.rows for file in files)
        if result.row_count != expected:
            # each file's counts on the error, so the files that landed whole are told apart from the ones in question
            raise LoadCountMismatchError(
                f"L3 load_files of {table!r} answered {result.row_count} rows; its files hold {expected}",
                declared=tuple(file.rows for file in files),
                committed=answer.files or (),
                rows=result.row_count,
            )
        return result

    def _load_files_payload(
        self,
        table: str,
        files: Sequence[LoadFile],
        *,
        columns: Sequence[str],
        constants: Mapping[str, Any],
        rows_per_transaction: int,
        timeout_ms: int,
        namespace: str | None,
    ) -> dict[str, Any]:
        """the ``l3.load_files`` request.

        :param table: the table
        :ptype table: str
        :param files: the files
        :ptype files: Sequence[LoadFile]
        :param columns: the columns each file supplies
        :ptype columns: Sequence[str]
        :param constants: column -> the value every row takes
        :ptype constants: Mapping[str, Any]
        :param rows_per_transaction: rows per committed transaction
        :ptype rows_per_transaction: int
        :param timeout_ms: the bound on each transaction
        :ptype timeout_ms: int
        :param namespace: target namespace
        :ptype namespace: str | None
        :return: the request payload
        :rtype: dict[str, Any]
        :raises ValueError: when no column is named, or ``rows_per_transaction`` or ``timeout_ms`` is
            under one
        """
        if not columns:
            raise ValueError(f"{table}: a load names the columns its files supply; none were named")
        if rows_per_transaction < 1:
            raise ValueError(f"{table}: rows_per_transaction must be at least 1, got {rows_per_transaction}")
        if timeout_ms < 1:
            raise ValueError(f"{table}: timeout_ms must be at least 1, got {timeout_ms}")
        # a load inserts rows: never marked cleanup's (cleanup_write_refusal)
        refuse_cleanup_non_delete(("insert",))
        return {
            "correlation_id": str(uuid7()),
            "identity_token": self.forwarded_identity_token(),
            "namespace": namespace or self.default_namespace,
            "table": table,
            "columns": list(columns),
            "constants": {column: transport_param(value) for column, value in constants.items()},
            "files": [{"url": file.url, "rows": file.rows} for file in files],
            "format": "parquet",
            "rows_per_transaction": rows_per_transaction,
            "timeout_ms": timeout_ms,
            # a load of a table that stamps carries its one stamp: the broker commits the load, so its records name it
            **stamp_fields(),
        }

    def tell_listed_tables(self, listed: Callable[[], Collection[str]] | None) -> None:
        """name, on each commit and load this backend sends, the writer's tables that have a durable list of delta files
        (:data:`~threetears.core.backends.broker_generation.COMMIT_LISTED_FIELD`): the broker appends those tables'
        records kept until the list holds them (plan 2 T7b; the owner's ruling). The writer hands in its fold's
        :meth:`~threetears.core.collections.delta_fold.DeltaFolds.listed_tables`; ``None`` stops naming them.

        :param listed: asked on each request for the table names; never cached, so a table the fold starts listing is
            named from the next commit on
        :ptype listed: Callable[[], Collection[str]] | None
        :return: None
        :rtype: None
        """
        self._listed_tables = listed

    def name_listed_tables(self, payload: dict[str, Any]) -> None:
        """put the writer's listed tables on ``payload`` (:meth:`tell_listed_tables`, and any named in this context by
        :func:`~threetears.core.backends.broker_generation.naming_listed_tables`); nothing when none is, so the request
        is byte for byte as before.

        :param payload: a commit's or a load's request
        :ptype payload: dict[str, Any]
        :return: None
        :rtype: None
        """
        named = set(named_listed_tables())
        if self._listed_tables is not None:
            named.update(self._listed_tables())
        if named:
            payload[COMMIT_LISTED_FIELD] = sorted(named)

    def forwarded_identity_token(self) -> str:
        """the CURRENT hub-minted identity token to forward on an L3 request.

        Read through the provider on EVERY call, never cached: the token is
        short-lived and re-minted by the refresh loop, so a value captured once is
        expired within the hour.

        :return: the caller's current identity token
        :rtype: str
        :raises DataLayerUnavailableError: if no provider was supplied, or it
            returned nothing
        """
        if self._identity_token is None:
            raise DataLayerUnavailableError(
                "NatsProxyL3Backend was built with no identity_token provider, so it cannot "
                "prove who it is. The L3 broker reads the principal off a verified token and "
                "refuses a request without one; failing here names the wiring gap instead of "
                "sending a request that cannot be authorized."
            )
        token = self._identity_token()
        if not token:
            raise DataLayerUnavailableError(
                "the identity_token provider returned an empty token. The handshake has not "
                "completed or its result was not threaded through; an empty token is refused "
                "by the broker exactly as a missing one is."
            )
        return token

    def raise_for_failed_reply(self, response: dict[str, Any], what: str) -> NoReturn:
        """raise the error a failed broker reply stands for, telling the runtime of a supersession.

        the ONE failure path for every reply this backend and its connection and transaction
        proxies read, so a data-version refusal on any of them -- a query, a batch, ``tx.begin``,
        a statement inside a transaction, ``tx.commit`` -- is typed the same way and reaches the
        ``on_superseded`` callback the same way.

        :param response: the parsed failed reply
        :ptype response: dict[str, Any]
        :param what: the operation that failed, for the error message
        :ptype what: str
        :return: never returns
        :rtype: NoReturn
        :raises DataVersionSupersededError: when the broker refuses this principal's data version
            as older than its space's target
        :raises DataVersionNotReadyError: when the broker refuses it as current but not yet applied
        :raises asyncpg.IntegrityConstraintViolationError: for a well-formed constraint violation
        :raises asyncpg.LockNotAvailableError: for a ``NOWAIT`` lock another transaction holds
        :raises asyncpg.SerializationError: for a refusal with SQLSTATE 40001
        :raises asyncpg.DeadlockDetectedError: for a refusal with SQLSTATE 40P01
        :raises DataLayerUnavailableError: for every other failed reply
        """
        _raise_for_failed_reply(response, what, report_superseded=self._report_superseded)

    def _report_superseded(self, error: DataVersionSupersededError) -> None:
        """hand the first supersession to ``on_superseded``, once, and never let it mask the error.

        :param error: the error about to be raised
        :ptype error: DataVersionSupersededError
        :return: nothing
        :rtype: None
        """
        if self._superseded_reported:
            return
        self._superseded_reported = True
        _logger.error(
            "broker refused this principal's data version as superseded; the pod must be replaced",
            extra={"extra_data": {"namespace": self.default_namespace, "error": str(error)}},
        )
        if self._on_superseded is None:
            return
        try:
            self._on_superseded(error)
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- a runtime exit hook that fails must not replace the refusal the caller is owed
            contain(
                exc,
                log=_logger,
                what="on_superseded callback raised; the supersession error is still raised to the caller",
                extra={"namespace": self.default_namespace},
                level="error",
            )

    async def execute_batch(
        self,
        queries: list[dict[str, Any]],
        *,
        namespace: str | None = None,
        transaction: bool = True,
    ) -> list[Any]:
        """execute batch of queries with optional transaction.

        without one, each statement commits as it runs, so a batch refused part way leaves the statements before the
        refused one committed, and a batch of more than one statement never raises an error that asks for it to be
        run again. A batch of one keeps the database's own error: nothing of it landed.

        :param queries: list of query dicts with operation, query, params keys
        :ptype queries: list[dict[str, Any]]
        :param namespace: target namespace
        :ptype namespace: str | None
        :param transaction: whether to execute atomically
        :ptype transaction: bool
        :return: list of results per query
        :rtype: list[Any]
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        ns = namespace or self.default_namespace
        # a batch marked cleanup's only deletes, every statement of it (cleanup_write_refusal), refused before it is sent
        refuse_cleanup_non_delete([verb for q in queries for verb in _statement_verbs(q["query"])])
        payload = {
            "correlation_id": str(uuid7()),
            "identity_token": self.forwarded_identity_token(),
            "namespace": ns,
            "queries": [
                {
                    "operation": q.get("operation", statement_operation(q["query"])),
                    "query": q["query"],
                    "params": [transport_param(p) for p in q.get("params", [])],
                }
                for q in queries
            ],
            "transaction": transaction,
            # whether the batch's writes stamp row epochs: the broker commits them, so it names the stamp on their
            # records
            **stamp_fields(),
        }
        named = named_changed_rows()
        if named:
            payload[CHANGED_ROWS_FIELD] = named
        subject = Subjects.l3_batch(namespace=self.ns).path
        response = await self.nats_request(subject, payload)
        # before the success check: a batch run statement by statement commits each one that ran,
        # and the broker names the generations it advanced for them even when another failed.
        record_reply_generations(response, ends_write=True)

        if not response.get("success", False):
            # run statement by statement, those before the refused one stay committed: a batch of several is not the
            # unit that may be run again
            with (
                nullcontext()
                if transaction
                else committing_in_parts_if_several("a batch run statement by statement", len(queries))
            ):
                self.raise_for_failed_reply(response, "batch query")

        results: list[Any] = response.get("results", [])
        return results

    def _query_payload(
        self,
        query: str,
        params: Sequence[Any],
        operation: str,
        namespace: str | None,
        *,
        customer_scope: UUID | None = None,
    ) -> dict[str, Any]:
        """the ``l3.query`` request for one statement, as it is sent and as it is measured. It says whether its write
        stamps row epochs (:func:`~threetears.core.backends.broker_generation.stamp_fields`), a read too.

        :param query: SQL query string
        :ptype query: str
        :param params: query parameters
        :ptype params: Sequence[Any]
        :param operation: SQL operation type
        :ptype operation: str
        :param namespace: target namespace
        :ptype namespace: str | None
        :param customer_scope: conversation customer for Class-B read clamping; the
            ``conv_customer_id`` field is emitted only when set
        :ptype customer_scope: UUID | None
        :return: the request payload
        :rtype: dict[str, Any]
        :raises ValueError: for a request marked cleanup's that writes by anything but a delete
        """
        # a request marked cleanup's only deletes, refused here before it is built and sent (cleanup_write_refusal)
        refuse_cleanup_non_delete(_statement_verbs(query))
        payload: dict[str, Any] = {
            "correlation_id": str(uuid7()),
            "identity_token": self.forwarded_identity_token(),
            "namespace": namespace or self.default_namespace,
            "operation": operation,
            "query": query,
            "params": [transport_param(p) for p in params],
            "timeout_ms": self.timeout_ms,
            **stamp_fields(),
            # the bounds a newest read runs under (read_bounds.bounded_read): the broker sets them for the read
            **read_setting_fields(),
        }
        if customer_scope is not None:
            # convert at border: NATS l3.query request payload field.
            payload["conv_customer_id"] = str(customer_scope)
        return payload

    def statement_request_bytes(self, query: str, params: Sequence[Any]) -> int:
        """the bytes of the message one statement is sent as, outside a transaction.

        Built and encoded exactly as :meth:`execute` sends it, so a caller sizing a statement for
        the bus measures what goes on it (:func:`~threetears.core.backends.schema_sql.bulk_insert_batches`).

        :param query: SQL query string
        :ptype query: str
        :param params: query parameters
        :ptype params: Sequence[Any]
        :return: the size of the request, in bytes
        :rtype: int
        :raises DataLayerUnavailableError: when no identity token is available, as sending would
        """
        payload = self._query_payload(query, params, statement_operation(query), None)
        return len(self.encode_request(Subjects.l3_query(namespace=self.ns).path, payload))

    async def _send_query(
        self,
        query: str,
        params: list[Any],
        operation: str,
        namespace: str | None,
        *,
        customer_scope: UUID | None = None,
    ) -> dict[str, Any]:
        """build and send single query request to broker: :meth:`_query_reply`, no row read.

        :param query: SQL query string
        :ptype query: str
        :param params: query parameters
        :ptype params: list[Any]
        :param operation: SQL operation type
        :ptype operation: str
        :param namespace: target namespace
        :ptype namespace: str | None
        :param customer_scope: as :meth:`_query_reply` takes it
        :ptype customer_scope: UUID | None
        :return: parsed response dict
        :rtype: dict[str, Any]
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        response, _rows = await self._query_reply(
            query, params, operation, namespace, customer_scope=customer_scope, keep=0
        )
        return response

    async def _query_reply(
        self,
        query: str,
        params: list[Any],
        operation: str,
        namespace: str | None,
        *,
        customer_scope: UUID | None = None,
        keep: int | None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """build and send single query request to broker, and read its reply and rows (:func:`_read_rows_reply`:
        a long reply on a worker thread taking turns with the loop).

        :param query: SQL query string
        :ptype query: str
        :param params: query parameters
        :ptype params: list[Any]
        :param operation: SQL operation type
        :ptype operation: str
        :param namespace: target namespace
        :ptype namespace: str | None
        :param customer_scope: conversation customer for Class-B read
            clamping (broker-isolation-task-01); emitted as the
            ``conv_customer_id`` payload field only when set, so a ``None``
            scope leaves the wire payload identical to the pre-task shape.
        :ptype customer_scope: UUID | None
        :param keep: the most rows read, the reply's first; every row when None
        :ptype keep: int | None
        :return: parsed response dict, and its rows read
        :rtype: tuple[dict[str, Any], list[dict[str, Any]]]
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        offload = _offloaded(params)
        payload = (
            await asyncio.to_thread(
                self._query_payload, query, params, operation, namespace, customer_scope=customer_scope
            )
            if offload
            else self._query_payload(query, params, operation, namespace, customer_scope=customer_scope)
        )
        named = named_changed_rows()
        if named and operation != "select":
            # the rows a collection's write names, so the broker's epoch record is exactly them
            payload[CHANGED_ROWS_FIELD] = named
        subject = Subjects.l3_query(namespace=self.ns).path
        # a read sent again changes nothing; a statement that may write, ``RETURNING`` and a writing CTE
        # included, is never resent
        reads = operation == "select" and is_resendable(query)
        reply = await self.nats_request_bytes(subject, payload, offload_encode=offload, idempotent=reads)
        response, rows = await _read_rows_reply(subject, reply, keep)

        if not response.get("success", False):
            self.raise_for_failed_reply(response, "L3 query")

        # a statement that wrote a switched-on table names the generation the broker advanced for
        # it, whether it was sent to execute or, with ``RETURNING``, to fetch; a read names none, and
        # ends no earlier write's scope.
        record_reply_generations(response, ends_write=operation != "select" or statement_operation(query) != "select")
        return response, rows

    async def nats_request(
        self,
        subject: str,
        payload: dict[str, Any],
        *,
        timeout_s: float | None = None,
        offload_encode: bool | Literal["copy"] = False,
        idempotent: bool = False,
        rows_ipc: bytes | None = None,
    ) -> dict[str, Any]:
        """send raw NATS request and parse JSON response.

        public entry point for the backend's collaborator proxy objects
        (:class:`_ProxyConnection`, :class:`_ProxyTransaction`) so they
        do not have to reach for the underlying ``_nc`` client. owns
        envelope serialization, timeout computation, and error wrapping.

        :param subject: NATS subject on which to publish the request
        :ptype subject: str
        :param payload: request payload dict, JSON-encoded with the storage handler
            (:func:`~threetears.core.backends.schema_sql.json_default`). Top-level parameters are
            already converted by :func:`~threetears.core.backends.schema_sql.transport_param`; what the handler still meets is a value
            nested in a dict or list parameter bound for a jsonb column, which the broker stores
            as it arrives -- so a nested datetime is written in
            :func:`~threetears.core.serialization.json_datetime`'s one form, as every tier writes it
        :ptype payload: dict[str, Any]
        :param timeout_s: how long to wait for the reply, in seconds, for a request whose work runs
            past one statement's bound (:meth:`load_files`); the backend's ``timeout_ms`` and two
            seconds' grace when None
        :ptype timeout_s: float | None
        :param offload_encode: encode the request on a thread, for a large one (a page of rows); see
            :meth:`nats_request_bytes`
        :ptype offload_encode: bool | Literal["copy"]
        :param idempotent: whether the request may be sent again when it goes unanswered; see
            :meth:`nats_request_bytes`
        :ptype idempotent: bool
        :param rows_ipc: an ``l3.tx.copy`` request's rows as an Arrow IPC stream; see :meth:`nats_request_bytes`
        :ptype rows_ipc: bytes | None
        :return: parsed JSON response dict from broker
        :rtype: dict[str, Any]
        :raises DataLayerUnavailableError: if NATS request times out,
            the broker returns malformed JSON, or the client is closed
        """
        reply = await self.nats_request_bytes(
            subject,
            payload,
            timeout_s=timeout_s,
            offload_encode=offload_encode,
            idempotent=idempotent,
            rows_ipc=rows_ipc,
        )
        try:
            result: dict[str, Any] = json.loads(reply)
        except ValueError as exc:
            raise DataLayerUnavailableError(f"NATS request failed: subject={subject}: {exc}") from exc

        return result

    async def nats_request_bytes(
        self,
        subject: str,
        payload: dict[str, Any],
        *,
        timeout_s: float | None = None,
        offload_encode: bool | Literal["copy"] = False,
        idempotent: bool = False,
        rows_ipc: bytes | None = None,
    ) -> bytes:
        """send a raw NATS request and answer the reply's bytes, undecoded: :meth:`nats_request` before its parse.

        For a reader that parses the reply some other way than ``json`` (:meth:`fetch_arrow`).

        A request is sent again, up to :data:`_UNANSWERED_ATTEMPTS` times in all, when no hub received it
        (any request), and, when ``idempotent``, when it went unanswered within the bound or the replica
        running it stopped first (:data:`_REPLICA_LEAVING_ERROR_CODE`) -- a hub rollout, which routes the
        next attempt to a sibling. Each attempt is encoded afresh, so it carries a proof of its own.

        :param subject: NATS subject on which to publish the request
        :ptype subject: str
        :param payload: request payload dict, encoded as :meth:`nats_request` encodes it
        :ptype payload: dict[str, Any]
        :param timeout_s: how long to wait for the reply, in seconds; as :meth:`nats_request`'s
        :ptype timeout_s: float | None
        :param offload_encode: encode the request on a thread rather than the event loop: a page of a
            thousand rows is several JSON passes and a proof (:meth:`encode_request`), which on the loop
            held every call the process answers for tens of milliseconds a page; ``"copy"`` on the copy build thread
            (an ``l3.tx.copy`` request, as its rows were laid out)
        :ptype offload_encode: bool | Literal["copy"]
        :param idempotent: whether running the request twice is the same as running it once (a read), so
            it may be sent again when it goes unanswered
        :ptype idempotent: bool
        :param rows_ipc: an ``l3.tx.copy`` request's rows as an Arrow IPC stream, sent after ``payload`` as its
            envelope (:func:`~threetears.core.backends.arrow_copy.framed_copy_request`); None for a JSON request
        :ptype rows_ipc: bytes | None
        :return: the reply's body
        :rtype: bytes
        :raises DataLayerUnavailableError: if the NATS request times out or the client is closed, on the
            last attempt it may make
        """
        nats_timeout = timeout_s if timeout_s is not None else (self.timeout_ms / 1000) + 2
        attempt = 1
        while True:
            again: str | None = None
            try:
                payload_bytes = await self._encoded(
                    subject, payload, offload=offload_encode, within=nats_timeout, rows_ipc=rows_ipc
                )
                sent = request_timing.clock()
                try:
                    reply: bytes = await self._nc.request_raw(
                        subject=Subject.raw(subject),
                        payload=payload_bytes,
                        timeout=timedelta(seconds=nats_timeout),
                    )
                finally:
                    # sent to answered or failed, for the caller's timing (request_timing); nothing else reads it
                    note_round_trip(request_timing.clock() - sent)
            except RequestError as exc:
                if attempt >= _UNANSWERED_ATTEMPTS or not _may_send_again(exc, idempotent=idempotent):
                    raise DataLayerUnavailableError(f"NATS request failed: subject={subject}: {exc}") from exc
                again = f"{type(exc).__name__}: {exc}"
            else:
                if not (idempotent and attempt < _UNANSWERED_ATTEMPTS and _cut_off_by_a_leaving_replica(reply)):
                    return reply
                again = _REPLICA_LEAVING_ERROR_CODE
            _logger.warning(
                "L3 request got no answer; sending it again",
                extra={"extra_data": {"subject": subject, "attempt": attempt, "reason": again}},
            )
            await asyncio.sleep(_UNANSWERED_BACKOFF_SECONDS * 2 ** (attempt - 1))
            attempt += 1

    async def _encoded(
        self,
        subject: str,
        payload: dict[str, Any],
        *,
        offload: bool | Literal["copy"],
        within: float,
        rows_ipc: bytes | None = None,
    ) -> bytes:
        """one attempt's request bytes (:meth:`encode_request`), on a thread when ``offload``, within ``within`` seconds.

        An offloaded encode waits for a thread of the default executor; one held by blocked threads never ran it,
        and the request waited for ever with nothing in the log. Past the bound it is a lost request like any
        other (:class:`RequestTimeoutError`), sent again when it may be, and said so.

        :param subject: NATS subject the request goes to
        :ptype subject: str
        :param payload: request payload dict
        :ptype payload: dict[str, Any]
        :param offload: whether to encode on a thread; ``"copy"`` on the copy build thread (a copy's request)
        :ptype offload: bool | Literal["copy"]
        :param within: the bound, in seconds
        :ptype within: float
        :param rows_ipc: the rows' Arrow IPC stream of an Arrow copy request, ``payload`` its envelope; None for a
            JSON request
        :ptype rows_ipc: bytes | None
        :return: the request's bytes
        :rtype: bytes
        :raises RequestTimeoutError: when the offloaded encode did not finish within the bound
        """
        encode = functools.partial(self._encoded_now, subject, payload, rows_ipc)
        if not offload:
            return built_here(encode)
        try:
            async with asyncio.timeout(within):
                # a copy is encoded on the thread its rows were laid out on (started at import)
                return await (_on_copy_thread(encode) if offload == "copy" else timed_build(asyncio.to_thread, encode))
        except TimeoutError as exc:
            raise RequestTimeoutError(
                f"request not sent: encoding it on a thread took past {within:.1f}s: subject={subject}"
            ) from exc

    def _encoded_now(self, subject: str, payload: dict[str, Any], rows_ipc: bytes | None) -> bytes:
        """one attempt's request bytes, here and now: :meth:`encode_request`, framed with its Arrow rows when it has
        them (the proof, in the envelope, covers them by their digest).

        :param subject: NATS subject the request goes to
        :ptype subject: str
        :param payload: request payload dict, or an Arrow copy request's envelope
        :ptype payload: dict[str, Any]
        :param rows_ipc: the rows' Arrow IPC stream, or None
        :ptype rows_ipc: bytes | None
        :return: the request's bytes
        :rtype: bytes
        """
        encoded = self.encode_request(subject, payload)
        return encoded if rows_ipc is None else framed_copy_request(encoded, rows_ipc)

    def current_pop_key(self) -> PopKey | None:
        """the key this backend's requests are proven with, read through its provider now.

        For a second backend over the same principal, which borrows this provider exactly as it
        borrows :meth:`forwarded_identity_token`.

        :return: the key, or ``None`` when the backend has none
        :rtype: PopKey | None
        """
        return self._pop_key() if self._pop_key is not None else None

    def _note_unproven(self, credential: DoorCredential) -> None:
        """log, once per backend, that its token goes to the L3 door without its proof.

        :param credential: the credential about to be presented
        :ptype credential: DoorCredential
        :return: nothing
        :rtype: None
        """
        if not credential.proves and not self._unproven_logged:
            self._unproven_logged = True
            _logger.warning(
                "L3 requests go without the token's proof of possession: this backend holds no key the token "
                "binds; the broker accepts that only until the l3 door's dated window closes",
                extra={"extra_data": {"namespace": self.default_namespace}},
            )

    def encode_request(self, subject: str, payload: dict[str, Any]) -> bytes:
        """the request's wire bytes, proven with the holder key when this backend has one.

        The proof signs the body as the broker will parse it, so the body is first put through the
        same encoder the wire uses and read back as JSON values.

        :param subject: the subject the request is sent on, whose own part the proof binds
        :ptype subject: str
        :param payload: the request payload
        :ptype payload: dict[str, Any]
        :return: the encoded request
        :rtype: bytes
        """
        encoded = _encode_request(payload)
        token = payload.get(DOOR_TOKEN_FIELD)
        if isinstance(token, str) and token:
            credential = DoorCredential.own(token, self.current_pop_key())
            self._note_unproven(credential)
            if credential.proves:
                # the operation is the subject's own part (``query``, ``tx.commit``): two subjects that
                # take one body shape never share a proof
                op = l3_request_op(subject)
                body = json.loads(encoded)
                encoded = _with_proof(encoded, body, credential.present(body, door=L3_DOOR, op=op))
        return encoded

    def acquire(self) -> "_ProxyAcquireCM":
        """return an asyncpg-Pool-style ``acquire()`` context manager.

        emitted to make the proxy transparently usable by code that
        expects an asyncpg :class:`Pool`. the returned context manager
        yields a :class:`_ProxyConnection` on ``__aenter__`` and
        rolls-back-and-releases any open transaction on
        ``__aexit__``. outside a transaction the connection is a thin
        façade over the backend's existing ``execute`` / ``fetch`` /
        ``fetchrow`` round-trips (each call one request/response);
        inside a transaction every op is routed through the broker-
        minted ``tx_id`` so reads see prior writes within the same
        transaction.

        typical usage mirrors asyncpg::

            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(SQL1, ...)
                    row = await conn.fetchrow(SQL2, ...)
                    await conn.execute(SQL3, ...)

        :return: async context manager yielding a proxy connection
        :rtype: _ProxyAcquireCM
        """
        return _ProxyAcquireCM(self)

    def transaction(self, namespace: str | None = None) -> "_ProxyPoolTransactionCM":
        """return a pool-level transaction context manager (WS-ACL-06).

        combines :meth:`acquire` + ``conn.transaction(namespace=...)``
        into a single ``async with`` so workspace tools can write::

            async with pool.transaction(namespace=workspace.namespace_name):
                await pool.execute(...)

        without the two-level ``acquire()`` + ``conn.transaction()``
        dance. the yielded object is a :class:`_ProxyConnection` pinned
        to the broker-minted ``tx_id``; inside the ``async with`` every
        ``execute`` / ``fetch`` / ``fetchrow`` call the caller issues
        against THIS returned connection routes through the session.

        ``namespace`` is declared once at begin and bound to the session
        on the broker; statement-level ``namespace=`` overrides are
        rejected (:meth:`_ProxyConnection.execute` etc. raise
        ``ValueError`` when called with a non-None ``namespace`` inside
        a tx). this is intentional: the namespace is a property of the
        transaction, not of any single statement, and silently ignoring
        a mid-tx override would let a bug in a tool quietly land writes
        on the wrong schema.

        ``namespace=None`` (default) preserves today's behavior: the
        session binds to the caller's default agent namespace. explicit
        ``namespace=<str>`` is the WS-ACL-06 cross-agent path.

        :param namespace: logical namespace name the session binds to;
            ``None`` means use the caller's default agent namespace
        :ptype namespace: str | None
        :return: async context manager yielding the pinned proxy connection
        :rtype: _ProxyPoolTransactionCM
        """
        return _ProxyPoolTransactionCM(self, namespace)


# ---------------------------------------------------------------------------
# asyncpg-like acquire / transaction shim
# ---------------------------------------------------------------------------
#
# the workspace-tool family was written against :class:`asyncpg.Pool`
# semantics (``async with pool.acquire() as conn: async with
# conn.transaction():``) with read-modify-write patterns that cannot
# be expressed through ``execute_batch``. we don't want to move every
# tool's transactional logic to the hub side, so the proxy keeps
# asyncpg's shape and routes the tx lifecycle through broker-side
# stateful sessions on ``l3.tx.*`` subjects. the broker pins a real
# asyncpg connection for the duration of the tx window, so the tools
# keep working unchanged while all traffic still flows through NATS.


class _ProxyAcquireCM:
    """async context manager returned by :meth:`NatsProxyL3Backend.acquire`.

    symmetric with :class:`asyncpg.pool.PoolAcquireContext`. yields a
    :class:`_ProxyConnection` on enter and, on exit, rolls back any
    transaction the caller left open (defensive: well-behaved callers
    exit the transaction explicitly, but an exception inside the body
    or a forgotten ``commit`` would otherwise leak a pool slot on the
    broker).

    :param backend: backend instance to route NATS traffic through
    :ptype backend: NatsProxyL3Backend
    """

    def __init__(self, backend: "NatsProxyL3Backend") -> None:
        """capture the backend for lazy connection construction.

        :param backend: backend instance
        :ptype backend: NatsProxyL3Backend
        :return: None
        :rtype: None
        """
        self._backend = backend
        self._connection: _ProxyConnection | None = None

    async def __aenter__(self) -> "_ProxyConnection":
        """return a fresh proxy connection.

        :return: proxy connection
        :rtype: _ProxyConnection
        """
        self._connection = _ProxyConnection(self._backend)
        return self._connection

    async def __aexit__(
        self,
        exc_type: Any,
        exc_val: Any,
        exc_tb: Any,
    ) -> None:
        """force-rollback any dangling transaction left by the caller.

        exists purely as a safety net: well-behaved callers exit their
        ``async with conn.transaction():`` before this hook fires, at
        which point :attr:`_ProxyConnection.tx_id` is None and the
        method is a no-op. if the caller forgot to close the tx the
        broker's sweeper would eventually roll it back anyway, but
        calling rollback here returns the pool slot immediately.

        :param exc_type: exception type (unused)
        :ptype exc_type: Any
        :param exc_val: exception value (unused)
        :ptype exc_val: Any
        :param exc_tb: exception traceback (unused)
        :ptype exc_tb: Any
        :return: None
        :rtype: None
        """
        del exc_type, exc_val, exc_tb
        if self._connection is not None and self._connection.tx_id is not None:
            try:
                await self._connection.abort_tx()
            except Exception as abort_exc:
                contain(
                    abort_exc,
                    log=_logger,
                    what=f"proxy connection close: dangling tx rollback failed: {abort_exc}",
                )


class _ProxyConnection:
    """asyncpg-Connection-shaped proxy over the NATS L3 backend.

    outside a transaction, every call round-trips to ``l3.query``
    exactly as the backend's top-level ``execute`` / ``fetch`` /
    ``fetchrow`` do today. inside a transaction (caller has entered
    :meth:`transaction`), ops route through the session's ``tx_id``
    via the ``l3.tx.*`` subjects so the broker can honor
    read-modify-write semantics on a single pinned asyncpg connection.

    :param backend: backend instance for NATS routing
    :ptype backend: NatsProxyL3Backend
    """

    def __init__(self, backend: "NatsProxyL3Backend") -> None:
        """capture the backend and initialize tx state.

        :param backend: backend instance
        :ptype backend: NatsProxyL3Backend
        :return: None
        :rtype: None
        """
        self._backend = backend
        # the rows the open transaction's statements were named as changing, one (table, rows) chunk per
        # statement, appended whole on the loop and folded by key (newest wins) on its commit
        # (CHANGED_ROWS_FIELD); emptied when the transaction ends
        self.tx_changed_rows: tuple[tuple[str, tuple[Mapping[str, Any], ...]], ...] = ()
        # set to the broker-minted tx_id while a transaction is open;
        # reset to None on commit or rollback.
        self.tx_id: UUID | None = None
        #: whether the hub holding the open transaction announced, at its ``tx.begin``, that it reads a copy's rows
        #: as Arrow (:data:`~threetears.core.backends.arrow_copy.COPY_ARROW_FIELD`); set at each begin
        self.copy_arrow = False
        #: whether that hub also announced its Arrow write door (:data:`~threetears.core.backends.arrow_copy.
        #: WRITE_ARROW_FIELD`): an Arrow table upserted, copied or deleted as it is (:meth:`write_arrow_rows`); set at
        #: each begin
        self.write_arrow = False
        #: whether that hub also announced that its Arrow writes carry json, jsonb and vector columns, each as the text
        #: it casts (:data:`~threetears.core.backends.arrow_copy.WRITE_ARROW_JSON_VECTOR_FIELD`); a missing field is
        #: false, and such a table's rows go as statements. Set at each begin
        self.write_arrow_json_vector = False
        #: the open transaction's deadline, in milliseconds, as its ``tx.begin`` asked it (its statements' timeout,
        #: and how long the hub lets each of its requests wait for a slot); None for the backend's ``timeout_ms``.
        #: Set at each begin
        self.tx_timeout_ms: int | None = None

    #: a transaction on this connection takes a deadline of its own (``transaction(timeout_ms=...)``), which
    #: :class:`~threetears.core.collections.caller_transaction.CallerTransaction` hands only a connection that says so
    takes_transaction_timeout: Final = True

    def _tx_wait_s(self) -> float | None:
        """how long to wait for one ``l3.tx.*`` reply of the open transaction: its deadline and
        :data:`_TX_REPLY_GRACE_SECONDS`; None for the backend's own wait.

        :return: seconds, or None
        :rtype: float | None
        """
        return None if self.tx_timeout_ms is None else self.tx_timeout_ms / 1000 + _TX_REPLY_GRACE_SECONDS

    async def tx_request(self, subject: str, payload: dict[str, Any], **options: Any) -> dict[str, Any]:
        """send one request of the open transaction, waiting for its reply as long as the transaction's deadline
        allows (:meth:`_tx_wait_s`).

        :param subject: the ``l3.tx.*`` subject
        :ptype subject: str
        :param payload: the request
        :ptype payload: dict[str, Any]
        :param options: passed to :meth:`NatsProxyL3Backend.nats_request`
        :ptype options: Any
        :return: the parsed reply
        :rtype: dict[str, Any]
        :raises DataLayerUnavailableError: as :meth:`NatsProxyL3Backend.nats_request` raises
        :raises CleanupMixedWriteError: when the ``CallerTransaction`` open on this connection refuses the request,
            before it is sent: quiet-time cleanup's delete beside another write (``cleanup_mix_refusal``)
        """
        self._note_request(subject, payload)
        return await self._backend.nats_request(subject, payload, timeout_s=self._tx_wait_s(), **options)

    def _note_request(self, subject: str, payload: Mapping[str, Any]) -> None:
        """tell the ``CallerTransaction`` open on this connection of a statement or write about to be sent, so a cleanup
        delete never shares a commit with another write (``note_sent_request``): a statement door's request writes
        unless it is a select, a copy's and a key-prefix delete's always do. Nothing for begin, commit or rollback.

        :param subject: the ``l3.tx.*`` subject
        :ptype subject: str
        :param payload: the request, its cleanup marker among it (``stamp_fields``)
        :ptype payload: Mapping[str, Any]
        :return: nothing
        :rtype: None
        :raises CleanupMixedWriteError: when the transaction refuses it (``cleanup_mix_refusal``)
        :raises ValueError: when it is marked cleanup's and writes by anything but a delete
            (``cleanup_write_refusal``)
        """
        door = subject.rpartition(".")[2]
        if door in _TX_WRITE_DOORS or door in _TX_STATEMENT_DOORS:
            verbs = _tx_request_verbs(door, payload)
            refuse_cleanup_non_delete(verbs)
            note_sent_request(self, cleanup=payload.get(CLEANUP_DELETE_FIELD) is True, writes=bool(verbs))

    def transaction(
        self,
        namespace: str | None = None,
        *,
        timeout_ms: int | None = None,
    ) -> "_ProxyTransaction":
        """return a ``conn.transaction()``-shaped context manager.

        mirrors :meth:`asyncpg.Connection.transaction`. nested calls
        are rejected at ``__aenter__`` so callers who unintentionally
        open two transactions on one connection fail loudly instead
        of silently sharing tx state.

        WS-ACL-06: ``namespace=<str>`` threads a logical namespace
        through to the broker's ``tx.begin`` payload. the broker
        resolves the namespace once and binds ``SET search_path`` for
        the session. every subsequent ``tx.execute`` / ``tx.fetch`` /
        ``tx.fetchrow`` on this connection implicitly honors the
        session's namespace -- per-statement ``namespace=`` overrides
        inside an open tx are REJECTED (see
        :meth:`_ProxyConnection.execute` and siblings). ``namespace=None``
        preserves today's behavior: the session binds to the caller's
        default agent namespace.

        :param namespace: logical namespace name the session binds to;
            ``None`` means use the caller's default agent namespace
        :ptype namespace: str | None
        :param timeout_ms: the transaction's deadline: its ``tx.begin`` asks it as the session's statement timeout,
            which the hub also holds each of its requests to while it waits for a broker slot, and the pod waits for
            each reply that long and :data:`_TX_REPLY_GRACE_SECONDS`. For a write sized to its work: a page that
            queued behind others past the backend's ``timeout_ms`` (five seconds, sized for a serving read) was
            refused ``QUERY_TIMEOUT`` and its load failed (the 2026-11-24 replay). None for the backend's
            ``timeout_ms``
        :ptype timeout_ms: int | None
        :return: transaction context manager
        :rtype: _ProxyTransaction
        :raises ValueError: when ``timeout_ms`` is under one
        """
        if timeout_ms is not None and timeout_ms < 1:
            raise ValueError(f"a transaction's timeout_ms must be at least 1, got {timeout_ms}")
        return _ProxyTransaction(self, self._backend, namespace, timeout_ms=timeout_ms)

    def _note_changed_rows(self) -> None:
        """keep the rows this statement is named as changing for the transaction's commit. On the loop, before the
        statement's request is built (which may run on a thread).

        :return: None
        :rtype: None
        """
        named = named_changed_rows()
        if named:
            self.tx_changed_rows = (*self.tx_changed_rows, *((table, tuple(rows)) for table, rows in named.items()))

    def _tx_payload(
        self, query: str, params: Sequence[Any], loop: asyncio.AbstractEventLoop | None = None
    ) -> dict[str, Any]:
        """the ``l3.tx.*`` request for one statement in the open transaction, saying whether its write stamps row
        epochs (:func:`~threetears.core.backends.broker_generation.stamp_fields`).

        :param query: parameterized SQL
        :ptype query: str
        :param params: query parameters
        :ptype params: Sequence[Any]
        :param loop: the caller's event loop when this runs on a thread, handed the thread's turns while each
            parameter is converted (a page's 32,000 held the loop 5-15 ms a statement under the default switch
            interval, the WD2 bench, 2026-11-16); None on the loop
        :ptype loop: asyncio.AbstractEventLoop | None
        :return: the request payload
        :rtype: dict[str, Any]
        """
        return {
            "correlation_id": str(uuid7()),
            "identity_token": self._backend.forwarded_identity_token(),
            "tx_id": str(self.tx_id),
            "query": query,
            "params": [transport_param(p) for p in (params if loop is None else stepped(params, LoopTurns(loop)))],
            **stamp_fields(),
            # the bounds a newest read in the transaction runs under: the broker sets them before the statement
            **read_setting_fields(),
        }

    def statement_request_bytes(self, query: str, params: Sequence[Any]) -> int:
        """the bytes of the message one statement on this connection is sent as.

        Inside a transaction the ``l3.tx.*`` request :meth:`execute` sends; outside one, the
        backend's (:meth:`NatsProxyL3Backend.statement_request_bytes`).

        :param query: parameterized SQL
        :ptype query: str
        :param params: query parameters
        :ptype params: Sequence[Any]
        :return: the size of the request, in bytes
        :rtype: int
        :raises DataLayerUnavailableError: when no identity token is available, as sending would
        """
        if self.tx_id is None:
            return self._backend.statement_request_bytes(query, params)
        self._note_changed_rows()
        return len(
            self._backend.encode_request(
                Subjects.l3_tx("execute", namespace=self._backend.ns).path, self._tx_payload(query, params)
            )
        )

    async def execute(
        self,
        query: str,
        *params: Any,
        namespace: str | None = None,
    ) -> str:
        """execute DML; route through tx_id when inside a transaction.

        matches :meth:`asyncpg.Connection.execute` and
        :meth:`NatsProxyL3Backend.execute` by returning the asyncpg-
        shape status tag (``"UPDATE 3"`` / ``"INSERT 0 1"`` etc.).
        collection implementations parse this via
        ``int(result.split()[-1])`` and would crash on a bare int
        return.

        :param query: parameterized SQL
        :ptype query: str
        :param params: query parameters
        :ptype params: Any
        :param namespace: override namespace for outside-tx calls;
            inside an open transaction a non-None value is REJECTED
            (the session's namespace is bound once at tx.begin)
        :ptype namespace: str | None
        :return: asyncpg-shape status tag
        :rtype: str
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        :raises ValueError: when called with ``namespace`` inside an
            open transaction
        """
        if self.tx_id is None:
            return await self._backend.execute(
                query,
                *params,
                namespace=namespace,
            )
        if namespace is not None:
            raise ValueError(
                "per-statement namespace= is not allowed inside an open "
                "transaction; the namespace is declared at "
                "conn.transaction(namespace=...) and bound on the broker "
                "for the lifetime of the session",
            )
        offload = _offloaded(params)
        self._note_changed_rows()
        payload = (
            await timed_build(asyncio.to_thread, self._tx_payload, query, params, asyncio.get_running_loop())
            if offload
            else built_here(self._tx_payload, query, params)
        )
        subject = Subjects.l3_tx("execute", namespace=self._backend.ns).path
        response = await self.tx_request(subject, payload, offload_encode=offload)
        if not response.get("success", False):
            self._backend.raise_for_failed_reply(response, "tx.execute")
        return _format_execute_tag(
            statement_operation(query),
            response.get("row_count"),
        )

    async def delete_prefixes(
        self,
        table: str,
        prefixes: Sequence[Mapping[str, Any]],
        *,
        epoch: int | None = None,
        scope: str | None = None,
        source_version: int | None = None,
    ) -> int:
        """delete every row of ``table`` whose key leads with one of ``prefixes``, in the open transaction: the
        ``l3.tx.delete_prefixes`` request, which names the table and the prefixes and carries no SQL.

        The broker deletes the rows in the session, noted as one whole-table change note naming the prefixes (a pod
        may not set that mark: ``set_config`` is refused at the door), and records the commit's epoch by the
        prefixes, so a follower reads each prefix as a key range rather than a key at a time.

        :param table: the table, as the session's statements name it
        :ptype table: str
        :param prefixes: each prefix, the key's leading columns and their values
        :ptype prefixes: Sequence[Mapping[str, Any]]
        :param epoch: a versioned table's delete epoch: the broker writes ONE run marker a prefix at it and deletes
            nothing (:mod:`~threetears.core.ddl.run_markers`); the one empty prefix, alone, is the table's reset marker
            (``SchemaBackedCollection.reset_table``), its commit recorded as a reset of the whole table
        :ptype epoch: int | None
        :param scope: with ``epoch``, the versioned table's scope column, which every prefix names
        :ptype scope: str | None
        :param source_version: with ``epoch``, the write's version for each run marker and for a reset marker
            (``RUN_MARKER_VERSION``): sent only when given, so a broker that does not write it reads the request as
            before (the expand step)
        :ptype source_version: int | None
        :return: the rows deleted, or for a versioned table the run markers written
        :rtype: int
        :raises ValueError: outside an open transaction
        :raises DataLayerUnavailableError: on a failed reply (a broker without the request among them), or as
            :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        if self.tx_id is None:
            raise ValueError("delete_prefixes runs only inside an open transaction (l3.tx.delete_prefixes)")
        payload: dict[str, Any] = {
            "correlation_id": str(uuid7()),
            "identity_token": self._backend.forwarded_identity_token(),
            "tx_id": str(self.tx_id),  # convert at border: NATS l3.tx.delete_prefixes request payload field
            "table": table,
            "prefixes": [{column: transport_param(value) for column, value in prefix.items()} for prefix in prefixes],
            # a versioned table's run markers carry the delete's stamp
            **stamp_fields(),
        }
        if epoch is not None:
            payload["epoch"] = epoch
            payload["scope"] = scope
            if source_version is not None:
                payload["source_version"] = source_version
        subject = Subjects.l3_tx("delete_prefixes", namespace=self._backend.ns).path
        response = await self.tx_request(subject, payload)
        if not response.get("success", False):
            self._backend.raise_for_failed_reply(response, "tx.delete_prefixes")
        return int(response.get("row_count") or 0)

    async def fetchrow(
        self,
        query: str,
        *params: Any,
        namespace: str | None = None,
    ) -> dict[str, Any] | None:
        """single-row SELECT; routed through tx_id when inside a tx.

        :param query: parameterized SELECT
        :ptype query: str
        :param params: query parameters
        :ptype params: Any
        :param namespace: override namespace for outside-tx calls;
            inside an open transaction a non-None value is REJECTED
            (the session's namespace is bound once at tx.begin)
        :ptype namespace: str | None
        :return: first row dict or None
        :rtype: dict[str, Any] | None
        :raises ValueError: when called with ``namespace`` inside an
            open transaction
        """
        if self.tx_id is None:
            outside_row = await self._backend.fetchrow(
                query,
                *params,
                namespace=namespace,
            )
            return outside_row
        if namespace is not None:
            raise ValueError(
                "per-statement namespace= is not allowed inside an open "
                "transaction; the namespace is declared at "
                "conn.transaction(namespace=...) and bound on the broker "
                "for the lifetime of the session",
            )
        offload = _offloaded(params)
        self._note_changed_rows()
        payload = (
            await timed_build(asyncio.to_thread, self._tx_payload, query, params, asyncio.get_running_loop())
            if offload
            else built_here(self._tx_payload, query, params)
        )
        subject = Subjects.l3_tx("fetchrow", namespace=self._backend.ns).path
        response = await self.tx_request(subject, payload, offload_encode=offload)
        if not response.get("success", False):
            self._backend.raise_for_failed_reply(response, "tx.fetchrow")
        row = response.get("row")
        if row is None:
            return None
        return deserialize_row(row)

    async def fetchval(
        self,
        query: str,
        *params: Any,
        namespace: str | None = None,
    ) -> Any:
        """single scalar; routed through tx_id when inside a tx.

        Mirrors asyncpg's :meth:`Connection.fetchval`: the first column of the
        first row, or ``None`` when the result is empty.

        This class calls itself "asyncpg-Connection-shaped" and was not: it
        carried ``execute`` / ``fetchrow`` / ``fetch`` and omitted this one,
        while the backend it proxies has had ``fetchval`` all along. A caller
        that reasonably wrote ``async with pool.acquire() as conn:
        conn.fetchval(...)`` got an ``AttributeError`` -- which, arriving from
        a database access layer, reads as a connectivity fault and sends the
        reader to the broker and the network before the object surface.

        This is the SAME gap the backend's own :meth:`NatsProxyL3Backend.fetchval`
        was added to close, one layer down: the shape claimed conformance that a
        missing method quietly denied.

        Delegates to :meth:`fetchrow` rather than re-implementing the round
        trip, so transaction routing and the inside-tx ``namespace`` refusal are
        inherited rather than duplicated -- there is one place that decides how a
        read is routed.

        :param query: parameterized SELECT
        :ptype query: str
        :param params: query parameters
        :ptype params: Any
        :param namespace: override namespace for outside-tx calls;
            inside an open transaction a non-None value is REJECTED
        :ptype namespace: str | None
        :return: first column of first row, or None when no rows
        :rtype: Any
        :raises ValueError: when called with ``namespace`` inside an
            open transaction
        """
        row = await self.fetchrow(query, *params, namespace=namespace)
        result = next(iter(row.values())) if row else None
        return result

    async def fetch(
        self,
        query: str,
        *params: Any,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        """multi-row SELECT; routed through tx_id when inside a tx.

        :param query: parameterized SELECT
        :ptype query: str
        :param params: query parameters
        :ptype params: Any
        :param namespace: override namespace for outside-tx calls;
            inside an open transaction a non-None value is REJECTED
            (the session's namespace is bound once at tx.begin)
        :ptype namespace: str | None
        :return: row dicts
        :rtype: list[dict[str, Any]]
        :raises ValueError: when called with ``namespace`` inside an
            open transaction
        """
        if self.tx_id is None:
            outside_rows = await self._backend.fetch(
                query,
                *params,
                namespace=namespace,
            )
            return outside_rows
        if namespace is not None:
            raise ValueError(
                "per-statement namespace= is not allowed inside an open "
                "transaction; the namespace is declared at "
                "conn.transaction(namespace=...) and bound on the broker "
                "for the lifetime of the session",
            )
        offload = _offloaded(params)
        self._note_changed_rows()
        payload = (
            await timed_build(asyncio.to_thread, self._tx_payload, query, params, asyncio.get_running_loop())
            if offload
            else built_here(self._tx_payload, query, params)
        )
        subject = Subjects.l3_tx("fetch", namespace=self._backend.ns).path
        self._note_request(subject, payload)
        reply = await self._backend.nats_request_bytes(
            subject, payload, timeout_s=self._tx_wait_s(), offload_encode=offload
        )
        response, rows = await _read_rows_reply(subject, reply)
        if not response.get("success", False):
            self._backend.raise_for_failed_reply(response, "tx.fetch")
        _uncut(response, query, "tx.fetch")
        return rows

    def _copy_payload(
        self, table: str, columns: Sequence[str], records: Sequence[Sequence[Any]], *, append: bool = False
    ) -> dict[str, Any]:
        """the ``l3.tx.copy`` request for rows of ``table`` in the open transaction, saying whether its rows stamp row
        epochs (:func:`~threetears.core.backends.broker_generation.stamp_fields`).

        each row's values cross the rail as a statement's parameters do
        (:func:`~threetears.core.backends.schema_sql.transport_param`), in the order of ``columns``. The rows come
        last: a hub reads a large request's other fields from its head alone, before its rows, and refuses a field
        named after them, which that head cannot see.

        :param table: the table copied into
        :ptype table: str
        :param columns: the columns each row supplies, in order
        :ptype columns: Sequence[str]
        :param records: the rows' values, each in the order of ``columns``
        :ptype records: Sequence[Sequence[Any]]
        :param append: the rows are a versioned table's new versions (:data:`APPEND_FIELD`)
        :ptype append: bool
        :return: the request payload, its rows its last field
        :rtype: dict[str, Any]
        """
        return {
            "correlation_id": str(uuid7()),
            "identity_token": self._backend.forwarded_identity_token(),
            "tx_id": str(self.tx_id),
            "table": table,
            "columns": list(columns),
            **stamp_fields(),
            **({APPEND_FIELD: True} if append else {}),
            "rows": [[transport_param(value) for value in record] for record in records],
        }

    def _copy_envelope(self, table: str, columns: Sequence[str], rows: ArrowCopyRows) -> dict[str, Any]:
        """the envelope of an Arrow ``l3.tx.copy`` request: :meth:`_copy_payload`'s fields but its rows, which follow
        it as Arrow, named by their digest and their JSON columns.

        :param table: the table copied into
        :ptype table: str
        :param columns: the columns each row supplies, in order
        :ptype columns: Sequence[str]
        :param rows: the rows as Arrow
        :ptype rows: ArrowCopyRows
        :return: the envelope
        :rtype: dict[str, Any]
        """
        return {
            "correlation_id": str(uuid7()),
            "identity_token": self._backend.forwarded_identity_token(),
            "tx_id": str(self.tx_id),
            "table": table,
            "columns": list(columns),
            ROWS_DIGEST_FIELD: rows.digest,
            JSON_COLUMNS_FIELD: rows.json_columns,
            # whether the rows stamp row epochs: the broker reads it, never the table's catalog (a scope_epochs
            # row's epoch is no row epoch)
            **stamp_fields(),
        }

    def _copy_arrow_rows(
        self, table: str, columns: Sequence[str], records: Sequence[Sequence[Any]], loop: asyncio.AbstractEventLoop
    ) -> ArrowCopyRows | None:
        """a copy's rows as Arrow, when they fit one request: within its budget (:meth:`copy_budget_bytes`, or the
        ceiling and the server's ``max_payload`` when the hub announced none) with room for the envelope. Rows Arrow
        lays out wider than their JSON (small integers, nulls) may not; those are sent as JSON, which the budget sized.

        :param table: the table copied into, named in the log line of a column that takes a slow path
        :ptype table: str
        :param columns: the columns each row supplies, in order
        :ptype columns: Sequence[str]
        :param records: the rows' values
        :ptype records: Sequence[Sequence[Any]]
        :param loop: the caller's event loop, handed the build's turns
        :ptype loop: asyncio.AbstractEventLoop
        :return: the rows, or None to send them as JSON
        :rtype: ArrowCopyRows | None
        """
        rows = self._fitting_arrow_rows(table, columns, records, loop)
        if rows is None:
            slow_path("nats_proxy.copy_json", len(records), "the arrow rows are past the request budget")
        return rows

    def _fitting_arrow_rows(
        self,
        table: str,
        columns: Sequence[str],
        records: Sequence[Sequence[Any]],
        loop: asyncio.AbstractEventLoop,
        text_cast: Mapping[str, str] | None = None,
    ) -> ArrowCopyRows | None:
        """the rows as Arrow (:func:`~threetears.core.backends.arrow_copy.copy_rows_arrow`) when they fit one request:
        within its budget (:meth:`copy_budget_bytes`, or the ceiling and the server's ``max_payload`` when the hub
        announced none) with room for the envelope; None, uncounted, when they do not. Blocking: the copy build thread.

        :param table: the table copied into, named in the log line of a column that takes a slow path
        :ptype table: str
        :param columns: the columns each row supplies, in order
        :ptype columns: Sequence[str]
        :param records: the rows' values
        :ptype records: Sequence[Sequence[Any]]
        :param loop: the caller's event loop, handed the build's turns
        :ptype loop: asyncio.AbstractEventLoop
        :param text_cast: the jsonb and vector columns, each to its type tag, sent as the text the hub casts
        :ptype text_cast: Mapping[str, str] | None
        :return: the rows, or None
        :rtype: ArrowCopyRows | None
        """
        rows = copy_rows_arrow(columns, records, loop=loop, text_cast=text_cast, table=table)
        budget = self.copy_budget_bytes() or _copy_request_budget(
            _COPY_REQUEST_CEILING_BYTES, self._backend.broker_max_payload
        )
        fits = budget is None or len(rows.ipc) + _COPY_ENVELOPE_ALLOWANCE_BYTES <= budget
        return rows if fits else None

    def copy_budget_bytes(self) -> int | None:
        """the bytes one ``l3.tx.copy`` request is sized to: the hub's announced request cap, or its reply cap when
        it announces none apart, under :data:`_COPY_REQUEST_CEILING_BYTES` and the broker's ``max_payload``; None
        until the hub has announced one.

        A copy cut at a fixed thousand rows sent fifty requests for a 50,000-row reload, each a round trip and a
        ``COPY`` of its own, which cost the database two and a half times one ``COPY`` of the rows. Sized by
        bytes, a reload is a few requests. A hub that announces no cap keeps the fixed batches its requests
        were sized for.

        :return: the budget, in bytes, or None
        :rtype: int | None
        """
        return _copy_request_budget(
            self._backend.announced_request_cap or self._backend.announced_reply_cap, self._backend.broker_max_payload
        )

    def copy_request_bytes(self, table: str, columns: Sequence[str], records: Sequence[Sequence[Any]]) -> int:
        """the bytes of the JSON ``l3.tx.copy`` message :meth:`copy_records_to_table` sends for ``records``.

        built and encoded exactly as it is sent, so a caller sizing a copy for the bus measures what
        goes on it. To a hub that reads a copy's rows as Arrow the request goes as Arrow only when that fits the
        same budget (:meth:`_copy_arrow_rows`), so a copy sized by this fits it either way.

        :param table: the table copied into
        :ptype table: str
        :param columns: the columns each row supplies, in order
        :ptype columns: Sequence[str]
        :param records: the rows' values
        :ptype records: Sequence[Sequence[Any]]
        :return: the size of the request, in bytes
        :rtype: int
        :raises DataLayerUnavailableError: when no identity token is available, as sending would
        """
        return len(
            self._backend.encode_request(
                Subjects.l3_tx("copy", namespace=self._backend.ns).path, self._copy_payload(table, columns, records)
            )
        )

    async def copy_records_to_table(
        self,
        table_name: str,
        *,
        records: Sequence[Sequence[Any]],
        columns: Sequence[str],
        schema_name: str | None = None,
        timeout: float | None = None,
        append: bool = False,
        conflict_columns: Sequence[str] = (),
        update_columns: Sequence[str] = (),
        text_cast: Mapping[str, str] | None = None,
    ) -> str:
        """bulk-insert ``records`` into ``table_name`` with ``COPY``, in the open transaction.

        mirrors :meth:`asyncpg.Connection.copy_records_to_table`: the broker runs it on the
        transaction's pinned connection (the ``l3.tx.copy`` request). insert-only: a key already
        held fails the copy, and so the transaction. only inside a transaction, where the broker
        holds a connection to copy on; the table is resolved in the namespace bound at ``tx.begin``.

        **An upsert** (``conflict_columns``, the table's key): the rows go only through the hub's Arrow write door
        (:data:`~threetears.core.backends.arrow_copy.WRITE_ARROW_FIELD`), the envelope saying ``on_conflict:
        "update"`` with the key and ``update_columns`` (none makes it ``DO NOTHING``), so the hub stages them and merges
        them in one ``INSERT ... ON CONFLICT`` statement, the one :meth:`write_arrow_rows` sends for an Arrow table. A
        JSON request never carries those fields (the hub refuses them there). When the hub announced no door, this
        process has no pyarrow, or the rows' Arrow is past one request's budget, nothing is sent and
        :class:`~threetears.core.backends.arrow_copy.ArrowWriteDoorClosedError` says so: the caller writes the rows
        another way.

        **A plain copy or an append to a hub with the door** (``write_arrow``): the rows go only as Arrow. Rows whose
        Arrow is past one request are answered :class:`~threetears.core.backends.arrow_copy.ArrowWriteDoorClosedError`
        with ``past_budget``, nothing sent, for the caller to halve (``SqlL3Backend._copy_halving``, the one halving of
        every door write). To a hub without the door that reads an Arrow copy (``copy_arrow``) they go as JSON, which
        the copy's measure sized, counted (``nats_proxy.copy_json``).

        **A jsonb or vector column** (``text_cast``): the rows go only as Arrow, to a hub that announced
        ``write_arrow_json_vector``, each such column an Arrow ``string`` holding the text today's ``INSERT`` binds
        (:func:`~threetears.core.backends.arrow_copy.copy_rows_arrow`), never among ``json_columns``: the hub casts it to
        the column's type. Never JSON (the hub's JSON copy refuses those columns): rows whose Arrow is past one request,
        a plain copy's, an append's or an upsert's, are answered
        :class:`~threetears.core.backends.arrow_copy.ArrowWriteDoorClosedError` with ``past_budget``, nothing sent, for
        the caller to halve (``SqlL3Backend._copy_halving``). To a hub without the announcement nothing is sent and that
        error says so (:data:`~threetears.core.backends.arrow_copy.NO_JSON_VECTOR_DOOR`).

        :param table_name: the table copied into
        :ptype table_name: str
        :param records: the rows' values, each in the order of ``columns``
        :ptype records: Sequence[Sequence[Any]]
        :param columns: the columns each row supplies
        :ptype columns: Sequence[str]
        :param schema_name: refused when given: the session's namespace names the schema
        :ptype schema_name: str | None
        :param timeout: unused; the backend's timeout bounds the request
        :ptype timeout: float | None
        :param append: the rows are a versioned table's new versions (:data:`APPEND_FIELD`): the broker notes them a row
            each, never marking the transaction whole
        :ptype append: bool
        :param conflict_columns: an upsert's conflict target, the table's primary key; empty for new rows
        :ptype conflict_columns: Sequence[str]
        :param update_columns: the columns an upsert's ``DO UPDATE`` sets; empty for ``DO NOTHING``
        :ptype update_columns: Sequence[str]
        :param text_cast: the jsonb and vector columns, by name, each to its type tag (``"jsonb"``, ``"vector"``), their
            values as bound (``normalize_write_value``'s): sent as the text the hub casts
        :ptype text_cast: Mapping[str, str] | None
        :return: the asyncpg-shape status tag, ``"COPY <rows>"``: the rows the hub's statement counted (an upsert's
            inserted and updated, a held row it left alone not among them), else the rows sent
        :rtype: str
        :raises ValueError: when no transaction is open, ``schema_name`` is given, or ``update_columns`` or ``append``
            is given beside no conflict target or beside one
        :raises ArrowWriteDoorClosedError: for an upsert the hub's door does not take, rows past one request to a hub
            with the door, or a jsonb or vector column to a hub that did not announce it; nothing sent
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        del timeout
        if self.tx_id is None:
            raise ValueError(
                "copy_records_to_table runs only inside an open transaction: the broker copies on the "
                "transaction's pinned connection (l3.tx.copy)"
            )
        if schema_name is not None:
            raise ValueError(
                "schema_name= is not allowed on the L3 rail; the namespace is declared at "
                "conn.transaction(namespace=...) and bound on the broker for the session"
            )
        if update_columns and not conflict_columns:
            raise ValueError(f"{table_name}: update_columns are an upsert's, which names its conflict_columns")
        if conflict_columns and append:
            raise ValueError(f"{table_name}: an append is no upsert")
        if text_cast and not (self.write_arrow_json_vector and arrow_copy_available()):
            raise ArrowWriteDoorClosedError(
                f"{table_name}: the hub holding this transaction announced no Arrow write of jsonb or vector columns "
                f"({WRITE_ARROW_JSON_VECTOR_FIELD})",
                reason=NO_JSON_VECTOR_DOOR,
            )
        if conflict_columns:
            return await self._upsert_records(table_name, records, columns, conflict_columns, update_columns, text_cast)
        if text_cast:
            return await self._copy_text_cast(table_name, records, columns, text_cast, append=append)
        # a page of rows: its values converted and the request encoded on a thread, never the loop; as Arrow to a
        # hub that reads it (laid out by Arrow, its rows never JSON), else as JSON
        if self.write_arrow and self.copy_arrow and arrow_copy_available():
            # a hub with the write door: Arrow or nothing, the caller halving rows past one request
            # (SqlL3Backend._copy_halving), as an upsert's are; never the JSON request
            rows = await _on_copy_thread(
                self._fitting_arrow_rows, table_name, columns, records, asyncio.get_running_loop()
            )
            if rows is None:
                raise ArrowWriteDoorClosedError(
                    f"{table_name}: the rows' Arrow is past one copy request's budget",
                    reason="the arrow rows are past the request budget",
                    past_budget=True,
                )
        else:
            rows = (
                await _on_copy_thread(self._copy_arrow_rows, table_name, columns, records, asyncio.get_running_loop())
                if self.copy_arrow and arrow_copy_available()
                else None
            )
        subject = Subjects.l3_tx("copy", namespace=self._backend.ns).path
        appending: dict[str, bool] = {APPEND_FIELD: True} if append else {}
        if rows is None:
            if not self.copy_arrow:
                slow_path("nats_proxy.copy_json", len(records), "the hub reads no arrow copy")
            elif not arrow_copy_available():
                slow_path("nats_proxy.copy_json", len(records), "pyarrow is not installed")
            payload = await _on_copy_thread(
                functools.partial(self._copy_payload, append=append), table_name, columns, records
            )
            response = await self.tx_request(subject, payload, offload_encode="copy")
        else:
            envelope = self._copy_envelope(table_name, columns, rows)
            response = await self.tx_request(
                subject, {**envelope, **appending}, offload_encode="copy", rows_ipc=rows.ipc
            )
        if not response.get("success", False):
            self._backend.raise_for_failed_reply(response, "tx.copy")
        row_count = response.get("row_count")
        copied = row_count if isinstance(row_count, int) and not isinstance(row_count, bool) else len(records)
        return f"COPY {copied}"

    async def _copy_text_cast(
        self,
        table_name: str,
        records: Sequence[Sequence[Any]],
        columns: Sequence[str],
        text_cast: Mapping[str, str],
        *,
        append: bool,
    ) -> str:
        """:meth:`copy_records_to_table`'s plain copy or append of rows with a jsonb or vector column: one Arrow request,
        each such column the text the hub casts, or nothing sent. Rows whose Arrow is past one request (Arrow lays some
        rows out wider than the JSON that sized them: small integers, nulls) are answered
        :class:`~threetears.core.backends.arrow_copy.ArrowWriteDoorClosedError` with ``past_budget``, as an upsert's
        are: the JSON request, a plain copy's other answer to that, is one the hub refuses for these columns. The
        caller halves them (``SqlL3Backend._copy_halving``, the one halving of every door write), never this
        connection, which answers for one request.

        :param table_name: the table
        :ptype table_name: str
        :param records: the rows' values, each in the order of ``columns``
        :ptype records: Sequence[Sequence[Any]]
        :param columns: the columns each row supplies
        :ptype columns: Sequence[str]
        :param text_cast: the jsonb and vector columns, each to its type tag
        :ptype text_cast: Mapping[str, str]
        :param append: the rows are a versioned table's new versions (:data:`APPEND_FIELD`)
        :ptype append: bool
        :return: ``"COPY <rows>"``, the rows the hub's statement counted
        :rtype: str
        :raises ArrowWriteDoorClosedError: when the rows' Arrow is past one request's budget; nothing is sent
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        rows = await _on_copy_thread(
            self._fitting_arrow_rows, table_name, columns, records, asyncio.get_running_loop(), text_cast
        )
        if rows is None:
            raise ArrowWriteDoorClosedError(
                f"{table_name}: the rows' Arrow is past one copy request's budget",
                reason="the arrow rows are past the request budget",
                past_budget=True,
            )
        subject = Subjects.l3_tx("copy", namespace=self._backend.ns).path
        appending: dict[str, bool] = {APPEND_FIELD: True} if append else {}
        envelope = self._copy_envelope(table_name, columns, rows)
        response = await self.tx_request(subject, {**envelope, **appending}, offload_encode="copy", rows_ipc=rows.ipc)
        if not response.get("success", False):
            self._backend.raise_for_failed_reply(response, "tx.copy")
        row_count = response.get("row_count")
        copied = row_count if isinstance(row_count, int) and not isinstance(row_count, bool) else len(records)
        return f"COPY {copied}"

    async def _upsert_records(
        self,
        table_name: str,
        records: Sequence[Sequence[Any]],
        columns: Sequence[str],
        conflict_columns: Sequence[str],
        update_columns: Sequence[str],
        text_cast: Mapping[str, str] | None = None,
    ) -> str:
        """:meth:`copy_records_to_table`'s upsert: one Arrow ``l3.tx.copy`` through the write door, or nothing sent.

        Why the door and not a multi-row ``INSERT``: an ``INSERT`` of a thousand rows binds up to 32,000 parameters,
        and the hub's database driver prepares and encodes each value on its event loop, about 20 ms held a statement.
        Through the door a worker process encodes the rows; the hub's loop reads a small envelope. The staged write is
        2-3 statements at the hub against one, even with the ``INSERT`` or faster from 64 rows up on both engines.

        The rows are Python values here, converted to Arrow once, on the copy build thread taking turns with the loop
        (:func:`~threetears.core.backends.arrow_copy.copy_rows_arrow`), never on the loop.

        :param table_name: the table
        :ptype table_name: str
        :param records: the rows' values, each in the order of ``columns``, sent in this order (the hub locks them so)
        :ptype records: Sequence[Sequence[Any]]
        :param columns: the columns each row supplies
        :ptype columns: Sequence[str]
        :param conflict_columns: the conflict target, the table's primary key
        :ptype conflict_columns: Sequence[str]
        :param update_columns: the columns the ``DO UPDATE`` sets; empty for ``DO NOTHING``
        :ptype update_columns: Sequence[str]
        :param text_cast: the jsonb and vector columns, each to its type tag, sent as the text the hub casts
        :ptype text_cast: Mapping[str, str] | None
        :return: ``"COPY <rows>"``, the rows the hub's statement counted
        :rtype: str
        :raises ArrowWriteDoorClosedError: when the hub announced no door, pyarrow is missing, or the rows' Arrow is
            past one request's budget; nothing is sent
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        if not self.write_arrow:
            raise ArrowWriteDoorClosedError(
                f"{table_name}: the hub holding this transaction announced no Arrow write door (write_arrow)",
                reason="the hub announced no arrow write door",
            )
        if not arrow_copy_available():
            raise ArrowWriteDoorClosedError(
                f"{table_name}: an upsert through the Arrow write door needs pyarrow", reason="pyarrow is not installed"
            )
        rows = await _on_copy_thread(
            self._fitting_arrow_rows, table_name, columns, records, asyncio.get_running_loop(), text_cast
        )
        if rows is None:
            raise ArrowWriteDoorClosedError(
                f"{table_name}: the rows' Arrow is past one copy request's budget",
                reason="the arrow rows are past the request budget",
                past_budget=True,
            )
        envelope = {
            **self._copy_envelope(table_name, columns, rows),
            ON_CONFLICT_FIELD: "update",
            CONFLICT_COLUMNS_FIELD: list(conflict_columns),
            UPDATE_COLUMNS_FIELD: list(update_columns),
        }
        subject = Subjects.l3_tx("copy", namespace=self._backend.ns).path
        response = await self.tx_request(subject, envelope, offload_encode="copy", rows_ipc=rows.ipc)
        if not response.get("success", False):
            self._backend.raise_for_failed_reply(response, "tx.copy")
        row_count = response.get("row_count")
        counted = row_count if isinstance(row_count, int) and not isinstance(row_count, bool) else len(records)
        return f"COPY {counted}"

    async def write_arrow_rows(
        self,
        table_name: str,
        rows: Any,
        *,
        conflict_columns: Sequence[str] = (),
        update_columns: Sequence[str] = (),
        delete: bool = False,
        max_rows: int | None = None,
        append: bool = False,
    ) -> int:
        """write an Arrow table's rows to ``table_name`` in the open transaction, through the hub's Arrow write door.

        The door (:data:`~threetears.core.backends.arrow_copy.WRITE_ARROW_FIELD`, ``WIRE.md``) is an Arrow
        ``l3.tx.copy`` whose envelope says what the rows are: new rows (neither ``conflict_columns`` nor
        ``delete``), an upsert (``conflict_columns``, the table's key, and ``update_columns``, the ``DO UPDATE``'s;
        none makes it ``DO NOTHING``) or keys to delete (``delete``: the rows' columns are exactly the table's key).
        The hub stages the rows and merges them in one statement, so the table's row triggers fire as for the same
        statement sent with ``VALUES``.

        The rows are cut into requests by Arrow slices, each request within the copy budget
        (:meth:`copy_budget_bytes`, else the ceiling and the server's ``max_payload``) with room for the envelope, and
        each slice's IPC stream is written on the copy build thread, taking turns with this loop: the rows never become
        Python values. With ``max_rows``, no request carries more rows than that either: the hub runs each request as
        one statement under the transaction's statement timeout, so a statement's rows bound its time where its bytes
        alone do not.

        :param table_name: the table
        :ptype table_name: str
        :param rows: the rows, each column of a type the door carries
            (:func:`~threetears.core.backends.arrow_copy.planned_write_table`)
        :ptype rows: pyarrow.Table
        :param conflict_columns: an upsert's conflict target, the table's primary key
        :ptype conflict_columns: Sequence[str]
        :param update_columns: the columns an upsert's ``DO UPDATE`` sets
        :ptype update_columns: Sequence[str]
        :param delete: the rows are keys to delete
        :ptype delete: bool
        :param max_rows: the most rows one request carries, at least one; None for the budget's bytes alone
        :ptype max_rows: int | None
        :param append: the rows are a versioned table's new versions or "gone" markers (:data:`APPEND_FIELD`): the hub
            inserts them with no conflict clause and notes them a row each
        :ptype append: bool
        :return: the rows the hub's statements counted: inserted, upserted or deleted
        :rtype: int
        :raises ValueError: when no transaction is open, one row alone is past the budget, or ``max_rows`` is under one
        :raises ArrowWriteDoorClosedError: when the hub announced no write door (a ``ValueError``)
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        if self.tx_id is None:
            raise ValueError("write_arrow_rows runs only inside an open transaction (l3.tx.copy)")
        if max_rows is not None and max_rows < 1:
            raise ValueError(f"{table_name}: max_rows must be at least 1, got {max_rows}")
        if not self.write_arrow:
            raise ArrowWriteDoorClosedError(
                "the hub holding this transaction announced no Arrow write door (write_arrow): it would insert the rows",
                reason="the hub announced no arrow write door",
            )
        if append and (delete or conflict_columns):
            raise ValueError(f"{table_name}: an append is neither an upsert nor a delete")
        fields: dict[str, Any] = {}
        if append:
            fields[APPEND_FIELD] = True
        elif delete:
            fields[DELETE_FIELD] = True
        elif conflict_columns:
            fields[ON_CONFLICT_FIELD] = "update"
            fields[CONFLICT_COLUMNS_FIELD] = list(conflict_columns)
            fields[UPDATE_COLUMNS_FIELD] = list(update_columns)
        budget = (
            self.copy_budget_bytes()
            or _copy_request_budget(_COPY_REQUEST_CEILING_BYTES, self._backend.broker_max_payload)
            or _COPY_REQUEST_CEILING_BYTES
        )
        limit = max(1, budget - _COPY_ENVELOPE_ALLOWANCE_BYTES)
        subject = Subjects.l3_tx("copy", namespace=self._backend.ns).path
        loop = asyncio.get_running_loop()
        total = int(rows.num_rows)
        cap = total if max_rows is None else max_rows
        start = 0
        count = min(first_request_rows(rows, limit), cap) if total else 0
        written = 0
        while start < total:
            sent, count = await _on_copy_thread(write_request_rows, rows, start, min(count, cap), limit, loop)
            envelope = {**self._copy_envelope(table_name, rows.column_names, sent), **fields}
            response = await self.tx_request(subject, envelope, offload_encode="copy", rows_ipc=sent.ipc)
            if not response.get("success", False):
                self._backend.raise_for_failed_reply(response, "tx.copy")
            row_count = response.get("row_count")
            written += row_count if isinstance(row_count, int) and not isinstance(row_count, bool) else count
            start += count
        return written

    async def abort_tx(self) -> None:
        """send ``tx.rollback`` and clear the local tx_id.

        invoked by :class:`_ProxyTransaction.__aexit__` on an exception
        path and by :class:`_ProxyAcquireCM.__aexit__` as a safety net
        when a caller forgets to end the transaction. idempotent on
        double-call so the two exit hooks can both fire without
        hitting the broker twice. name is public because the safety-net
        exit hook lives in a sibling class and must call this method
        without crossing the private-boundary contract.

        :return: None
        :rtype: None
        """
        tx_id = self.tx_id
        if tx_id is None:
            return
        payload: dict[str, Any] = {
            "correlation_id": str(uuid7()),
            "identity_token": self._backend.forwarded_identity_token(),
            "tx_id": str(tx_id),  # convert at border: NATS l3.tx.rollback request payload field
        }
        subject = Subjects.l3_tx("rollback", namespace=self._backend.ns).path
        # nothing the session wrote landed, so no collection settling it may be handed a token
        forget_reply_generations("its transaction was rolled back")
        try:
            await self.tx_request(subject, payload)
        finally:
            # clear the tx_id even on network failure so subsequent
            # ops on this connection route through the outside-tx
            # path instead of trying to speak to a dead session.
            self.tx_id = None


class _ProxyTransaction:
    """asyncpg-Transaction-shaped context manager.

    on ``__aenter__`` requests ``l3.tx.begin`` and pins the returned
    ``tx_id`` on the connection. on clean ``__aexit__`` sends
    ``l3.tx.commit``; on exception sends ``l3.tx.rollback``. nested
    transactions raise because the broker does not implement
    savepoints yet and tools should not pretend they do.

    :param connection: owning proxy connection
    :ptype connection: _ProxyConnection
    :param backend: backend instance for NATS routing
    :ptype backend: NatsProxyL3Backend
    :param namespace: optional logical namespace name; when supplied
        the tx.begin payload carries this value verbatim so the broker
        binds ``SET search_path`` to the namespace's (possibly remote)
        schema, enabling cross-agent workspace operations per WS-ACL-06.
        when ``None`` (today's default) the backend's default namespace
        is used, preserving pre-WS-ACL-06 behavior for non-workspace
        callers.
    :ptype namespace: str | None
    """

    def __init__(
        self,
        connection: "_ProxyConnection",
        backend: "NatsProxyL3Backend",
        namespace: str | None = None,
        *,
        timeout_ms: int | None = None,
    ) -> None:
        """capture the owning connection and backend.

        :param connection: owning connection
        :ptype connection: _ProxyConnection
        :param backend: backend instance
        :ptype backend: NatsProxyL3Backend
        :param namespace: logical namespace the session binds to, or
            ``None`` for the backend default
        :ptype namespace: str | None
        :param timeout_ms: the transaction's deadline (:meth:`_ProxyConnection.transaction`); None for the backend's
            ``timeout_ms``
        :ptype timeout_ms: int | None
        :return: None
        :rtype: None
        """
        self._connection = connection
        self._backend = backend
        self._namespace = namespace
        self._timeout_ms = timeout_ms

    async def __aenter__(self) -> "_ProxyTransaction":
        """send ``l3.tx.begin`` and pin the returned tx_id on the connection.

        :return: self
        :rtype: _ProxyTransaction
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        :raises RuntimeError: when nested on an already-open tx
        """
        if self._connection.tx_id is not None:
            raise RuntimeError(
                "NatsProxyL3Backend does not support nested transactions; "
                "commit or rollback the outer tx before starting another",
            )
        # WS-ACL-06: when the caller specified namespace= on
        # .transaction(), ship that value so the broker binds the
        # session's search_path to the namespace's schema (possibly a
        # remote agent's schema under a grant). absent an explicit
        # value we preserve today's behavior and bind to the caller's
        # default agent namespace.
        effective_namespace = self._namespace if self._namespace is not None else self._backend.default_namespace
        payload: dict[str, Any] = {
            "correlation_id": str(uuid7()),
            "identity_token": self._backend.forwarded_identity_token(),
            "namespace": effective_namespace,
            "statement_timeout_ms": self._backend.timeout_ms if self._timeout_ms is None else self._timeout_ms,
        }
        # every request of the session, its begin first, waits as long as its deadline allows
        self._connection.tx_timeout_ms = self._timeout_ms
        subject = Subjects.l3_tx("begin", namespace=self._backend.ns).path
        # the begin is shielded: a caller cancelled while it waits for the answer (a sibling task's failure, a
        # shutdown) leaves the hub holding a session no one ends, its connection taken from the hub's pool until the
        # idle sweep rolls it back. The election replay of 2026-11-21 left one a minute so, each begun as a failed
        # load cancelled its other states. So the begin runs to its answer, and a session it opened is rolled back.
        begin = asyncio.ensure_future(self._connection.tx_request(subject, payload))
        try:
            response = await asyncio.shield(begin)
        except asyncio.CancelledError:
            ending = asyncio.ensure_future(self._roll_back_begun(begin))
            _hold_begun(ending)
            raise
        if not response.get("success", False):
            self._backend.raise_for_failed_reply(response, "tx.begin")
        # a hub that reads a copy's rows as Arrow says so here; one that does not is sent JSON
        self._connection.copy_arrow = response.get(COPY_ARROW_FIELD) is True
        # and one with the Arrow write door says so too; one without it is sent no Arrow upsert or delete
        self._connection.write_arrow = response.get(WRITE_ARROW_FIELD) is True
        # and one whose Arrow writes carry jsonb and vector columns says so too; missing (an older hub) is false
        self._connection.write_arrow_json_vector = response.get(WRITE_ARROW_JSON_VECTOR_FIELD) is True
        # a hub that announces its caps here sizes the session's copies from its first request
        self._backend.remember_reply_cap(response.get("max_reply_bytes"))
        request_cap = response.get("max_request_bytes")
        if isinstance(request_cap, int) and not isinstance(request_cap, bool) and request_cap > 0:
            self._backend.announced_request_cap = request_cap
        raw_tx_id = response.get("tx_id")
        if not isinstance(raw_tx_id, str):
            raise DataLayerUnavailableError(
                "tx.begin response missing tx_id",
            )
        self._connection.tx_id = UUID(raw_tx_id)
        return self

    async def _roll_back_begun(self, begin: asyncio.Future[dict[str, Any]]) -> None:
        """roll back the session a begin opened for a caller cancelled while it waited: once the begin is answered,
        ``l3.tx.rollback`` for its ``tx_id``. A begin that failed opened nothing; a rollback that fails is logged, and
        the hub's idle sweep ends the session as before.

        :param begin: the begin's request, running
        :ptype begin: asyncio.Future[dict[str, Any]]
        :return: nothing
        :rtype: None
        """
        try:
            response = await begin
        except (
            Exception
        ) as exc:  # prawduct:allow prawduct/broad-except -- said, never raised: no caller waits for this task
            contain(
                exc,
                log=_logger,
                what="a begin for a cancelled caller failed or went unanswered; it opened no session to end",
            )
            return
        tx_id = response.get("tx_id")
        if not response.get("success", False) or not isinstance(tx_id, str):
            return
        payload: dict[str, Any] = {
            "correlation_id": str(uuid7()),
            "identity_token": self._backend.forwarded_identity_token(),
            "tx_id": tx_id,
        }
        try:
            await self._connection.tx_request(Subjects.l3_tx("rollback", namespace=self._backend.ns).path, payload)
        except (
            Exception
        ) as exc:  # prawduct:allow prawduct/broad-except -- logged; the hub's idle sweep rolls the session back
            contain(
                exc,
                log=_logger,
                what="a transaction begun for a cancelled caller could not be rolled back; the hub's idle sweep ends it",
                extra={"tx_id": tx_id},
            )

    async def __aexit__(
        self,
        exc_type: Any,
        exc_val: Any,
        exc_tb: Any,
    ) -> None:
        """commit on clean exit, rollback on exception.

        always clears :attr:`_ProxyConnection.tx_id` so subsequent
        ops on the same connection fall back to the outside-tx path.

        :param exc_type: exception type or None
        :ptype exc_type: Any
        :param exc_val: exception value or None
        :ptype exc_val: Any
        :param exc_tb: exception traceback or None
        :ptype exc_tb: Any
        :return: None
        :rtype: None
        :raises DataLayerUnavailableError: when the commit goes unanswered or fails, or as
            :meth:`NatsProxyL3Backend.raise_for_failed_reply` for its failed reply; a rollback that fails or goes
            unanswered is logged, so the exception that ended the transaction is the one raised
        """
        tx_id = self._connection.tx_id
        if tx_id is None:
            return
        payload: dict[str, Any] = {
            "correlation_id": str(uuid7()),
            "identity_token": self._backend.forwarded_identity_token(),
            "tx_id": str(tx_id),  # convert at border: NATS l3.tx.commit/rollback request payload field
        }
        action: Literal["commit", "rollback"] = "rollback" if exc_type is not None else "commit"
        folded: dict[str, dict[tuple[str, ...], Any]] = {}
        for table, rows in self._connection.tx_changed_rows:
            held = folded.setdefault(table, {})
            for row in rows:
                held[tuple(str(each) for each in row["ids"])] = row
        named = {table: list(rows.values()) for table, rows in folded.items() if rows}
        self._connection.tx_changed_rows = ()
        if action == "commit" and named:
            payload[CHANGED_ROWS_FIELD] = named
        files = named_delta_files() if action == "commit" else {}
        if files:
            # saved before this commit; the broker names each in the epoch records it writes for the commit
            payload[DELTA_FILES_FIELD] = files
            copied = named_copy_prefixes()
            if copied:
                # key prefixes the commit dropped from the copy only, and its writes' reach of each such table: the
                # broker records each such table whole by them, running no statement for the copy prefixes
                payload[COPY_PREFIXES_FIELD] = {table: dict(entry) for table, entry in copied.items()}
            scopes = named_commit_scopes()
            if scopes:
                # the states the commit touched: a record the broker writes keys unknown names them, so a lost
                # delta file of a commit too big to list is recovered by its states, never the table (decision 31)
                payload[COMMIT_SCOPES_FIELD] = list(scopes)
        s_min = named_commit_s_min() if action == "commit" else None
        if s_min is not None:
            # the lowest row epoch the commit stamped: the broker names it on every epoch record of the commit, so a
            # restore's scrub proves its margin held (design-append-only-l3.md, decision 3)
            payload[COMMIT_S_MIN_FIELD] = s_min
        s_max = named_commit_s_max() if action == "commit" else None
        if s_max is not None:
            # the highest: with s_min the commit's bracket, which the durable list of delta files keeps so the writer
            # reads the commit's rows back by an epoch range once its record has left the log (plan T9). A broker
            # built before the field drops it
            payload[COMMIT_S_MAX_FIELD] = s_max
        if action == "commit":
            # the writer's tables with a durable list: the broker keeps their records until each list holds them, so no
            # record leaves the log unlisted (plan 2 T7b). A broker built before the field drops it
            self._backend.name_listed_tables(payload)
        subject = Subjects.l3_tx(action, namespace=self._backend.ns).path
        if action == "rollback":
            # nothing the session wrote lands, so no collection settling it may be handed a token
            forget_reply_generations("its transaction was rolled back")
        try:
            try:
                response = await self._connection.tx_request(subject, payload)
            except DataLayerUnavailableError as exc:
                # no reply, so the commit's outcome is unknown: hand out no earlier commit's token
                forget_reply_generations(f"its {action} got no reply")
                if action == "commit":
                    raise
                # a rollback no hub answered changes nothing: the session never commits, since the hub
                # holding it rolls it back when it stops or the session idles out. The exception in
                # flight is what the caller must see, not this.
                contain(
                    exc,
                    log=_logger,
                    what="proxy tx.rollback got no answer; the transaction does not commit, and the error that ended it is raised",
                    extra={"tx_id": str(tx_id)},
                )
                return
            except BaseException:
                forget_reply_generations(f"its {action} got no reply")
                raise
            if response.get("success", False) and action == "commit":
                record_reply_generations(response, ends_write=True)
            if not response.get("success", False):
                # swallow the failure on the rollback path (we already
                # have an exception in flight) but surface it on the
                # commit path so the caller learns the DB did not
                # persist their work.
                if action == "commit":
                    forget_reply_generations("its commit was refused")
                    self._backend.raise_for_failed_reply(response, "tx.commit")
                _logger.warning(
                    "proxy tx.rollback reported failure: %s",
                    response.get("error_message"),
                )
        finally:
            self._connection.tx_id = None


class _ProxyPoolTransactionCM:
    """pool-level ``async with`` wrapper combining acquire + transaction.

    returned by :meth:`NatsProxyL3Backend.transaction`. compresses the
    two-level ``async with pool.acquire() as conn: async with
    conn.transaction(namespace=...):`` dance into a single
    ``async with pool.transaction(namespace=...) as conn:`` so
    workspace tools can express a cross-agent transactional write in
    one step.

    the yielded value is the :class:`_ProxyConnection` pinned to the
    broker-minted ``tx_id``; every ``execute`` / ``fetch`` /
    ``fetchrow`` call the caller issues against THIS connection routes
    through the session.

    cleanup on exit:

    1. if the transaction body raised, the inner
       :class:`_ProxyTransaction` sends rollback on its own
       ``__aexit__``; this wrapper then runs the outer
       :class:`_ProxyAcquireCM` exit which is a no-op because
       ``tx_id`` has already been cleared.
    2. if the body ran cleanly the inner commit fires, the acquire
       wrapper exits cleanly, and the connection is considered
       released.

    :param backend: backend instance for NATS routing
    :ptype backend: NatsProxyL3Backend
    :param namespace: logical namespace the session binds to
    :ptype namespace: str | None
    """

    def __init__(
        self,
        backend: "NatsProxyL3Backend",
        namespace: str | None,
    ) -> None:
        """capture the backend + namespace for deferred acquire at enter.

        :param backend: backend instance
        :ptype backend: NatsProxyL3Backend
        :param namespace: logical namespace the session binds to
        :ptype namespace: str | None
        :return: None
        :rtype: None
        """
        self._backend = backend
        self._namespace = namespace
        self._acquire_cm: _ProxyAcquireCM | None = None
        self._tx_cm: _ProxyTransaction | None = None

    async def __aenter__(self) -> "_ProxyConnection":
        """acquire a connection, begin a tx, and return the pinned conn.

        :return: proxy connection with ``tx_id`` set
        :rtype: _ProxyConnection
        :raises DataLayerUnavailableError: on a failed reply, or as :meth:`NatsProxyL3Backend.raise_for_failed_reply`
        """
        self._acquire_cm = _ProxyAcquireCM(self._backend)
        conn = await self._acquire_cm.__aenter__()
        self._tx_cm = conn.transaction(namespace=self._namespace)
        await self._tx_cm.__aenter__()
        return conn

    async def __aexit__(
        self,
        exc_type: Any,
        exc_val: Any,
        exc_tb: Any,
    ) -> None:
        """commit/rollback the tx, then run the acquire safety-net.

        :param exc_type: exception type or None
        :ptype exc_type: Any
        :param exc_val: exception value or None
        :ptype exc_val: Any
        :param exc_tb: exception traceback or None
        :ptype exc_tb: Any
        :return: None
        :rtype: None
        """
        try:
            if self._tx_cm is not None:
                await self._tx_cm.__aexit__(exc_type, exc_val, exc_tb)
        finally:
            if self._acquire_cm is not None:
                await self._acquire_cm.__aexit__(exc_type, exc_val, exc_tb)
