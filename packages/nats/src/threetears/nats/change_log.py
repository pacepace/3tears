"""what a change log holds, in terms free of the NATS client: its state, and one entry.

A change log (:class:`threetears.nats.kv.NatsChangeLog`) is an append-only log of keyed records over
one JetStream stream, whose sequence numbers each record. These are the values it answers with, here
so that a test double and a reader that never opens a connection can name them without importing
nats-py, and :class:`ChangeLogLike`, what a caller uses of the log (a client binds one by name through
:class:`~threetears.nats.capabilities.ChangeLogBinder`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from threetears.nats.kv_watch import KvKeyUpdate

__all__ = [
    "CHANGE_LOG_AGED_OUT_THROUGH_METADATA",
    "CHANGE_LOG_BEGAN_METADATA",
    "CHANGE_LOG_CLEANUP_FLOOR_METADATA",
    "CHANGE_LOG_CONTINUES_METADATA",
    "CHANGE_LOG_COVERED_FROM_METADATA",
    "CHANGE_LOG_INCARNATION_METADATA",
    "CHANGE_LOG_RESTORING_METADATA",
    "ChangeLogEntry",
    "ChangeLogLike",
    "ChangeLogState",
    "KEPT_RECORD_TTL",
    "aged_out_through_metadata",
    "cleanup_floor_metadata",
    "published_aged_out_through",
    "published_cleanup_floor",
]

#: the metadata key a change log's stream carries its incarnation under
CHANGE_LOG_INCARNATION_METADATA: Final = "threetears_incarnation"

#: the metadata key a change log's stream carries the time of its very first record under, as the server says it, or
#: :data:`BEGAN_BEFORE` for a log first labelled once that record had aged out. WHY: servers that ALL restart bring a
#: memory stream back empty with the settings it had, its incarnation and creation time among them, and numbering from
#: one. Its first record is then another one than the label names, which tells it from the log it was
CHANGE_LOG_BEGAN_METADATA: Final = "threetears_began"
BEGAN_BEFORE: Final = "before"

#: the metadata keys a restored log names the incarnation it continues under, and the sequence of that
#: incarnation from which the restore's change notes cover every epoch (empty when they cover none): a
#: follower whose mark is at or past it walks every restored record and has missed nothing
CHANGE_LOG_CONTINUES_METADATA: Final = "threetears_continues"
CHANGE_LOG_COVERED_FROM_METADATA: Final = "threetears_covered_from"

#: the metadata key a log being restored names the lost incarnation under, from its declaration until the
#: restore's last append: the continuation (:data:`CHANGE_LOG_CONTINUES_METADATA`) is written only then, so a
#: follower never carries its mark over to a log that does not yet hold everything the notes name
CHANGE_LOG_RESTORING_METADATA: Final = "threetears_restoring"

#: the metadata key the log's owner (the hub's keeper) publishes the restore window's cleanup floor F under, as
#: ``<incarnation>:<F>``: what a reader that may not read the log by sequence (a pod) learns F from, in the same
#: ``STREAM.INFO`` it already reads the log's state with. A value naming another incarnation is not this log's floor,
#: and a log whose owner publishes none (an older hub) has none: that reader's quiet-time cleanup then removes nothing
CHANGE_LOG_CLEANUP_FLOOR_METADATA: Final = "threetears_cleanup_floor"

#: the metadata key the log's owner (the hub's keeper) publishes how far the log has aged out under, as
#: ``<incarnation>:<N>``: every record at or below N that was not kept (:data:`KEPT_RECORD_TTL`) is gone by age.
#: WHY (the owner's ruling): a kept record never expires, so once one sits at the log's front the stream's
#: ``first_seq`` stays on it while the records after it age out, and a reader judging age by ``first_seq`` would take
#: a walk over aged-out records for a whole one. A reader judges by :attr:`ChangeLogState.held_from` instead. A log
#: whose owner publishes none (an older hub, or a log that keeps no records) has none, and ``first_seq`` alone decides,
#: as before
CHANGE_LOG_AGED_OUT_THROUGH_METADATA: Final = "threetears_aged_out_through"

#: the ``Nats-TTL`` value a kept record is appended with: it never expires by age (NATS 2.11+, the stream's
#: ``allow_msg_ttl`` on). The writer keeps only a record of a table whose durable list of delta files has not heard it
#: yet (plan 2 T7b, the owner's ruling); the hub removes it once the list holds it and the log has aged past it
KEPT_RECORD_TTL: Final = "never"


def _published(value: str | None, incarnation: str) -> int | None:
    """the number a log's metadata value ``<incarnation>:<n>`` publishes for ``incarnation``.

    :param value: the metadata's value, or ``None`` when absent
    :ptype value: str | None
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :return: n, or ``None`` when absent, malformed, or published for another incarnation
    :rtype: int | None
    """
    named, _, number = (value or "").rpartition(":")
    return int(number) if named == incarnation and number.isdigit() else None


def published_cleanup_floor(value: str | None, incarnation: str) -> int | None:
    """the floor a log's metadata publishes (:data:`CHANGE_LOG_CLEANUP_FLOOR_METADATA`) for ``incarnation``.

    :param value: the metadata's value, or ``None`` when absent
    :ptype value: str | None
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :return: F, or ``None`` when absent, malformed, or published for another incarnation
    :rtype: int | None
    """
    return _published(value, incarnation)


def published_aged_out_through(value: str | None, incarnation: str) -> int | None:
    """how far the log has aged out, as its metadata publishes it (:data:`CHANGE_LOG_AGED_OUT_THROUGH_METADATA`).

    :param value: the metadata's value, or ``None`` when absent
    :ptype value: str | None
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :return: N, or ``None`` when absent, malformed, or published for another incarnation
    :rtype: int | None
    """
    return _published(value, incarnation)


def aged_out_through_metadata(through: int, incarnation: str) -> str:
    """the metadata value publishing ``through`` for ``incarnation`` (:data:`CHANGE_LOG_AGED_OUT_THROUGH_METADATA`).

    :param through: N
    :ptype through: int
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :return: ``<incarnation>:<N>``
    :rtype: str
    """
    return f"{incarnation}:{through}"


def cleanup_floor_metadata(floor: int, incarnation: str) -> str:
    """the metadata value publishing ``floor`` for ``incarnation`` (:data:`CHANGE_LOG_CLEANUP_FLOOR_METADATA`).

    :param floor: F
    :ptype floor: int
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :return: ``<incarnation>:<F>``
    :rtype: str
    """
    return f"{incarnation}:{floor}"


@dataclass(frozen=True, slots=True)
class ChangeLogState:
    """what a change log's stream holds, as ``STREAM.INFO`` reports it.

    :ivar first_seq: the oldest sequence still held
    :ivar last_seq: the newest sequence written (0 when nothing has been)
    :ivar bytes: the bytes held
    :ivar max_bytes: the byte bound, or ``None`` when unbounded
    :ivar incarnation: the stream's incarnation, minted when it was declared, so a sequence under one
        incarnation is never compared with one under another. A memory log whose servers ALL restarted is back empty under
        the incarnation it had: it is a lost log, has no state, and gets a new incarnation when it is declared again
        (:data:`CHANGE_LOG_BEGAN_METADATA`)
    :ivar continues: for a restored log, the incarnation of the lost log it continues; ``None`` otherwise
    :ivar covered_from: the sequence of :attr:`continues` from which the restore's change notes cover every
        epoch, so a follower whose mark is at or past it misses nothing by walking the restored log;
        ``None`` when the notes cover none of it, or the log continues none
    :ivar max_age: how long the log keeps a record, as declared; ``None`` when unbounded or not said
    :ivar restoring: for a log whose restore has not finished, the incarnation of the lost log it is being
        restored from; ``None`` otherwise. Such a log continues nothing yet
    :ivar cleanup_floor: the restore window's cleanup floor F as the log's owner last published it for this
        incarnation (:data:`CHANGE_LOG_CLEANUP_FLOOR_METADATA`), at most one keeper mark old; ``None`` when it
        published none
    :ivar open_to_writers: whether the log takes every key's append. False only between a declaration with an
        anchor and its opening: the log then holds its anchor and refuses every other append as absent, so a writer
        waiting for a restored log waits on
    :ivar keeps_records: whether the log takes a kept record (the stream's ``allow_msg_ttl``, which NATS never turns
        off once on): a writer keeps a record only then, since the stream refuses a ``Nats-TTL`` header otherwise
    :ivar aged_out_through: how far the log has aged out (:data:`CHANGE_LOG_AGED_OUT_THROUGH_METADATA`), as its owner
        last published it for this incarnation; ``None`` when it published none
    :ivar tells_its_loss: whether the log is labelled with its first record, so that one back empty under the same
        settings is known for lost. A declare labels it, once it holds a record
    """

    first_seq: int
    last_seq: int
    bytes: int
    max_bytes: int | None
    incarnation: str
    continues: str | None = None
    covered_from: int | None = None
    max_age: timedelta | None = None
    restoring: str | None = None
    cleanup_floor: int | None = None
    open_to_writers: bool = True
    keeps_records: bool = False
    aged_out_through: int | None = None
    tells_its_loss: bool = False

    @property
    def held_from(self) -> int:
        """the oldest sequence a reader may count on the log holding every record from: past :attr:`first_seq` and
        past what the owner published as aged out (:attr:`aged_out_through`). Every record before it is judged aged
        out, a kept one there included: a reader past the log reads the durable list, which holds it.

        :return: the sequence
        :rtype: int
        """
        if self.aged_out_through is None:
            return self.first_seq
        return max(self.first_seq, self.aged_out_through + 1)


@dataclass(frozen=True, slots=True)
class ChangeLogEntry:
    """one message of a change log.

    :ivar seq: its stream sequence
    :ivar key: the key it was appended under
    :ivar value: its bytes
    :ivar kept: whether it never expires by age (appended with ``Nats-TTL: never``): a record held below how far the
        log aged out only because it is kept, so it says nothing of the key's records after it that were not
    """

    seq: int
    key: str
    value: bytes
    kept: bool = False


@runtime_checkable
class ChangeLogLike(Protocol):
    """what a caller uses of a change log: :class:`threetears.nats.kv.NatsChangeLog`, or its test double
    (:class:`threetears.core.testing.kv.FakeChangeLog`), each satisfying it structurally."""

    async def declare(
        self,
        *,
        max_age: timedelta,
        max_bytes: int,
        replicas: int | None,
        incarnation: str | None = None,
        first_seq: int | None = None,
        continues: tuple[str, int | None] | None = None,
        restoring: str | None = None,
        anchor: tuple[str, bytes] | None = None,
    ) -> ChangeLogState: ...

    async def state(self) -> ChangeLogState | None: ...

    async def label_restored(self, *, continues: tuple[str, int | None]) -> ChangeLogState: ...

    async def label_cleanup_floor(self, floor: int) -> ChangeLogState: ...

    async def label_aged_out_through(self, through: int) -> ChangeLogState: ...

    async def append(
        self,
        key: str,
        value: bytes,
        *,
        msg_id: str,
        supersedes: bool = False,
        keep: bool = False,
        expected_last: int | None = None,
    ) -> int: ...

    async def raise_bound(
        self, max_bytes: int, *, rollups: bool, keep_records: bool = False
    ) -> dict[str, tuple[Any, Any]]: ...

    async def oldest_unkept(self, seq: int) -> tuple[int | None, int]: ...

    async def newest_gone(self, start: int, head: int) -> tuple[int | None, int]: ...

    async def remove_through(self, key: str, seq: int) -> None: ...

    async def last(self, key: str) -> ChangeLogEntry | None: ...

    async def at(self, seq: int) -> ChangeLogEntry | None: ...

    async def first_held(self, seq: int) -> ChangeLogEntry | None: ...

    async def next_after(self, key: str, seq: int) -> ChangeLogEntry | None: ...

    async def records_after(self, key: str, seq: int, upto: int) -> list[ChangeLogEntry]: ...

    def watch(
        self,
        key: str,
        *,
        on_open: Callable[[], None] | None = None,
        on_gone: Callable[[], None] | None = None,
    ) -> AsyncGenerator[KvKeyUpdate]: ...
