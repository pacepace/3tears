"""A long operation a pod runs in the background: started (or requested) by one tool, reported by another.

**Why two tools, not one.** Some operations a tool pod runs on request take minutes (a
load from a warehouse, a rebuild of every map layer), longer than the hub waits on a tool
call. A tool that awaited one would answer every successful run with a timeout. So the
start tool begins the run and answers at once, and the status tool says whether it is
running and how the last one ended.

**One run at a time, and one way in.** :meth:`BackgroundOperation.start` is the only way
to begin a run, whether a pod starts one itself (a first load when its tables are empty,
:meth:`BackgroundOperation.start_when_needed`) or a caller asks through a tool, so
:attr:`~BackgroundOperation.running` and :attr:`~BackgroundOperation.last` describe every
run. Two tools start one, for two kinds of operation:

- :class:`StartOperationTool`, for an operation a second run of would repeat: a start while one
  runs is refused, answered :data:`~threetears.agent.tools.base_tool.CONFLICT`.
- :class:`RequestOperationTool`, for an operation that drains requests (its body a
  ``CoalescedRun.drain``, built with ``request=``): :meth:`BackgroundOperation.request` records the
  request and starts a run, and a request while one runs is never refused nor lost: the run in
  progress is followed by one more, which takes it (the drain may already have made its last look
  for requests).

:class:`OperationStatusTool` reports either kind.

**Each run has an id, so a caller can wait for its own.** A run is given an id (:attr:`OperationOutcome.run_id`,
a UUIDv7 string) when it starts. The start or request tool's answer carries the id of the run that takes the
call (``run_id`` in its metadata), and the status tool reports the id of the run in progress (``run_id``), of
the last run (``last.run_id``) and of the runs that ended on the replica answering (``ended_run_ids``, newest
first), so a caller waiting for the run it asked for matches that run exactly, even when another replica, whose
own earlier run ended later, answers the status. A run that ended may be in ``ended_run_ids`` and not be
``last``: a run that did nothing (``SharedOutcome(ran=)``) is never the last run, because the run before it already
took its request. A field that is absent, or None, comes from code that did not give runs ids: the caller falls
back to comparing times.

**A run that raises is kept as failed, with its reason.** The run is a background task
with no caller to raise to, so its exception is recorded on the outcome and logged; the
status tool reports it until the next run ends.

**The outcome lives in this process, and, when asked, beside the operation's lease.** A tool pod
runs as several replicas and a status call is answered by whichever takes it, so an outcome kept
only in the process that ran makes the answer depend on the replica. An operation built with
``shared=`` (:class:`SharedOutcome`) also writes each finished run to one key in its lease's bucket,
and :class:`OperationStatusTool` reports the newer of the replica's own last run and that record,
saying so when the run was another replica's. The newest run is the one that finished last; nothing
expires it. Without ``shared=`` a replica knows only its own runs, and a restarted pod reports
``idle`` until its next run ends. An operation whose result must be queried, or kept run by run,
records it in its own tables; this keeps only what the status tool reports.

**A run that did nothing is not the newest run.** An operation run over a ``CoalescedRun`` returns
at once, with a result saying so, on a replica that could not hold the lease: it ended, and it ran
nothing. Recorded, each such return would stand as the newest outcome and hide the load the other
replica is still running, or the one that last failed. ``SharedOutcome(ran=)`` says which results
are runs that did the work; one that is not is never written and never kept as the replica's last
run. That replica goes on reporting what it reported before: its last run that did something, the
record's, or, with neither, ``idle``. A run that did nothing is not a run, so a replica that has
made no other has none to report.

**A record that could not be written is written when the status is next asked.** A replica whose
own last run is newer than the record (the bucket was out of reach when the run ended) writes it
on its next status call, so the other replicas report it from then on.

**A run in progress on another replica.** A replica that is not running knows nothing of a run
another replica makes under the operation's lease, unless it asks the lease. An operation built
with ``shared_progress=`` (:class:`SharedProgress`) does: :class:`OperationStatusTool` then reports
``running`` while another replica holds the lease, with the progress that replica last reported.
Whether a run is in progress is the lease's to say (held, or not), never the age of a progress
entry; nothing here expires one.

**The record is an aid to the status, never a condition of the run.** A record that cannot be
written (the bucket is out of reach, the result does not serialise) or read (absent, written in a
form this code does not know) is logged, and the replica reports its own outcome as it would
without one. So replicas on code that writes no record and replicas that do run side by side.

Usage::

    load = BackgroundOperation("enr-load", loader.load, shared=SharedOutcome(lease, "enr-load"))
    server.register(StartOperationTool(name="enr.reload", description="...",
                                       operation=lambda: load, status_tool="enr.load_status"))
    server.register(OperationStatusTool(name="enr.load_status", description="...",
                                        operation=lambda: load))
    # out of reach, or refused by the database with a conflict or a deadlock: ask again
    not_yet = (DataLayerUnavailableError, asyncpg.SerializationError, asyncpg.DeadlockDetectedError)
    load.start_when_needed(loader.needs_load, retry_on=not_yet, retry_seconds=30)
    ...
    await load.stop()  # on shutdown

The tools take the operation through a callable, so a pod can register them before the
operation exists (its storage is reached only after it connects); until then both refuse
the call, saying so.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Generic, Literal, TypeVar
from uuid import uuid7

from threetears.core.serialization import json_datetime, serialize_to_json
from threetears.observe import cancel_and_wait, contain, get_logger

from threetears.agent.tools.base_tool import CONFLICT, TOOL_NOT_READY, MCPToolDefinition, TearsTool, ToolResult

if TYPE_CHECKING:
    from threetears.core.coordination.lease import KVLease

__all__ = [
    "BackgroundOperation",
    "OperationOutcome",
    "OperationState",
    "OperationStatusTool",
    "RecordedOutcome",
    "RequestOperationTool",
    "RunEnded",
    "RunningElsewhere",
    "SharedOutcome",
    "SharedProgress",
    "StartOperationTool",
]

log = get_logger(__name__)

ResultT = TypeVar("ResultT")

#: where an operation stands: never run since the process started, running, or how the last run ended
OperationState = Literal["idle", "running", "succeeded", "failed"]

#: the version both tools carry unless the pod names another
_DEFAULT_TOOL_VERSION: Final = "1.0"

#: what the shared outcome's key adds to the operation's lease key
_OUTCOME_SUFFIX: Final = ".outcome"

#: what the shared progress's key adds to the operation's lease key
_PROGRESS_SUFFIX: Final = ".progress"

#: the field of a progress entry that names the lease holder that wrote it
_PROGRESS_HOLDER: Final = "holder"

#: the field of a progress entry by which its writer says its work is over, though it holds the lease
_PROGRESS_OVER: Final = "work_over"

#: the field of a progress entry that names the holding of the lease it was written under: when the
#: lease was taken (``LeaseHolding.acquired_at``), in the one stored form of a datetime
_PROGRESS_HOLDING: Final = "holding"

#: the fields of a progress entry that are the record's own, never the run's
_PROGRESS_OWN: Final = frozenset({_PROGRESS_HOLDER, _PROGRESS_OVER, _PROGRESS_HOLDING})

#: how many of a replica's ended runs the status names by id (``ended_run_ids``), newest first
_ENDED_RUN_IDS: Final = 16

#: how many times a write of the shared outcome is tried again after another replica's write beat it
_DEFAULT_PUBLISH_ATTEMPTS: Final = 8

#: the most bytes one shared outcome record holds (:class:`SharedOutcome`). WHY: the record lives in the platform's
#: shared ``leases`` bucket, which the hub bounds at 1 MiB with ``discard: new`` -- a full bucket refuses every NEW key,
#: every lease acquire and cut claim included, on every pod. A record held a run's whole rendered result, and a drain's
#: result grows with the units it ran (the reports' load renders every refresh it made, each with a report per table),
#: so one record had no bound: on cobalt dev the bucket swung 687,009 <-> 974,180 bytes (93% of its bound) and refused
#: writes "maximum bytes exceeded" (2026-12-11). A lease envelope is ~140 bytes and the bucket is sized for ~4k of them;
#: 4 KiB is the size of ~30 envelopes, so a pod with a handful of operations takes well under 1% of the bucket with
#: its records. A record over it keeps everything but its result, which is replaced by a note of its size: the replica
#: that ran it reports the whole result from its own memory, and its log has it.
_OUTCOME_RECORD_MAX_BYTES: Final = 4096

#: the most characters of a failed run's reason (``<ExceptionType>: <message>``) the shared record keeps. WHY: an
#: exception's message has no bound (a driver error quoting its statement, a group of errors); the record says the
#: reason's type and its start, the replica's own status and its log keep it whole
_RECORDED_ERROR_CHARS: Final = 512

#: what both tools answer before the pod has built the operation
_NOT_READY: Final = "the pod is not ready to run this yet (its storage is still being reached); try again shortly"


@dataclass(frozen=True)
class OperationOutcome(Generic[ResultT]):
    """how one run ended.

    :ivar started_at: when the run began
    :ivar finished_at: when it ended
    :ivar result: what the run returned; None when it failed
    :ivar error: why it failed, as ``<ExceptionType>: <message>``; None when it succeeded
    :ivar run_id: the run's id, given when it started; None for a record written by code that gave
        runs no ids, and for a wait that failed before any run
    """

    started_at: datetime
    finished_at: datetime
    result: ResultT | None = None
    error: str | None = None
    run_id: str | None = None

    @property
    def succeeded(self) -> bool:
        """whether the run returned rather than raised.

        :return: True for a run that returned
        :rtype: bool
        """
        return self.error is None


#: the ways a run that returned can say it ended (:class:`RunEnded`)
_RUN_ENDINGS: Final = ("succeeded", "refused", "failed")


@dataclass(frozen=True, slots=True)
class RunEnded:
    """how a run that returned (raised nothing) says it ended, as an operation's status tool reads it from the run's
    result (``OperationStatusTool(ended=)``).

    A run may return without raising and still not have done its work: a load every scope of which was refused, the
    copy not ready for it. Said "succeeded", the status is wrong, not late. WHY (reports' prod, 2026-12-20): every LSF
    load was refused (waiting for the writer's copy: not_ready on 51 states, 1,804 runs behind) while the load status
    read "Ready" and "the last run succeeded". So a run's result says how it ended, and the tool words it so.

    :ivar ended: ``succeeded`` (the work was done), ``refused`` (it returned without doing the work, and says why) or
        ``failed`` (it returned a failure of its own rather than raising)
    :ivar why: why it was refused or failed, said in the status line in place of the result; required for those
    :raises ValueError: for another ending, or a refusal or failure with no why
    """

    ended: Literal["succeeded", "refused", "failed"]
    why: str | None = None

    def __post_init__(self) -> None:
        if self.ended not in _RUN_ENDINGS:
            raise ValueError(f"a run ends {', '.join(_RUN_ENDINGS)}, not {self.ended!r}")
        if self.ended != "succeeded" and not self.why:
            raise ValueError(f"a run that {self.ended} says why")


#: how the status line words each ending of the last run
_ENDED_WORDS: Final = {"succeeded": "succeeded", "refused": "was refused", "failed": "failed"}


@dataclass(frozen=True)
class RecordedOutcome:
    """a finished run as the shared record holds it.

    :ivar outcome: how the run ended; its ``result`` is the JSON form that was stored
        (:class:`SharedOutcome`), not what the run returned
    :ivar replica: the replica that ran it (its lease factory's ``pod_id``)
    :ivar own: whether that replica is the one reading
    """

    outcome: OperationOutcome[Any]
    replica: str
    own: bool


class SharedOutcome:
    """the newest finished run of one operation, kept beside its lease for every replica to report.

    One KV entry in the lease's bucket, under the lease's owner scope (``lease.stored_key``), so a pod
    granted its own keys of a shared bucket needs nothing more. :meth:`publish` writes a run unless
    the entry already holds one that finished later; the write is a compare-and-swap on the entry's
    revision, so of two replicas finishing together the later finish stands whichever writes first.
    Nothing expires the entry: it is replaced only by a run that finished later.

    **How a result is carried.** ``OperationOutcome.result`` is whatever the run returned, which a KV
    entry cannot hold. What is stored is ``render_result(result)`` (the result itself when no
    ``render_result`` is given), encoded as JSON by :func:`~threetears.core.serialization.serialize_to_json`,
    which also writes a datetime, UUID, Decimal, bytes or Enum as its stored string. So a result
    read back is that JSON form, already rendered: give this the ``render_result`` the status tool
    is given, and the tool reports a run the same way whichever replica ran it. A result that does
    not encode makes :meth:`publish` raise, and the operation, which logs it, keeps its own outcome.

    **A record is small, whatever the run.** The entry shares the platform's bounded ``leases`` bucket with every
    lease, so it is at most :data:`_OUTCOME_RECORD_MAX_BYTES`: a failed run's reason is kept to its type and the start
    of its message (512 characters), and a result whose record would be larger is replaced by a note of its size.
    The replica that ran the run reports it whole from its own memory, and its log has it.

    **Which runs are recorded.** Every failed run, and every succeeded run whose result ``ran`` says
    did the work (every one, without ``ran``). A succeeded run that did nothing (another replica
    held the lease, so this one returned at once) is not the operation's last run: :meth:`publish`
    writes nothing for it.

    Finish times are each replica's own clock, so replicas whose clocks disagree by more than the
    time between two runs can order those runs wrongly.

    :param lease: the operation's lease factory, whose bucket, owner scope and ``pod_id`` this shares
    :ptype lease: KVLease
    :param key: the operation's lease key (the outcome's key is this plus ``.outcome``)
    :ptype key: str
    :param render_result: turns a result into JSON values to store; the result as it is when None
    :ptype render_result: Callable[[Any], Any] | None
    :param ran: whether a succeeded run's result (as the run returned it) is of a run that did the
        work, and so one to record; every result is when None. Not asked of a failed run
    :ptype ran: Callable[[Any], bool] | None
    :param attempts: how many compare-and-swap rounds a write is allowed
    :ptype attempts: int
    """

    def __init__(
        self,
        lease: KVLease,
        key: str,
        *,
        render_result: Callable[[Any], Any] | None = None,
        ran: Callable[[Any], bool] | None = None,
        attempts: int = _DEFAULT_PUBLISH_ATTEMPTS,
    ) -> None:
        self._lease = lease
        self._key = lease.stored_key(f"{key}{_OUTCOME_SUFFIX}")
        self._render_result = render_result
        self._ran = ran
        self._attempts = attempts

    @property
    def replica(self) -> str:
        """the name this replica's runs are recorded under: its lease factory's ``pod_id``.

        :return: the replica's name
        :rtype: str
        """
        return self._lease.pod_id

    def records(self, outcome: OperationOutcome[Any]) -> bool:
        """whether a finished run is one the record holds: it failed, or it did the work.

        :param outcome: how the run ended
        :ptype outcome: OperationOutcome[Any]
        :return: False for a succeeded run whose result ``ran`` says did nothing; True otherwise
        :rtype: bool
        """
        return not outcome.succeeded or self._ran is None or bool(self._ran(outcome.result))

    async def publish(self, outcome: OperationOutcome[Any]) -> bool:
        """record a finished run, unless it did nothing or the record holds one that finished later.

        :param outcome: how the run ended
        :ptype outcome: OperationOutcome[Any]
        :return: True when the record now holds this run; False when the run is not one to record
            (:meth:`records`), a later run stands, or every round lost to another replica's write
        :rtype: bool
        :raises TypeError: when the result does not encode as JSON
        :raises ValueError: when the result does not encode as JSON, or a time is naive
        """
        written = False
        if self.records(outcome):
            written = await self._write(outcome)
        return written

    async def _write(self, outcome: OperationOutcome[Any]) -> bool:
        """write a run over the entry by compare-and-swap, unless the entry's run finished later.

        :param outcome: how the run ended
        :ptype outcome: OperationOutcome[Any]
        :return: True when the entry now holds this run
        :rtype: bool
        :raises TypeError: when the result does not encode as JSON
        :raises ValueError: when the result does not encode as JSON, or a time is naive
        """
        value = self._encoded(outcome)
        bucket = await self._lease.bucket()
        written = False
        newer = False
        attempts = 0
        while not written and not newer and attempts < self._attempts:
            attempts += 1
            entry = await bucket.get_entry(key=self._key)
            stored = None if entry is None else self._decoded(entry[0])
            if stored is not None and stored.outcome.finished_at > outcome.finished_at:
                newer = True
            elif entry is None:
                written = await bucket.create(key=self._key, value=value) is not None
            else:
                # only over the revision read: a run recorded since is compared before it is replaced
                written = await bucket.update(key=self._key, value=value, revision=entry[1]) is not None
        if not written and not newer:
            log.warning(
                "the shared outcome was not written: every attempt lost to another replica's write",
                extra={"extra_data": {"key": self._key, "attempts": attempts}},
            )
        return written

    async def republish(self, outcome: OperationOutcome[Any]) -> bool:
        """write a run the record already holds again, rendered as it stands now: same key, a later revision.

        For a run whose result fills in after it ended (a measure it handed off and that finished later): the replica
        that ran it writes it again, and a reader of the key, or a watch of it, gets the filled record. The run is
        named by its id and its replica, never its time: only an entry that holds this very run (the same ``run_id``,
        written by this replica) is replaced, by compare-and-swap on the revision read, so a later run's record,
        another replica's, or one written since by a newer run is never overwritten. A run with no id, or one the
        record does not hold (its first write did not land, or a newer run replaced it), is refused: nothing is
        written, and the status's own write of a newer run (:meth:`BackgroundOperation.status_across_replicas`) is
        unchanged. The entry's form is :meth:`publish`'s, so a reader on older code reads it as before.

        :param outcome: the run, as it ended; its result rendered again now
        :ptype outcome: OperationOutcome[Any]
        :return: True when the entry was written again; False when it does not hold this run, or every round lost
            to another write
        :rtype: bool
        :raises TypeError: when the result does not encode as JSON
        :raises ValueError: when the result does not encode as JSON, or a time is naive
        """
        written = False
        if outcome.run_id is not None and self.records(outcome):
            value = self._encoded(outcome)
            bucket = await self._lease.bucket()
            other = False
            attempts = 0
            while not written and not other and attempts < self._attempts:
                attempts += 1
                entry = await bucket.get_entry(key=self._key)
                stored = None if entry is None else self._decoded(entry[0])
                if entry is None or stored is None or not stored.own or stored.outcome.run_id != outcome.run_id:
                    other = True
                else:
                    # only over the revision read: a run recorded since is another run, never replaced by this one
                    written = await bucket.update(key=self._key, value=value, revision=entry[1]) is not None
        return written

    async def read(self) -> RecordedOutcome | None:
        """the newest finished run recorded, by any replica.

        :return: the run; None when none is recorded, or the entry is not in a form this reads
        :rtype: RecordedOutcome | None
        """
        bucket = await self._lease.bucket()
        value = await bucket.get(key=self._key)
        return None if value is None else self._decoded(value)

    def _encoded(self, outcome: OperationOutcome[Any]) -> bytes:
        """the entry's value for a run.

        :param outcome: how the run ended
        :ptype outcome: OperationOutcome[Any]
        :return: the JSON bytes
        :rtype: bytes
        :raises TypeError: when the result does not encode as JSON
        :raises ValueError: when the result does not encode as JSON, or a time is naive
        """
        result: Any = outcome.result
        if result is not None and self._render_result is not None:
            result = self._render_result(result)
        body = {
            "replica": self.replica,
            "started_at": outcome.started_at,
            "finished_at": outcome.finished_at,
            "result": result,
            "error": _recorded_error(outcome.error),
            "run_id": outcome.run_id,
        }
        value = serialize_to_json(body)
        if len(value) > _OUTCOME_RECORD_MAX_BYTES:
            # the shared bucket is bounded and shared with every lease: the record keeps the run, never a result of
            # any size (_OUTCOME_RECORD_MAX_BYTES); a reader that predates this reads the note as the result
            log.warning(
                "the run's result is too large for the shared record; the record names its size instead",
                extra={"extra_data": {"key": self._key, "bytes": len(value), "bound": _OUTCOME_RECORD_MAX_BYTES}},
            )
            body["result"] = {
                "omitted": f"the result is {len(value)} bytes as JSON, over the shared record's "
                f"{_OUTCOME_RECORD_MAX_BYTES}; replica {self.replica} reports it whole"
            }
            value = serialize_to_json(body)
        return value

    def _decoded(self, value: bytes) -> RecordedOutcome | None:
        """the run an entry's value holds.

        :param value: the entry's value
        :ptype value: bytes
        :return: the run; None when the value is not in a form this reads (logged)
        :rtype: RecordedOutcome | None
        """
        recorded: RecordedOutcome | None = None
        try:
            body = json.loads(value)
            replica = body["replica"]
            error = body["error"]
            # absent from a record written by code that gave runs no ids
            run_id = body.get("run_id")
            started_at = datetime.fromisoformat(body["started_at"])
            finished_at = datetime.fromisoformat(body["finished_at"])
            if not isinstance(replica, str) or not all(v is None or isinstance(v, str) for v in (error, run_id)):
                raise TypeError("replica must be a string, and error and run_id a string or null")
            if started_at.tzinfo is None or finished_at.tzinfo is None:
                raise ValueError("a time without a zone names no instant to compare")
            recorded = RecordedOutcome(
                outcome=OperationOutcome(
                    started_at=started_at,
                    finished_at=finished_at,
                    result=body.get("result"),
                    error=error,
                    run_id=run_id,
                ),
                replica=replica,
                own=replica == self.replica,
            )
        except (ValueError, TypeError, KeyError) as exc:
            # another version of this code may write another form; the reader carries on without it
            log.warning(
                "the shared outcome is not in a form this reads; it is ignored",
                extra={"extra_data": {"key": self._key, "error": f"{type(exc).__name__}: {exc}"}},
            )
        return recorded


@dataclass(frozen=True)
class RunningElsewhere:
    """a run in progress on another replica, as the lease and the shared progress say.

    :ivar replica: the replica running it: the lease's holder (its lease factory's ``pod_id``)
    :ivar progress: what that replica last reported of the run, as it reported it; None when it has
        reported nothing, or the entry is not one that holder wrote
    """

    replica: str
    progress: dict[str, Any] | None


class SharedProgress:
    """the progress of the run in progress under a lease, kept beside it for every replica to show.

    The replica running under the lease writes what it is doing to one KV entry in the lease's
    bucket, under the lease's owner scope (``lease.stored_key``). Any replica reads it, so a status
    answered by a replica that is not running still says a run is in progress and how far it is.

    **What makes an entry count is the lease, not its age.** :meth:`running_elsewhere` asks the
    lease who holds it. No holder, or this replica: nothing runs elsewhere, whatever the entry
    says. Another replica holds it: a run is in progress there, and the entry is its progress when
    that holder wrote it (the entry names its writer). So an entry left by a holder that died is
    shown for as long as its lease still names it (the lease's own expiry, which is also how long it
    keeps every other replica out) and is ignored from then on; a later holder's run is never shown
    with it. Nothing here reads a clock, and nothing expires an entry: the holder replaces it, and
    removes it when its run ends (:meth:`clear`).

    **A holder whose work is over.** A run may hold its lease past its work (it waits for what it
    wrote to be answered from). It says so with :meth:`over`, which replaces its entry with one that
    says only that; a reader takes that over the held lease, and sees no run in progress. So a
    reader sees one of four things. The lease held and nothing reported yet: a run in progress,
    with an empty progress (the holder writes that entry as it starts; an entry that is absent, not
    this holder's or not readable is a run in progress with no progress). Reporting: a run in
    progress, with what was reported. Work over, the lease still held: no run in progress. The
    lease let go: no run in progress.

    **An entry is one holding's.** A holder that lets the lease go and takes it again makes another
    run, and an entry it could not remove must not be taken for the new run's: least of all one
    saying the work is over, which would hide the run. So a run that starts (:meth:`begin`) reads
    when its lease was taken, and writes that into every entry; a reader takes an entry for the
    run in progress only when it names the holding the lease has now. A run that has just taken
    the lease is therefore a run in progress whatever entry is there.

    **The entry's form.** The progress the run reported, a JSON object, with fields added:
    ``holder``, the writer's ``pod_id``, and ``holding``, when its lease was taken; or those and
    ``work_over: true`` alone. An entry without ``holder`` (written by code that did not name its
    writer) counts as the progress of whoever holds the lease, and one without ``holding`` as its
    holder's present run's.

    **This replica's own.** :meth:`report` keeps what the run in progress here last reported, and
    :meth:`reported` answers it, so this replica's status shows what the others read.

    :param lease: the operation's lease factory, whose bucket, owner scope and ``pod_id`` this shares
    :ptype lease: KVLease
    :param key: the operation's lease key (the progress's key is this plus ``.progress``)
    :ptype key: str
    """

    def __init__(self, lease: KVLease, key: str) -> None:
        self._lease = lease
        self._lease_key = key
        self._key = lease.stored_key(f"{key}{_PROGRESS_SUFFIX}")
        # what the run in progress here last reported, or what answers it; None when none runs here
        self._reported: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None
        # the holding of the lease the run in progress here writes under; None when it is not known
        self._holding: str | None = None

    @property
    def replica(self) -> str:
        """the name this replica's progress is written under: its lease factory's ``pod_id``.

        :return: the replica's name
        :rtype: str
        """
        return self._lease.pod_id

    async def begin(self) -> None:
        """a run starts here under the lease: learn which holding of the lease its entries are written under.

        Called by the run that has just taken the lease. Until it is called, and when the lease
        cannot be read or is not held, entries name no holding.

        :return: nothing
        :rtype: None
        """
        # forgotten first: a read that fails must not leave the run writing under the holding before it
        self._holding = None
        holding = await self._lease.held(self._lease_key)
        self._holding = None if holding is None else json_datetime(holding.acquired_at)

    def _entry(self, body: Mapping[str, Any]) -> bytes:
        """an entry's value: the body, with its writer and the holding it is written under.

        :param body: the run's progress, or the record's own word that its work is over
        :ptype body: Mapping[str, Any]
        :return: the JSON bytes
        :rtype: bytes
        """
        own: dict[str, Any] = {_PROGRESS_HOLDER: self.replica}
        if self._holding is not None:
            own[_PROGRESS_HOLDING] = self._holding
        return serialize_to_json({**body, **own})

    def report(self, progress: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None) -> None:
        """keep what the run in progress here reports of itself, for :meth:`reported`; nothing is written.

        :param progress: the progress, or what answers it when asked; None when no run is in
            progress here, or its work is over
        :ptype progress: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None
        :return: nothing
        :rtype: None
        """
        self._reported = progress

    def reported(self) -> dict[str, Any] | None:
        """what the run in progress here last reported, asked now when it was given as a callable.

        :return: the progress, without the record's own fields; None when no run is in progress
            here, or its work is over
        :rtype: dict[str, Any] | None
        :raises Exception: what the callable given to :meth:`report` raised
        """
        source = self._reported
        progress: dict[str, Any] | None = None
        if source is not None:
            answered = source() if callable(source) else source
            progress = {name: item for name, item in answered.items() if name not in _PROGRESS_OWN}
        return progress

    async def publish(self, progress: Mapping[str, Any]) -> None:
        """write the progress of the run this replica makes under the lease.

        :param progress: what the run is doing, as JSON values; a ``holder``, ``holding`` or
            ``work_over`` field of its own is the record's, and is replaced or dropped
        :ptype progress: Mapping[str, Any]
        :return: nothing
        :rtype: None
        :raises TypeError: when the progress does not encode as JSON
        :raises ValueError: when the progress does not encode as JSON
        """
        bucket = await self._lease.bucket()
        body = {name: item for name, item in progress.items() if name not in _PROGRESS_OWN}
        await bucket.put(key=self._key, value=self._entry(body))

    async def over(self) -> None:
        """say the work of the run this replica makes is over, though it still holds the lease.

        :return: nothing
        :rtype: None
        """
        bucket = await self._lease.bucket()
        await bucket.put(key=self._key, value=self._entry({_PROGRESS_OVER: True}))

    async def clear(self) -> bool:
        """remove this replica's progress, its run having ended; another replica's is left.

        :return: True when an entry of this replica's was removed
        :rtype: bool
        """
        bucket = await self._lease.bucket()
        entry = await bucket.get_entry(key=self._key)
        cleared = False
        if entry is not None:
            body = self._decoded(entry[0])
            if body is not None and body.get(_PROGRESS_HOLDER) == self.replica:
                # only the revision read: an entry written since is another run's
                cleared = await bucket.delete(key=self._key, revision=entry[1])
        return cleared

    async def running_elsewhere(self) -> RunningElsewhere | None:
        """the run another replica makes under the lease now, with its progress.

        :return: the run; None when the lease is free, expired, or this replica's own, or its
            holder has said its work is over
        :rtype: RunningElsewhere | None
        """
        holding = await self._lease.held(self._lease_key)
        running: RunningElsewhere | None = None
        if holding is not None and holding.holder != self.replica:
            holder = holding.holder
            bucket = await self._lease.bucket()
            value = await bucket.get(key=self._key)
            body = None if value is None else self._decoded(value)
            progress: dict[str, Any] | None = None
            over = False
            # an entry is the run's when it names this holder (or nobody) and this holding of the
            # lease (or none): one the same holder left under an earlier holding is not
            if (
                body is not None
                and body.get(_PROGRESS_HOLDER, holder) == holder
                and body.get(_PROGRESS_HOLDING) in (None, json_datetime(holding.acquired_at))
            ):
                # only this holder's own word ends its run early: an entry naming no writer may be
                # one a holder before it left
                over = body.get(_PROGRESS_HOLDER) == holder and body.get(_PROGRESS_OVER) is True
                progress = {name: item for name, item in body.items() if name not in _PROGRESS_OWN}
            if not over:
                running = RunningElsewhere(replica=holder, progress=progress)
        return running

    def _decoded(self, value: bytes) -> dict[str, Any] | None:
        """the JSON object an entry's value holds.

        :param value: the entry's value
        :ptype value: bytes
        :return: the object; None when the value is not one (logged)
        :rtype: dict[str, Any] | None
        """
        body: dict[str, Any] | None = None
        try:
            loaded = json.loads(value)
            if not isinstance(loaded, dict):
                raise TypeError(f"a progress entry is a JSON object, not {type(loaded).__name__}")
            body = loaded
        except (ValueError, TypeError) as exc:
            # another version of this code may write another form; the reader carries on without it
            log.warning(
                "the shared progress is not in a form this reads; it is ignored",
                extra={"extra_data": {"key": self._key, "error": f"{type(exc).__name__}: {exc}"}},
            )
        return body


class BackgroundOperation(Generic[ResultT]):
    """one operation, run in the background at most once at a time, its last outcome kept.

    :param name: the operation's name, for task names and logs
    :ptype name: str
    :param run: the operation's body; each start awaits a fresh call of it
    :ptype run: Callable[[], Awaitable[ResultT]]
    :param request: records that a run is wanted (``CoalescedRun.request``), for an operation whose
        body drains requests; :meth:`request` needs it
    :ptype request: Callable[[], Awaitable[None]] | None
    :param shared: where each finished run is also recorded for the other replicas, and read from by
        :meth:`status_across_replicas`; None keeps the outcome in this process only
    :ptype shared: SharedOutcome | None
    :param shared_progress: where :meth:`status_across_replicas` learns of a run another replica
        makes under the operation's lease, and its progress; None reports this replica's runs only
    :ptype shared_progress: SharedProgress | None
    """

    def __init__(
        self,
        name: str,
        run: Callable[[], Awaitable[ResultT]],
        *,
        request: Callable[[], Awaitable[None]] | None = None,
        shared: SharedOutcome | None = None,
        shared_progress: SharedProgress | None = None,
    ) -> None:
        self._name = name
        self._run = run
        self._request = request
        self._shared = shared
        self._shared_progress = shared_progress
        self._again = False
        self._task: asyncio.Task[None] | None = None
        self._watcher: asyncio.Task[None] | None = None
        self._started_at: datetime | None = None
        self._run_id: str | None = None
        # the id of the run a request made during the run in progress has queued to follow it
        self._next_run_id: str | None = None
        # the ids of the runs that ended here, newest first, whether or not they are kept as the last
        self._ended_run_ids: tuple[str, ...] = ()
        self._last: OperationOutcome[ResultT] | None = None
        # whether the last outcome is a run's and one the shared record holds; not a wait that failed
        # (no run), nor a run that did nothing
        self._last_recordable = False

    @property
    def name(self) -> str:
        """the operation's name.

        :return: the name
        :rtype: str
        """
        return self._name

    @property
    def running(self) -> bool:
        """whether a run is in progress.

        :return: True while one runs
        :rtype: bool
        """
        return self._task is not None and not self._task.done()

    @property
    def started_at(self) -> datetime | None:
        """when the run in progress began; None when none runs.

        :return: the start time
        :rtype: datetime | None
        """
        return self._started_at if self.running else None

    @property
    def run_id(self) -> str | None:
        """the id of the run in progress; None when none runs.

        :return: the id
        :rtype: str | None
        """
        return self._run_id if self.running else None

    @property
    def last(self) -> OperationOutcome[ResultT] | None:
        """how the last finished run ended; None before one has finished in this process.

        :return: the outcome
        :rtype: OperationOutcome[ResultT] | None
        """
        return self._last

    @property
    def state(self) -> OperationState:
        """running, or how the last run ended, or idle before any has.

        :return: the state
        :rtype: OperationState
        """
        state: OperationState
        if self.running:
            state = "running"
        elif self._last is None:
            state = "idle"
        elif self._last.succeeded:
            state = "succeeded"
        else:
            state = "failed"
        return state

    def start(self) -> bool:
        """begin a run in the background, unless one is running.

        :return: True when a run was started; False when one was already running
        :rtype: bool
        """
        started = not self.running
        if started:
            # a run that starts now sees every request already recorded
            self._again = False
            self._next_run_id = None
            self._started_at = datetime.now(UTC)
            self._run_id = str(uuid7())
            self._task = asyncio.create_task(self._run_and_keep_outcome(), name=self._name)
            log.info("background operation started", extra={"extra_data": {"operation": self._name}})
        return started

    async def request(self) -> bool:
        """record that a run is wanted, then start one, or have the run in progress run once more.

        The request is recorded first, so a run on another replica may take it too; a run in progress
        here is followed by one more, since it may already have made its last look for requests. Its
        end checks for that in the same step it ends in, so no request falls between.

        :return: True when a run was started; False when the run in progress will run once more
        :rtype: bool
        :raises TypeError: when the operation was built without ``request=``
        """
        started, _run_id = await self.request_run()
        return started

    async def request_run(self) -> tuple[bool, str]:
        """:meth:`request`, answering which run takes the request, by its id.

        :return: whether a run was started (False when it runs after the run in progress), and the id of
            the run that takes the request: the one started, or the one queued to follow the run in
            progress (every request made during that run is taken by the same one)
        :rtype: tuple[bool, str]
        :raises TypeError: when the operation was built without ``request=``
        """
        if self._request is None:
            raise TypeError(f"{self._name}: built without request=, so it cannot take a request")
        await self._request()
        started = self.start()
        if not started:
            self._again = True
            if self._next_run_id is None:
                self._next_run_id = str(uuid7())
        run_id = self._run_id if started else self._next_run_id
        if run_id is None:
            raise RuntimeError(f"{self._name}: a run was started or queued without an id")
        return started, run_id

    async def republish(self, run_id: str) -> bool:
        """write this replica's last run again to the shared record, its result rendered as it stands now.

        For a result that fills in after its run ended (work the run handed off, which finishes later): the owner
        calls this when it does, and the record every replica reports, and any watch of its key, gets the filled
        value. Nothing is written unless ``run_id`` is this replica's last run, one the record holds
        (:meth:`SharedOutcome.republish`): a run since ended here, or a newer run of any replica in the record, is
        never replaced by an older one. A write that fails is logged, as a run's own write is.

        :param run_id: the run's id (:attr:`run_id` while it ran)
        :ptype run_id: str
        :return: True when the record was written again
        :rtype: bool
        """
        last = self._last
        written = False
        if self._shared is not None and last is not None and self._last_recordable and last.run_id == run_id:
            try:
                written = await self._shared.republish(last)
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- the run has ended and stays this replica's whatever the bucket's client or the caller's render_result raises; logged
                contain(
                    exc,
                    log=log,
                    what="the run's filled outcome could not be shared; its replica reports it",
                    extra={"operation": self._name, "error": f"{type(exc).__name__}: {exc}"},
                )
        return written

    async def wait(self) -> None:
        """wait for the run in progress, if any, to end.

        :return: nothing
        :rtype: None
        """
        if self._task is not None:
            await self._task

    def start_when_needed(
        self,
        needed: Callable[[], Awaitable[bool]],
        *,
        retry_on: tuple[type[BaseException], ...],
        retry_seconds: float,
    ) -> bool:
        """in the background: ask ``needed`` until it answers, and start a run if it says yes.

        For a pod's first run, when it cannot know yet whether one is needed (its tables are
        out of reach until the hub grants it storage). Only the errors in ``retry_on`` are
        retried; any other ends the wait, is kept as the last outcome (the status reports it failed, with
        its reason) and is raised from :meth:`wait_until_settled`. If a
        run was started some other way meanwhile, that run is the one; none is added. While
        one such wait is still deciding, another is refused, so :meth:`stop` and
        :meth:`wait_until_settled` always reach the wait that is running.

        :param needed: whether a run is needed now
        :ptype needed: Callable[[], Awaitable[bool]]
        :param retry_on: the errors that mean "not reachable yet", retried after ``retry_seconds``
        :ptype retry_on: tuple[type[BaseException], ...]
        :param retry_seconds: the wait between attempts
        :ptype retry_seconds: float
        :return: True when the wait started; False when one was already deciding
        :rtype: bool
        """
        started = self._watcher is None or self._watcher.done()
        if started:
            self._watcher = asyncio.create_task(
                self._start_when_needed(needed, retry_on=retry_on, retry_seconds=retry_seconds),
                name=f"{self._name}-when-needed",
            )
            # The wait's error is logged where it is raised, and raised again to whoever awaits it;
            # marked seen here so a wait nobody awaits is not logged a second time when it is collected.
            self._watcher.add_done_callback(_mark_error_seen)
        else:
            log.warning(
                "a wait to start the operation is already deciding; this one is refused",
                extra={"extra_data": {"operation": self._name}},
            )
        return started

    async def wait_until_settled(self) -> None:
        """wait for :meth:`start_when_needed` to decide, and for any run it started to end.

        :return: nothing
        :rtype: None
        :raises Exception: what ``needed`` raised that ``retry_on`` did not name
        """
        if self._watcher is not None:
            await self._watcher
        await self.wait()

    async def stop(self) -> None:
        """cancel the wait of :meth:`start_when_needed` and the run in progress, if any.

        :return: nothing
        :rtype: None
        """
        for task in (self._watcher, self._task):
            if task is not None and not task.done():
                await cancel_and_wait(task)

    def status(self, render_result: Callable[[ResultT], Any] | None = None) -> dict[str, Any]:
        """where the operation stands on this replica, as plain JSON values.

        :param render_result: turns a result into JSON values; the result as it is when None
        :ptype render_result: Callable[[ResultT], Any] | None
        :return: ``state``, ``running``, ``started_at`` and ``run_id`` (of the run in progress),
            ``ended_run_ids`` (of the runs that ended here, newest first) and ``last`` (``started_at``,
            ``finished_at``, ``result``, ``error``, ``run_id``), times in ISO 8601
        :rtype: dict[str, Any]
        """
        return self._status_of(self._rendered_last(render_result))

    async def status_across_replicas(self, render_result: Callable[[ResultT], Any] | None = None) -> dict[str, Any]:
        """where the operation stands, its last run the newest any replica finished.

        Without ``shared=`` this is :meth:`status`. With it, ``last`` is the newer of this replica's
        own last run and the shared record's, and names its replica; a record that is absent, cannot
        be read, or is older than this replica's own run leaves this replica's own, and that run is
        then written to the record (it could not be when it ended), so the other replicas report it
        too. A run of this replica's that did nothing (``SharedOutcome(ran=)``) is never reported:
        with no run of its own that did something and none recorded, ``last`` is None and the state
        ``idle``.

        Without ``shared_progress=``, ``running`` and the top-level ``started_at`` are this replica's:
        a run in progress on another replica is not known here. With it, and no run in progress
        here, the lease is asked: while another replica holds it (and has not said its work is
        over) ``state`` is ``running``, ``running`` is True, ``started_at`` is None (only that
        replica knows it) and ``elsewhere`` names the replica and carries its progress.
        ``run_progress`` is the progress of the run in progress wherever it runs: what this replica's
        run last reported while one runs here, what the other replica's wrote while one runs there,
        None when none runs. So a reader finds the same progress whichever replica answers.

        :param render_result: turns this replica's own result into JSON values; a result from the
            record is reported as stored, already rendered by the replica that wrote it
        :ptype render_result: Callable[[ResultT], Any] | None
        :return: as :meth:`status`; with ``shared=``, ``last`` also carries ``replica`` (who ran it)
            and ``other_replica`` (whether that is not this replica); with ``shared_progress=``,
            ``elsewhere`` is None or ``replica`` and ``progress`` of the run another replica makes,
            and ``run_progress`` is the progress of the run in progress here or there, or None
        :rtype: dict[str, Any]
        """
        rendered = self._rendered_last(render_result)
        if self._shared is not None:
            if rendered is not None:
                rendered = {**rendered, "replica": self._shared.replica, "other_replica": False}
            recorded = await self._recorded(self._shared)
            own = self._last
            if (
                own is not None
                and self._last_recordable
                and (recorded is None or recorded.outcome.finished_at < own.finished_at)
            ):
                # the record lacks this replica's newer run: its write when the run ended did not land
                await self._publish(self._shared, own)
            if recorded is not None and self._reported_over_own(recorded):
                rendered = {
                    "started_at": recorded.outcome.started_at.isoformat(),
                    "finished_at": recorded.outcome.finished_at.isoformat(),
                    "result": recorded.outcome.result,
                    "error": recorded.outcome.error,
                    "run_id": recorded.outcome.run_id,
                    "replica": recorded.replica,
                    "other_replica": not recorded.own,
                }
        status = self._status_of(rendered)
        if self._shared_progress is not None:
            elsewhere = await self.running_elsewhere()
            status["elsewhere"] = None
            status["run_progress"] = self._reported_here(self._shared_progress) if self.running else None
            if elsewhere is not None:
                status["elsewhere"] = {"replica": elsewhere.replica, "progress": elsewhere.progress}
                status["run_progress"] = elsewhere.progress
                status["state"] = "running"
                status["running"] = True
        return status

    def _reported_here(self, shared_progress: SharedProgress) -> dict[str, Any] | None:
        """what the run in progress here last reported; one that cannot be asked is logged.

        :param shared_progress: where the run in progress here reports
        :ptype shared_progress: SharedProgress
        :return: the progress; None when nothing is reported here, or it could not be asked
        :rtype: dict[str, Any] | None
        """
        reported: dict[str, Any] | None = None
        try:
            reported = shared_progress.reported()
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- the status must answer whatever the pod's own rendering of its progress raises; logged
            contain(
                exc,
                log=log,
                what="the progress of the run in progress here could not be asked; the status answers without it",
                extra={"operation": self._name, "error": f"{type(exc).__name__}: {exc}"},
            )
        return reported

    async def running_elsewhere(self) -> RunningElsewhere | None:
        """the run another replica makes under the operation's lease now, when no run is in progress here.

        Asked of the lease each time, never remembered. A lease or an entry that cannot be read is
        logged and answered as no run elsewhere: the status answers with what this replica knows.

        :return: the run; None when this replica runs, no other replica holds the lease, or the
            operation was built without ``shared_progress=``
        :rtype: RunningElsewhere | None
        """
        elsewhere: RunningElsewhere | None = None
        if self._shared_progress is not None and not self.running:
            try:
                elsewhere = await self._shared_progress.running_elsewhere()
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- the status must answer with what this replica knows whatever the bucket's client raises; logged
                contain(
                    exc,
                    log=log,
                    what="cannot tell whether another replica runs the operation; this replica reports its own",
                    extra={"operation": self._name, "error": f"{type(exc).__name__}: {exc}"},
                )
        return elsewhere

    def _rendered_last(self, render_result: Callable[[ResultT], Any] | None) -> dict[str, Any] | None:
        """this replica's own last run, as plain JSON values.

        :param render_result: turns a result into JSON values; the result as it is when None
        :ptype render_result: Callable[[ResultT], Any] | None
        :return: ``started_at``, ``finished_at``, ``result``, ``error`` and ``run_id``; None before a run has
            ended here
        :rtype: dict[str, Any] | None
        """
        last = self._last
        rendered: dict[str, Any] | None = None
        if last is not None:
            result: Any = last.result
            if result is not None and render_result is not None:
                result = render_result(result)
            rendered = {
                "started_at": last.started_at.isoformat(),
                "finished_at": last.finished_at.isoformat(),
                "result": result,
                "error": last.error,
                "run_id": last.run_id,
            }
        return rendered

    def _status_of(self, last: dict[str, Any] | None) -> dict[str, Any]:
        """the status that reports ``last`` as the last run.

        :param last: the last run as plain JSON values, or None when none is known
        :ptype last: dict[str, Any] | None
        :return: ``state``, ``running``, ``started_at`` and ``run_id`` (of the run in progress),
            ``ended_run_ids`` and ``last``
        :rtype: dict[str, Any]
        """
        started = self.started_at
        state: OperationState
        if self.running:
            state = "running"
        elif last is None:
            state = "idle"
        elif last["error"] is None:
            state = "succeeded"
        else:
            state = "failed"
        return {
            "state": state,
            "running": self.running,
            "started_at": None if started is None else started.isoformat(),
            "run_id": self.run_id,
            "ended_run_ids": list(self._ended_run_ids),
            "last": last,
        }

    def _reported_over_own(self, recorded: RecordedOutcome) -> bool:
        """whether the recorded run, not this replica's own last, is the newest known here.

        :param recorded: the shared record's run
        :ptype recorded: RecordedOutcome
        :return: True when no run has ended here, the recorded one finished later, or another
            replica's finished at the same instant (its write is the one the record kept)
        :rtype: bool
        """
        own = self._last
        return (
            own is None
            or recorded.outcome.finished_at > own.finished_at
            or (recorded.outcome.finished_at == own.finished_at and not recorded.own)
        )

    async def _recorded(self, shared: SharedOutcome) -> RecordedOutcome | None:
        """the shared record's run, or None when there is none or it cannot be reached.

        :param shared: the shared record
        :ptype shared: SharedOutcome
        :return: the run, or None
        :rtype: RecordedOutcome | None
        """
        recorded: RecordedOutcome | None = None
        try:
            recorded = await shared.read()
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- the status must answer from this replica's own outcome whatever the bucket's client raises; logged
            contain(
                exc,
                log=log,
                what="the shared outcome could not be read; this replica reports its own last run",
                extra={"operation": self._name, "error": f"{type(exc).__name__}: {exc}"},
            )
        return recorded

    async def _share(self, outcome: OperationOutcome[ResultT]) -> None:
        """keep a run that just ended as this replica's last, and record it for the other replicas.

        It is kept here before it is written, so this replica's status has it whatever becomes of
        the record. With ``shared=``, a run that did nothing (``SharedOutcome(ran=)``) is neither
        kept nor recorded.

        :param outcome: how the run ended
        :ptype outcome: OperationOutcome[ResultT]
        :return: nothing
        :rtype: None
        """
        # a run counts as one to record until its record says otherwise, so a ``ran`` that raises
        # leaves the status comparing this run by its finish time, as it does without a ``ran``
        recordable = True
        if self._shared is not None:
            try:
                recordable = self._shared.records(outcome)
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- the run has ended and its outcome is kept here; the caller's ran= raising must not make it a failed run; logged
                contain(
                    exc,
                    log=log,
                    what="cannot tell whether the run is one to record; it is taken for one",
                    extra={"operation": self._name, "error": f"{type(exc).__name__}: {exc}"},
                )
        if recordable:
            self._last = outcome
            self._last_recordable = True
        else:
            # a run that did nothing is not a run: it is never this replica's last. What was
            # reported before it stays (the last run that did something, or nothing at all), and
            # stays what is written to a record that lacks it
            log.info(
                "the run did nothing here; it is not kept as the last run",
                extra={"extra_data": {"operation": self._name}},
            )
        if self._shared is not None:
            await self._publish(self._shared, outcome)

    async def _publish(self, shared: SharedOutcome, outcome: OperationOutcome[ResultT]) -> None:
        """write a run to the shared record; a write that fails is logged and the run stays this replica's.

        :param shared: the shared record
        :ptype shared: SharedOutcome
        :param outcome: how the run ended
        :ptype outcome: OperationOutcome[ResultT]
        :return: nothing
        :rtype: None
        """
        try:
            await shared.publish(outcome)
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- the run has ended and its outcome is kept here; a record that cannot be written (the bucket's client, the caller's render_result or ran, a result that does not encode) must not make it a failed run nor fail the status; logged
            contain(
                exc,
                log=log,
                what="the outcome could not be shared; only this replica reports this run",
                extra={"operation": self._name, "error": f"{type(exc).__name__}: {exc}"},
            )

    async def _start_when_needed(
        self,
        needed: Callable[[], Awaitable[bool]],
        *,
        retry_on: tuple[type[BaseException], ...],
        retry_seconds: float,
    ) -> None:
        """the body of :meth:`start_when_needed`.

        :param needed: whether a run is needed now
        :ptype needed: Callable[[], Awaitable[bool]]
        :param retry_on: the errors retried
        :ptype retry_on: tuple[type[BaseException], ...]
        :param retry_seconds: the wait between attempts
        :ptype retry_seconds: float
        :return: nothing
        :rtype: None
        """
        answer: bool | None = None
        waiting_since = datetime.now(UTC)
        while answer is None:
            try:
                answer = await needed()
            except retry_on as exc:
                log.warning(
                    "cannot tell yet whether the operation is needed; retrying",
                    extra={
                        "extra_data": {
                            "operation": self._name,
                            "error": f"{type(exc).__name__}: {exc}",
                            "retry_seconds": retry_seconds,
                        }
                    },
                )
                await asyncio.sleep(retry_seconds)
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- kept, logged and re-raised: the wait may never be awaited, so the status and the log are where this error is sure to be seen
                error = f"{type(exc).__name__}: {exc}"
                # kept as the last outcome, so the status says failed with the reason rather than idle;
                # unless a run ended after the wait began, which is newer news than this failure
                if self._last is None or self._last.finished_at < waiting_since:
                    self._last = OperationOutcome(started_at=waiting_since, finished_at=datetime.now(UTC), error=error)
                    # this replica's failure to decide, not a run: reported here, never recorded
                    self._last_recordable = False
                log.error(
                    "cannot tell whether the operation is needed; no run will start",
                    extra={"extra_data": {"operation": self._name, "error": error}},
                    exc_info=(type(exc), exc, exc.__traceback__),
                )
                raise
        if answer:
            self.start()
        else:
            log.info("background operation not needed", extra={"extra_data": {"operation": self._name}})

    async def _run_and_keep_outcome(self) -> None:
        """run, once more for each request made meanwhile, and keep how the last run ended.

        :return: nothing
        :rtype: None
        """
        again = True
        while again:
            await self._run_once()
            # read and cleared in the step the task ends in: a request after this finds the task done
            # and starts a run of its own
            again, self._again = self._again, False
            if again:
                self._started_at = datetime.now(UTC)
                self._run_id = self._next_run_id or str(uuid7())
                self._next_run_id = None
                log.info(
                    "background operation runs once more for a request", extra={"extra_data": {"operation": self._name}}
                )

    async def _run_once(self) -> None:
        """run once and keep how it ended, a run that raised included.

        :return: nothing
        :rtype: None
        """
        started = self._started_at or datetime.now(UTC)
        run_id = self._run_id
        outcome: OperationOutcome[ResultT]
        try:
            result = await self._run()
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- a background run has no caller to raise to; the failure is logged and kept for the status tool
            error = f"{type(exc).__name__}: {exc}"
            outcome = OperationOutcome(started_at=started, finished_at=datetime.now(UTC), error=error, run_id=run_id)
            contain(
                exc,
                log=log,
                what="background operation failed",
                extra={"operation": self._name, "error": error},
                level="error",
            )
        else:
            outcome = OperationOutcome(started_at=started, finished_at=datetime.now(UTC), result=result, run_id=run_id)
            log.info("background operation finished", extra={"extra_data": {"operation": self._name}})
        await self._share(outcome)
        if run_id is not None:
            self._ended_run_ids = (run_id, *self._ended_run_ids)[:_ENDED_RUN_IDS]


class _OperationTool(TearsTool):
    """what both tools share: a name, a version, a description, and the operation once built.

    :param name: the tool's namespaced name (``<provider>.<verb>``)
    :ptype name: str
    :param description: the sentence a caller routes on
    :ptype description: str
    :param operation: the operation, or None until the pod has built it
    :ptype operation: Callable[[], BackgroundOperation[Any] | None]
    :param version: the tool's version
    :ptype version: str
    """

    # an operator's action as much as an agent's: reachable over the tools API too. the face only
    # makes the call addressable; the hub still requires the caller's grant before it runs
    face_api = True

    def __init__(
        self,
        *,
        name: str,
        description: str,
        operation: Callable[[], BackgroundOperation[Any] | None],
        version: str = _DEFAULT_TOOL_VERSION,
    ) -> None:
        super().__init__()
        self._name = name
        self._description = description
        self._operation = operation
        self._version = version

    async def execute(self, **kwargs: Any) -> ToolResult:
        """refuse until the operation exists, then answer for it.

        :param kwargs: none are taken
        :ptype kwargs: Any
        :return: the tool's answer
        :rtype: ToolResult
        """
        operation = self._operation()
        result: ToolResult
        if operation is None:
            result = ToolResult(success=False, content="", error=_NOT_READY, error_code=TOOL_NOT_READY)
        else:
            result = self.answer(operation)
        return result

    def answer(self, operation: BackgroundOperation[Any]) -> ToolResult:
        """the tool's answer for a built operation.

        :param operation: the operation
        :ptype operation: BackgroundOperation[Any]
        :return: the answer
        :rtype: ToolResult
        :raises NotImplementedError: in this base
        """
        raise NotImplementedError

    def mcp_schema(self) -> MCPToolDefinition:
        """the tool's definition; it takes no arguments.

        :return: the definition
        :rtype: MCPToolDefinition
        """
        return MCPToolDefinition(
            name=self._name,
            version=self._version,
            description=self._description,
            input_schema={"type": "object", "properties": {}},
        )

    def mcp_name(self) -> str:
        """the tool's namespaced name.

        :return: the name given
        :rtype: str
        """
        return self._name

    def mcp_version(self) -> str:
        """the tool's version.

        :return: the version given
        :rtype: str
        """
        return self._version


class StartOperationTool(_OperationTool):
    """starts the operation and answers at once; a start while one runs is a ``CONFLICT``.

    :param name: the tool's namespaced name (``<provider>.<verb>``)
    :ptype name: str
    :param description: the sentence a caller routes on
    :ptype description: str
    :param operation: the operation, or None until the pod has built it
    :ptype operation: Callable[[], BackgroundOperation[Any] | None]
    :param status_tool: the status tool's name, which the answer points the caller to
    :ptype status_tool: str
    :param version: the tool's version
    :ptype version: str
    """

    def __init__(
        self,
        *,
        name: str,
        description: str,
        operation: Callable[[], BackgroundOperation[Any] | None],
        status_tool: str,
        version: str = _DEFAULT_TOOL_VERSION,
    ) -> None:
        super().__init__(name=name, description=description, operation=operation, version=version)
        self._status_tool = status_tool

    def answer(self, operation: BackgroundOperation[Any]) -> ToolResult:
        """start a run, or refuse because one is running.

        :param operation: the operation
        :ptype operation: BackgroundOperation[Any]
        :return: that it started, or a ``CONFLICT`` naming the run in progress
        :rtype: ToolResult
        """
        result: ToolResult
        if operation.start():
            result = ToolResult(
                success=True,
                content=f"started; {self._status_tool} says when it ends and how",
                metadata={"started": True, "run_id": operation.run_id},
            )
        else:
            started = operation.started_at
            since = "" if started is None else f" since {started.isoformat()}"
            result = ToolResult(
                success=False,
                content="",
                error=f"a run is already in progress{since}; {self._status_tool} says when it ends",
                error_code=CONFLICT,
            )
        return result


class RequestOperationTool(_OperationTool):
    """asks the operation to run (:meth:`BackgroundOperation.request`); a request while one runs is not refused.

    For an operation that drains requests, built with ``request=``, so the request and the run are
    one object's and cannot name different runs. Where :class:`StartOperationTool` answers a second
    start ``CONFLICT``, this answers that the run in progress is followed by one that takes it.

    :param name: the tool's namespaced name (``<provider>.<verb>``)
    :ptype name: str
    :param description: the sentence a caller routes on
    :ptype description: str
    :param operation: the operation, or None until the pod has built it
    :ptype operation: Callable[[], BackgroundOperation[Any] | None]
    :param status_tool: the status tool's name, which the answer points the caller to
    :ptype status_tool: str
    :param version: the tool's version
    :ptype version: str
    """

    def __init__(
        self,
        *,
        name: str,
        description: str,
        operation: Callable[[], BackgroundOperation[Any] | None],
        status_tool: str,
        version: str = _DEFAULT_TOOL_VERSION,
    ) -> None:
        super().__init__(name=name, description=description, operation=operation, version=version)
        self._status_tool = status_tool

    async def execute(self, **kwargs: Any) -> ToolResult:
        """refuse until the operation exists; then ask it to run.

        :param kwargs: none are taken
        :ptype kwargs: Any
        :return: that it started, or that the run in progress is followed by one that takes the request; its
            metadata carries ``started`` and ``run_id``, the id of the run that takes the request, which the
            status tool reports as ``run_id`` while it runs and ``last.run_id`` once it has ended
        :rtype: ToolResult
        """
        operation = self._operation()
        result: ToolResult
        if operation is None:
            result = ToolResult(success=False, content="", error=_NOT_READY, error_code=TOOL_NOT_READY)
        else:
            started, run_id = await operation.request_run()
            content = (
                f"started; {self._status_tool} says when it ends and how"
                if started
                else f"requested; it runs after the run in progress, and {self._status_tool} says when it ends"
            )
            result = ToolResult(success=True, content=content, metadata={"started": started, "run_id": run_id})
        return result


class OperationStatusTool(_OperationTool):
    """says whether the operation is running and how the last run ended.

    For an operation that shares its outcome (``BackgroundOperation(shared=)``) the last run is the
    newest any replica finished, and the answer says when it was another replica's. For one that
    shares its progress (``BackgroundOperation(shared_progress=)``) a run another replica makes is
    reported as running, on that replica, with the ``summary`` of its progress; and a run in
    progress on the replica that answers carries the ``summary`` it last reported, so the line reads
    the same whichever replica answers.

    **The sentence.** ``running since <time>`` or ``running on another replica (<pod_id>)``, or the
    state; then ``: <summary>`` of the run in progress, when it has reported one; then
    ``; now: <summary>`` of ``progress``, unless that is the line just said; then how the last run
    ended. A pod whose operation shares its progress needs no ``progress`` to show a run's: it
    gives one only for what else the pod is doing.

    **How the last run ended.** A run that raised ``failed``, with its error. One that returned ``succeeded``, with its
    result, unless ``ended`` reads its result as refused or failed (:class:`RunEnded`): then it ``was refused`` or
    ``failed``, with its why, and the answer's ``state`` says so too (``refused``, ``failed``) while no run is in
    progress; with ``ended`` given, ``last.ended`` carries ``ended`` and ``why`` either way. WHY (reports' prod, 2026-12-20): every LSF load
    was refused while the status read "the last run succeeded"; late is survivable, wrong is not.

    :param name: the tool's namespaced name (``<provider>.<noun>``)
    :ptype name: str
    :param description: the sentence a caller routes on
    :ptype description: str
    :param operation: the operation, or None until the pod has built it
    :ptype operation: Callable[[], BackgroundOperation[Any] | None]
    :param render_result: turns a result into JSON values for the answer; the result as it is when
        None. Give an operation's :class:`SharedOutcome` the same one, so another replica's run reads alike
    :ptype render_result: Callable[[Any], Any] | None
    :param progress: what the operation is doing now, as JSON values with a short ``summary`` line
        (phase, counts, timings): answered as ``progress`` whether or not a run is in progress, so a
        caller sees a long run move and what the operation's other work is doing between runs. It
        may be a coroutine function, for a progress that asks what another replica is doing
        (:meth:`BackgroundOperation.running_elsewhere`)
    :ptype progress: Callable[[], dict[str, Any] | Awaitable[dict[str, Any]]] | None
    :param ended: how a run that returned ended, read from its result as the answer carries it (``render_result``'s
        JSON form, or the shared record's, so it reads alike whichever replica ran it; a record's result too large to
        keep is a note of its size): a :class:`RunEnded`, or None for a run that says nothing (``succeeded``). None
        reads every returned run as succeeded, as before. One that raises is contained and the run said failed, its
        outcome unread: never succeeded on a guess
    :ptype ended: Callable[[Any], RunEnded | None] | None
    :param version: the tool's version
    :ptype version: str
    """

    def __init__(
        self,
        *,
        name: str,
        description: str,
        operation: Callable[[], BackgroundOperation[Any] | None],
        render_result: Callable[[Any], Any] | None = None,
        progress: Callable[[], dict[str, Any] | Awaitable[dict[str, Any]]] | None = None,
        ended: Callable[[Any], RunEnded | None] | None = None,
        version: str = _DEFAULT_TOOL_VERSION,
    ) -> None:
        super().__init__(name=name, description=description, operation=operation, version=version)
        self._render_result = render_result
        self._progress = progress
        self._ended = ended

    async def execute(self, **kwargs: Any) -> ToolResult:
        """refuse until the operation exists; then report it, its last run the newest of any replica's.

        :param kwargs: none are taken
        :ptype kwargs: Any
        :return: the status (:meth:`BackgroundOperation.status_across_replicas`)
        :rtype: ToolResult
        """
        operation = self._operation()
        result: ToolResult
        if operation is None:
            result = ToolResult(success=False, content="", error=_NOT_READY, error_code=TOOL_NOT_READY)
        else:
            status = await operation.status_across_replicas(self._render_result)
            progress = self._asked(operation)
            if inspect.isawaitable(progress):
                progress = await self._awaited(operation, progress)
            result = self._answer_with(status, progress)
        return result

    def answer(self, operation: BackgroundOperation[Any]) -> ToolResult:
        """the operation's status on this replica, as a sentence and as metadata.

        A ``progress`` that is a coroutine function cannot be awaited here; it is answered as
        unavailable, and :meth:`execute` (a call of the tool) is the way to it.

        :param operation: the operation
        :ptype operation: BackgroundOperation[Any]
        :return: the status (:meth:`BackgroundOperation.status`)
        :rtype: ToolResult
        """
        progress = self._asked(operation)
        if inspect.isawaitable(progress):
            if inspect.iscoroutine(progress):
                progress.close()
            progress = {"summary": "progress unavailable (it is read when the tool is called)"}
        return self._answer_with(operation.status(self._render_result), progress)

    def _asked(self, operation: BackgroundOperation[Any]) -> Any:
        """what ``progress`` answers when called: the progress, or an awaitable of it; a failure is said.

        :param operation: the operation
        :ptype operation: BackgroundOperation[Any]
        :return: None without a ``progress``; else its answer, or what stands for one that raised
        :rtype: Any
        """
        progress: Any = None
        if self._progress is not None:
            try:
                progress = self._progress()
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- the status (the last run's error above all) must answer even when what reports progress fails; logged and said
                contain(
                    exc,
                    log=log,
                    what=f"operation {operation.name}: its progress could not be read",
                    level="error",
                )
                progress = self._unavailable(operation, exc)
        return progress

    async def _awaited(
        self, operation: BackgroundOperation[Any], progress: Awaitable[dict[str, Any]]
    ) -> dict[str, Any]:
        """the progress an awaitable answers; a failure is said.

        :param operation: the operation
        :ptype operation: BackgroundOperation[Any]
        :param progress: what a coroutine ``progress`` returned
        :ptype progress: Awaitable[dict[str, Any]]
        :return: the progress, or what stands for one that raised
        :rtype: dict[str, Any]
        """
        answered: dict[str, Any]
        try:
            answered = await progress
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- the status (the last run's error above all) must answer even when what reports progress fails; logged and said
            contain(
                exc,
                log=log,
                what=f"operation {operation.name}: its progress could not be read",
                level="error",
            )
            answered = self._unavailable(operation, exc)
        return answered

    def _unavailable(self, operation: BackgroundOperation[Any], exc: Exception) -> dict[str, Any]:
        """what stands for a progress that could not be read; the caller has contained it.

        :param operation: the operation
        :ptype operation: BackgroundOperation[Any]
        :param exc: what reading it raised
        :ptype exc: Exception
        :return: a ``summary`` saying so, and the ``error``
        :rtype: dict[str, Any]
        """
        return {"summary": f"progress unavailable ({type(exc).__name__})", "error": str(exc)}

    def _answer_with(self, status: dict[str, Any], progress: dict[str, Any] | None) -> ToolResult:
        """a status as a sentence and as metadata, with the operation's progress.

        :param status: the operation's status
        :ptype status: dict[str, Any]
        :param progress: what the operation is doing now, when the tool was given a ``progress``
        :ptype progress: dict[str, Any] | None
        :return: the answer
        :rtype: ToolResult
        """
        last = status["last"]
        ending = None if last is None else self._ending(last)
        if ending is not None and self._ended is not None:
            # only for a caller that reads endings: an unchanged caller's answer is as it was, key for key
            last["ended"] = {"ended": ending.ended, "why": ending.why}
        if ending is not None:
            if status["state"] == "succeeded":
                # no run in progress here or elsewhere: the state is how the last run ended, never "succeeded" for one
                # that was refused (the class's WHY)
                status["state"] = ending.ended
        elsewhere = status.get("elsewhere")
        sentence = status["state"]
        if elsewhere is not None:
            sentence = f"running on another replica ({elsewhere['replica']})"
        elif status["running"]:
            sentence = f"running since {status['started_at']}"
        # the run's own line, said once: the same whichever replica answers
        said = (status.get("run_progress") or {}).get("summary")
        if said:
            sentence += f": {said}"
        if progress is not None:
            status["progress"] = progress
            if progress.get("summary") and progress["summary"] != said:
                sentence += f"; now: {progress['summary']}"
        if last is not None and ending is not None:
            detail = last["result"] if ending.ended == "succeeded" else ending.why
            where = f", on another replica ({last['replica']})," if last.get("other_replica") else ""
            sentence += f"; the last run{where} {_ENDED_WORDS[ending.ended]} at {last['finished_at']}: {detail}"
        return ToolResult(success=True, content=sentence, metadata=status)

    def _ending(self, last: dict[str, Any]) -> RunEnded:
        """how the last run ended: failed with its error when it raised; else as ``ended`` reads its result.

        :param last: the last run, as the status carries it
        :ptype last: dict[str, Any]
        :return: the ending
        :rtype: RunEnded
        """
        ending = RunEnded("succeeded")
        if last["error"] is not None:
            ending = RunEnded("failed", why=last["error"])
        elif self._ended is not None:
            try:
                said = self._ended(last["result"])
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- the status must answer whatever the pod's reading of its result raises; logged, and the run said failed, never succeeded on a guess
                contain(exc, log=log, what="how the last run ended could not be read from its result", level="error")
                said = RunEnded("failed", why=f"its outcome could not be read ({type(exc).__name__}: {exc})")
            if said is not None:
                ending = said
        return ending


def _recorded_error(error: str | None) -> str | None:
    """a failed run's reason as the shared record keeps it: its type and the start of its message, at most
    :data:`_RECORDED_ERROR_CHARS` characters, saying when it was cut.

    :param error: the reason, ``<ExceptionType>: <message>``; None for a run that succeeded
    :ptype error: str | None
    :return: the reason, cut to the bound when longer; None when there is none
    :rtype: str | None
    """
    recorded = error
    if error is not None and len(error) > _RECORDED_ERROR_CHARS:
        said = f" [cut: {len(error)} characters; the replica's log has it whole]"
        recorded = error[: _RECORDED_ERROR_CHARS - len(said)] + said
    return recorded


def _mark_error_seen(task: asyncio.Task[None]) -> None:
    """Mark a finished wait's error as seen: it was logged when raised, and awaiting the task raises it still.

    :param task: the finished wait
    :ptype task: asyncio.Task[None]
    :return: nothing
    :rtype: None
    """
    if not task.cancelled():
        task.exception()
