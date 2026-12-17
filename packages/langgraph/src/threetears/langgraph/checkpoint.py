"""LangGraph checkpoint saver with three-tier caching.

implements :class:`~langgraph.checkpoint.base.BaseCheckpointSaver`
over an :class:`~threetears.langgraph.protocols.AsyncQueryExecutor`
with optional L1 (pod-local, fast) and L2 (shared, network-backed)
read caches in front of the L3 database tier:

- L3 (database): source of truth. reached via the
  :class:`AsyncQueryExecutor` protocol. trusted services pass a
  :class:`~threetears.langgraph.protocols.AsyncpgPoolAdapter` over
  their :class:`asyncpg.Pool`; sandboxed agents pass
  :class:`~threetears.core.backends.nats_proxy.NatsProxyL3Backend`
  directly because it implements the protocol natively.
- L2 (distributed cache): optional hot cache (e.g. NATS KV, Redis).
- L1 (local cache): optional in-memory/local cache (e.g. SQLite).

all L1 and L2 operations degrade gracefully on failure -- cache
misses fall through to the next tier, and cache write failures are
logged and swallowed so the graph never crashes due to cache
infrastructure issues.

L3 does NOT degrade in general: it is the source of truth, and a
failed read or checkpoint write must reach the caller. The single
exception is the crash-recovery half of
:meth:`ThreeTierCheckpointSaver.aput_writes`, which LangGraph calls
from executor teardown where a raise kills a turn that has already
answered. That carve-out is scoped by channel, not by tier -- the
control-channel writes arriving at the same method still raise,
because losing one changes what the run does. See that method for
the full rule.

every saver states a tenancy decision at construction:
``scope: CheckpointScope`` has no default, so a caller names one
customer, says in writing that it deliberately names none, or says
that it serves many and each call will name its own. when a customer
is resolved it is folded into the stored ``thread_id`` and so into
every key the call addresses at all three tiers -- see
:meth:`ThreeTierCheckpointSaver.storage_thread_id` for why the
customer lives in the key rather than in a column, and
:meth:`ThreeTierCheckpointSaver.adelete_customer_threads` for the
purge that tenancy exists to make possible. an unscoped saver is
byte-for-byte what it was before tenancy existed, which is what makes
the required parameter adoptable without moving a row -- see the class
docstring for the per-consumer upgrade path.

namespace-task-01 phase 8.5l-4 merged the former
``ProxyCheckpointSaver`` into this class after Pace's pushback
on the "genuinely distinct deployment targets" claim. the split
was 95% duplicate code separated only by the database-parameter
type and a couple of private helper names. the unified class
takes the protocol, so both deployment contexts (direct pool via
the adapter; sandboxed agent via the NATS L3 proxy) flow through
one implementation with no parallel path.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Iterator, Mapping, Sequence
from array import array
from dataclasses import dataclass, replace
from operator import itemgetter
from typing import Any, Final, cast
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from threetears.core import packed_keys
from threetears.core.keyed import (
    AnyOf,
    Count,
    Fragment,
    KeyBatch,
    Sort,
    Sum,
    aggregate_keyed,
    delete_keyed,
    keyset_page,
    keyset_rows,
    read_by,
    read_row,
    update_keyed,
)
from threetears.core.operator import operator_command
from threetears.langgraph.anonymize import (
    METADATA_CHANNEL,
    CheckpointAnonymization,
    MetadataKeyClassification,
    UnreadableCheckpointBlob,
    metadata_key_classification,
)
from threetears.langgraph.anonymize_workers import BlobOutcome, StoredBlob, anonymize_in_workers
from threetears.langgraph.checkpoint_scope import CheckpointScope
from threetears.langgraph.protocols import (
    AsyncQueryExecutor,
    CheckpointL1Cache,
    CheckpointL2Cache,
    CheckpointL2PrefixCache,
    CheckpointL2RevisionCache,
    CheckpointL2ValueLimit,
    FlushCallback,
)
from threetears.langgraph.serde import UUIDSafeSerializer
from threetears.observe import contain, get_logger

from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    get_checkpoint_id,
    get_checkpoint_metadata,
)
from threetears.interfaces.errors import PicklesWhole

__all__ = [
    "CHECKPOINT_BLOB_BYTES",
    "DELTA_COUNTERS_METADATA_KEY",
    "WRITE_BLOB_BYTES",
    "CheckpointCacheError",
    "CheckpointPruneResult",
    "CheckpointPurgeIncompleteError",
    "KeepLatestCounts",
    "ThreeTierCheckpointSaver",
    "keep_latest_counts",
]

log = get_logger(__name__)

#: a thread's checkpoints newest first: their key's last column, descending (checkpoint ids sort by time)
_NEWEST_FIRST: Final = (Sort("checkpoint_id", cast=None, descending=True),)


class CheckpointCacheError(RuntimeError):
    """an L1 or L2 checkpoint cache operation failed; the message names the tier and the cause.

    raised by :meth:`ThreeTierCheckpointSaver.l1_get` / :meth:`~ThreeTierCheckpointSaver.l2_get`
    where they used to answer ``None`` -- the same ``None`` as "not cached" -- and by
    :meth:`~ThreeTierCheckpointSaver.l2_delete_prefix` where it used to answer ``False``, the same
    ``False`` as "this cache cannot sweep by prefix". :meth:`~ThreeTierCheckpointSaver.aget_tuple`
    records a read failure as a miss caused by an error and reads L3. :meth:`l1_delete` and
    :meth:`l2_delete` raise it too; a purge collects those as
    :class:`CheckpointPurgeIncompleteError`.
    """


class CheckpointPurgeIncompleteError(PicklesWhole, CheckpointCacheError):
    """a purge deleted the durable rows, but at least one cache delete or sweep failed.

    raised by :meth:`ThreeTierCheckpointSaver.adelete_thread`,
    :meth:`~ThreeTierCheckpointSaver.adelete_customer_threads` and
    :meth:`~ThreeTierCheckpointSaver.aprune` once every tier has been tried, so an erasure that left cached bundles behind says so instead of reporting
    success. it is a :class:`CheckpointCacheError`, and told apart from a failed READ by its
    type and :attr:`l3_committed`.

    retrying the purge is safe and is the remedy: every step is a delete, so a second run
    deletes nothing twice and only finishes what the first could not. until it succeeds,
    the saver that raised this reads the purged thread from L3 alone, so it never serves the
    erased thread back from its caches; another saver sharing the L2 bucket can, until the
    retry lands.

    :ivar l3_committed: always ``True`` -- the durable rows are gone; only cache entries may remain
    :ivar failures: the cache failures, in the order the tiers were tried
    """

    l3_committed = True

    def __init__(self, what: str, failures: list[CheckpointCacheError]) -> None:
        """
        :param what: the purge that ran, for the message
        :ptype what: str
        :param failures: the cache failures, in the order the tiers were tried
        :ptype failures: list[CheckpointCacheError]
        :return: nothing
        :rtype: None
        """
        super().__init__(
            f"{what}: the durable rows are deleted but {len(failures)} cache step(s) failed: "
            + "; ".join(str(failure) for failure in failures)
            + ". Retrying the purge is safe."
        )
        self.failures = failures


_DEFAULT_L2_BUCKET = "checkpoints"

#: the most L2 keys one saver keeps off its caches after a write AND its delete both failed. Such
#: a key may still hold an older checkpoint, so the saver reads it from L3 until a later put or
#: delete of it lands. During a long NATS outage every written key lands here; past this many the
#: oldest is dropped with a WARNING naming it, and reads of it may again meet what L2 still holds.
_L2_WRITE_BYPASS_LIMIT: Final = 4096


#: a bypass chunk of at most this many keys is searched as one substring (C, a few KB); a bigger one by bisection
_BYPASS_SCAN_ROWS: Final = 32


@dataclass(frozen=True, slots=True)
class _BypassChunk:
    """some of the write bypass's keys as packed batches (:mod:`threetears.core.packed_keys`), never changed once built.

    A key is not cut out of the batches when it leaves: the oldest leave by ``head`` moving past them, any other by
    being named in ``lifted``; the chunk is rebuilt from its live keys once fewer than half are left.

    :ivar order: the keys' texts, oldest first
    :ivar order_offsets: :func:`~threetears.core.packed_keys.offsets_of` of ``order``
    :ivar by_text: the same texts sorted, searched by bisection
    :ivar by_text_offsets: :func:`~threetears.core.packed_keys.offsets_of` of ``by_text``
    :ivar order_rows: each sorted text's row in ``order``
    :ivar head: the rows of ``order`` before this have left
    :ivar lifted: texts at or past ``head`` that have left
    :ivar dead: how many those are
    """

    order: str
    order_offsets: array[int]
    by_text: str
    by_text_offsets: array[int]
    order_rows: array[int]
    head: int = 0
    lifted: str = packed_keys.NO_KEYS
    dead: int = 0

    @property
    def rows(self) -> int:
        """how many texts the chunk was built with.

        :return: the count
        :rtype: int
        """
        return len(self.order_offsets) - 1

    @property
    def live(self) -> int:
        """how many of the chunk's keys are still bypassed.

        :return: the count
        :rtype: int
        """
        return self.rows - self.head - self.dead

    def holds(self, text: str) -> bool:
        """whether the chunk still bypasses the key whose text is ``text``.

        :param text: the key's :func:`~threetears.core.packed_keys.key_text`
        :ptype text: str
        :return: ``True`` when it does
        :rtype: bool
        """
        if self.rows <= _BYPASS_SCAN_ROWS:
            found = packed_keys.names(self.order[self.order_offsets[self.head] :], text)
        else:
            at = packed_keys.find_sorted(self.by_text, self.by_text_offsets, text)
            found = at >= 0 and self.order_rows[at] >= self.head
        return found and (self.dead == 0 or not packed_keys.names(self.lifted, text))

    def live_texts(self) -> list[str]:
        """the texts still bypassed, oldest first (a list for the caller's own use).

        :return: the texts
        :rtype: list[str]
        """
        every = packed_keys.texts(self.order)[self.head :]
        if self.dead == 0:
            return every
        gone = frozenset(packed_keys.texts(self.lifted))
        return [text for text in every if text not in gone]

    def settled(self) -> _BypassChunk | None:
        """this chunk, rebuilt from its live keys once fewer than half are left; ``None`` once none is.

        :return: the chunk, or ``None``
        :rtype: _BypassChunk | None
        """
        if self.live == 0:
            return None
        return _bypass_chunk(self.live_texts()) if 2 * self.live < self.rows else self

    def without(self, text: str) -> _BypassChunk | None:
        """this chunk with ``text`` lifted.

        :param text: a text the chunk holds
        :ptype text: str
        :return: the new chunk, or ``None`` once none is left
        :rtype: _BypassChunk | None
        """
        return replace(self, lifted=packed_keys.with_text(self.lifted, text), dead=self.dead + 1).settled()

    def appended(self, text: str) -> _BypassChunk:
        """this small chunk (no sorted index) with ``text`` its newest key.

        :param text: a key text it does not hold
        :ptype text: str
        :return: the new chunk
        :rtype: _BypassChunk
        """
        offsets = array("q", self.order_offsets)
        offsets.append(len(self.order) + len(text))
        return replace(self, order=packed_keys.with_text(self.order, text), order_offsets=offsets)

    def oldest(self) -> tuple[str, _BypassChunk | None]:
        """the oldest text still bypassed, and this chunk with it dropped.

        :return: the text and the chunk without it (``None`` once none is left)
        :rtype: tuple[str, _BypassChunk | None]
        """
        head, lifted, dead = self.head, self.lifted, self.dead
        text = packed_keys.text_at(self.order, self.order_offsets, head)
        while dead and packed_keys.names(lifted, text):
            lifted = packed_keys.without_text(lifted, text)
            dead -= 1
            head += 1
            text = packed_keys.text_at(self.order, self.order_offsets, head)
        return text, replace(self, head=head + 1, lifted=lifted, dead=dead).settled()


def _bypass_chunk(texts: list[str]) -> _BypassChunk:
    """a chunk of ``texts``, oldest first.

    :param texts: distinct key texts, oldest first
    :ptype texts: list[str]
    :return: the chunk
    :rtype: _BypassChunk
    """
    if len(texts) <= _BYPASS_SCAN_ROWS:
        # searched as one substring: no sorted index
        return _BypassChunk(
            packed_keys.packed(texts), packed_keys.offsets_of(texts), packed_keys.NO_KEYS, array("q"), array("q")
        )
    rows = sorted(range(len(texts)), key=texts.__getitem__)
    by_text = [texts[row] for row in rows]
    return _BypassChunk(
        packed_keys.packed(texts),
        packed_keys.offsets_of(texts),
        packed_keys.packed(by_text),
        packed_keys.offsets_of(by_text),
        array("q", rows),
    )


@dataclass(frozen=True, slots=True)
class _WriteBypass:
    """the L2 keys a saver reads from L3 alone, oldest first, as immutable chunks replaced whole.

    A key added joins the newest chunk while that is small (searched as one substring); a full one is sealed with a
    sorted index and merged log-structured -- a chunk no bigger than the one after it is merged into it -- so the
    bypass holds O(log keys) chunks and a check is a bisection of each. Past ``limit`` keys the oldest is dropped.

    :ivar chunks: the chunks, oldest first
    :ivar held: how many keys they still bypass
    """

    chunks: tuple[_BypassChunk, ...] = ()
    held: int = 0

    def _holding(self, text: str) -> int:
        """which chunk still bypasses ``text``, newest first.

        :param text: a key text
        :ptype text: str
        :return: the chunk's place, or ``-1``
        :rtype: int
        """
        for at in range(len(self.chunks) - 1, -1, -1):
            if self.chunks[at].holds(text):
                return at
        return -1

    def holds(self, key: str) -> bool:
        """whether ``key`` is bypassed.

        :param key: an L2 key
        :ptype key: str
        :return: ``True`` when it is
        :rtype: bool
        """
        return bool(self.chunks) and self._holding(packed_keys.key_text((key,))) >= 0

    def without(self, key: str) -> _WriteBypass:
        """the bypass with ``key`` lifted; this one when it does not hold it.

        :param key: an L2 key
        :ptype key: str
        :return: the bypass
        :rtype: _WriteBypass
        """
        if not self.chunks:
            return self
        text = packed_keys.key_text((key,))
        at = self._holding(text)
        if at < 0:
            return self
        kept = self.chunks[at].without(text)
        chunks = (*self.chunks[:at], *((kept,) if kept is not None else ()), *self.chunks[at + 1 :])
        return _WriteBypass(chunks, self.held - 1)

    def with_newest(self, key: str, limit: int) -> tuple[_WriteBypass, list[str]]:
        """the bypass with ``key`` its newest key (held once), and the oldest dropped past ``limit``.

        :param key: an L2 key
        :ptype key: str
        :param limit: the most keys it holds
        :ptype limit: int
        :return: the bypass and the texts it dropped, oldest first (a list for the caller's own use)
        :rtype: tuple[_WriteBypass, list[str]]
        """
        lifted = self.without(key)
        chunks = lifted.chunks
        text = packed_keys.key_text((key,))
        if chunks and chunks[-1].rows < _BYPASS_SCAN_ROWS and not chunks[-1].dead:
            newest = chunks[-1].appended(text)
            chunks = chunks[:-1]
        else:
            newest = _bypass_chunk([text])
        if newest.rows >= _BYPASS_SCAN_ROWS:
            while chunks and chunks[-1].live <= newest.live:
                newest = _bypass_chunk([*chunks[-1].live_texts(), *newest.live_texts()])
                chunks = chunks[:-1]
        chunks = (*chunks, newest)
        held = lifted.held + 1
        dropped: list[str] = []
        while held > limit:
            text, rest = chunks[0].oldest()
            dropped.append(text)
            chunks = (*((rest,) if rest is not None else ()), *chunks[1:])
            held -= 1
        return _WriteBypass(chunks, held), dropped

    def keys(self) -> tuple[str, ...]:
        """every bypassed key's text, oldest first (status and tests; O(keys)).

        :return: the texts
        :rtype: tuple[str, ...]
        """
        return tuple(text for chunk in self.chunks for text in chunk.live_texts())


#: separates the customer from the caller's own thread id inside a stored
#: ``thread_id``. a UUID's text form contains no ``/``, so the split point is
#: unambiguous and a customer prefix can never be forged by a thread id.
_CUSTOMER_SEPARATOR = "/"

#: width of the ``thread_id`` column in
#: :mod:`threetears.langgraph.migrations.v001_create_checkpoint_tables`.
#: the customer prefix is checked against it here so an overflow surfaces as an
#: arithmetic error naming both halves, rather than as a driver error or (on a
#: database that truncates rather than rejects) as two customers sharing a row.
_MAX_THREAD_ID_LENGTH = 255

#: rows read per page when anonymizing a thread's checkpoints or pending writes.
_DEFAULT_ANONYMIZE_BATCH = 200

#: a thread's checkpoints in their key's order (namespace, then id), as anonymization pages them; each typed, since a
#: page past a cursor binds the cursor's text cast back to its column's type
_CHECKPOINT_KEY_ORDER: Final = (Sort("checkpoint_ns", cast="text"), Sort("checkpoint_id", cast="text"))

#: a thread's pending writes in their key's order, as anonymization pages them (``idx`` an integer)
_WRITE_KEY_ORDER: Final = (
    Sort("checkpoint_ns", cast="text"),
    Sort("checkpoint_id", cast="text"),
    Sort("task_id", cast="text"),
    Sort("idx", cast="integer"),
)

#: the strategies :meth:`ThreeTierCheckpointSaver.aprune` accepts, LangGraph's two names.
_PRUNE_STRATEGIES: Final = ("keep_latest", "delete")

#: the turn-metadata key LangGraph writes while a ``DeltaChannel`` holds updates that the checkpoint
#: itself does not: such a channel is rebuilt by walking the checkpoint's ancestors and their writes,
#: so the ancestors of a checkpoint carrying this key must not be pruned. LangGraph drops the key once
#: every delta channel has been snapshotted. The serializer writes map keys as their UTF-8 text (msgpack
#: and JSON alike), so the stored ``metadata_`` bytes contain it verbatim and SQL can test for it
#: without decoding a row.
DELTA_COUNTERS_METADATA_KEY: Final = "counters_since_delta_snapshot"


@dataclass(frozen=True, slots=True)
class CheckpointPruneResult:
    """what one :meth:`ThreeTierCheckpointSaver.aprune` call deleted.

    LangGraph's ``aprune`` returns ``None``; returning this instead is compatible with every
    caller written against that signature and lets an operator say what a prune bought.

    :ivar strategy: ``"keep_latest"`` or ``"delete"``
    :ivar threads: distinct threads named in the call
    :ivar checkpoints_deleted: ``checkpoints`` rows deleted
    :ivar writes_deleted: ``checkpoint_writes`` rows deleted
    :ivar namespaces_held: namespaces ``keep_latest`` left whole because their newest checkpoint
        still needs its ancestors (:data:`DELTA_COUNTERS_METADATA_KEY`); always 0 for ``delete``
    """

    strategy: str
    threads: int
    checkpoints_deleted: int
    writes_deleted: int
    namespaces_held: int


#: a row's blob bytes as stored (after compression), the figure a prune frees inside the table: a checkpoint's
#: checkpoint and metadata, read as ``t``
CHECKPOINT_BLOB_BYTES: Final = "pg_column_size(t.checkpoint) + coalesce(pg_column_size(t.metadata_), 0)"

#: a pending write's blob bytes as stored, read as ``t``
WRITE_BLOB_BYTES: Final = "pg_column_size(t.blob)"

#: ``kept`` is its namespace's newest checkpoint, which ``keep_latest`` keeps, and carries no
#: :data:`DELTA_COUNTERS_METADATA_KEY` (``$1``, as bytes), so its ancestors may go. "Newest" is the largest
#: ``checkpoint_id`` -- the column and collation :meth:`ThreeTierCheckpointSaver.aget_tuple` and
#: :meth:`~ThreeTierCheckpointSaver.alist` order by (``ORDER BY checkpoint_id DESC``), so "the one kept" and "the one a
#: resume reads" cannot disagree
_KEPT_PRUNES: Final = (
    "(kept.metadata_ IS NULL OR position($1::bytea IN kept.metadata_) = 0) "
    "AND NOT EXISTS (SELECT 1 FROM checkpoints newer WHERE newer.thread_id = kept.thread_id "
    "AND newer.checkpoint_ns = kept.checkpoint_ns AND newer.checkpoint_id > kept.checkpoint_id)"
)

#: a row ``t`` (of either table) ``keep_latest`` removes: its namespace's kept checkpoint is newer, and lets its
#: ancestors go. Decided when the statement runs, by the keys of ``t``'s own namespace
_PRUNED_ROW: Final = (
    "EXISTS (SELECT 1 FROM checkpoints kept WHERE kept.thread_id = t.thread_id "
    f"AND kept.checkpoint_ns = t.checkpoint_ns AND kept.checkpoint_id > t.checkpoint_id AND {_KEPT_PRUNES})"
)

#: the same guard on the deleted ``checkpoints`` row, named by its table as a keyed delete writes it
_PRUNED_CHECKPOINT: Final = (
    "EXISTS (SELECT 1 FROM checkpoints kept WHERE kept.thread_id = checkpoints.thread_id "
    "AND kept.checkpoint_ns = checkpoints.checkpoint_ns AND kept.checkpoint_id > checkpoints.checkpoint_id "
    f"AND {_KEPT_PRUNES})"
)

#: the same guard on the deleted ``checkpoint_writes`` row
_PRUNED_WRITE: Final = (
    "EXISTS (SELECT 1 FROM checkpoints kept WHERE kept.thread_id = checkpoint_writes.thread_id "
    "AND kept.checkpoint_ns = checkpoint_writes.checkpoint_ns AND kept.checkpoint_id > checkpoint_writes.checkpoint_id "
    f"AND {_KEPT_PRUNES})"
)

#: a namespace ``keep_latest`` leaves whole: ``t`` is its newest checkpoint and carries
#: :data:`DELTA_COUNTERS_METADATA_KEY` (``$1``, as bytes)
_HELD_NEWEST: Final = (
    "position($1::bytea IN t.metadata_) > 0 "
    "AND NOT EXISTS (SELECT 1 FROM checkpoints newer WHERE newer.thread_id = t.thread_id "
    "AND newer.checkpoint_ns = t.checkpoint_ns AND newer.checkpoint_id > t.checkpoint_id)"
)


@dataclass(frozen=True, slots=True)
class KeepLatestCounts:
    """what ``keep_latest`` would remove from some threads, counted by the guards the prune deletes by.

    :ivar checkpoint_rows: ``checkpoints`` rows it removes
    :ivar write_rows: ``checkpoint_writes`` rows it removes
    :ivar bytes: their blob bytes as stored (:data:`CHECKPOINT_BLOB_BYTES`, :data:`WRITE_BLOB_BYTES`)
    :ivar namespaces_held: namespaces it leaves whole, their newest checkpoint still needing its ancestors
    """

    checkpoint_rows: int
    write_rows: int
    bytes: int
    namespaces_held: int


def _number(value: Any) -> int:
    """an aggregate's answer as an integer: a sum of no row is None (0), a ``bigint`` sum a ``Decimal``.

    :param value: the answer
    :ptype value: Any
    :return: the integer
    :rtype: int
    """
    return 0 if value is None else int(value)


async def _held_namespaces(executor: AsyncQueryExecutor, storage_thread_ids: Sequence[str]) -> int:
    """the namespaces of the named threads that ``keep_latest`` leaves whole, read by thread.

    :param executor: the database
    :ptype executor: AsyncQueryExecutor
    :param storage_thread_ids: stored thread ids
    :ptype storage_thread_ids: Sequence[str]
    :return: the namespaces held
    :rtype: int
    """
    [held] = await aggregate_keyed(
        executor,
        "checkpoints",
        aggregates={"held": Count()},
        by={"thread_id": AnyOf(list(storage_thread_ids))},
        where=[Fragment(_HELD_NEWEST, (DELTA_COUNTERS_METADATA_KEY.encode(),))],
    )
    return _number(held["held"])


async def keep_latest_counts(executor: AsyncQueryExecutor, storage_thread_ids: Sequence[str]) -> KeepLatestCounts:
    """what :meth:`ThreeTierCheckpointSaver.aprune` with ``keep_latest`` would remove from the named threads.

    Read by thread, with the guards the prune's deletes carry (one definition each), so a report's "would remove" is
    what the prune removes from an unchanged table.

    :param executor: the database holding the checkpoint tables
    :ptype executor: AsyncQueryExecutor
    :param storage_thread_ids: the stored thread ids to measure
    :ptype storage_thread_ids: Sequence[str]
    :return: the rows and bytes it removes, and the namespaces it holds
    :rtype: KeepLatestCounts
    """
    if not storage_thread_ids:
        return KeepLatestCounts(checkpoint_rows=0, write_rows=0, bytes=0, namespaces_held=0)
    threads = {"thread_id": AnyOf(list(storage_thread_ids))}
    pruned = [Fragment(_PRUNED_ROW, (DELTA_COUNTERS_METADATA_KEY.encode(),))]
    [checkpoints] = await aggregate_keyed(
        executor,
        "checkpoints",
        aggregates={"row_count": Count(), "bytes": Sum(CHECKPOINT_BLOB_BYTES)},
        by=threads,
        where=pruned,
    )
    [writes] = await aggregate_keyed(
        executor,
        "checkpoint_writes",
        aggregates={"row_count": Count(), "bytes": Sum(WRITE_BLOB_BYTES)},
        by=threads,
        where=pruned,
    )
    return KeepLatestCounts(
        checkpoint_rows=_number(checkpoints["row_count"]),
        write_rows=_number(writes["row_count"]),
        bytes=_number(checkpoints["bytes"]) + _number(writes["bytes"]),
        namespaces_held=await _held_namespaces(executor, storage_thread_ids),
    )


class _CountedTags:
    """an executor whose every ``execute`` answer must carry its row count (:func:`_affected_rows`): a keyed delete
    reads a tag naming no count as 0, and a prune never reports a number it did not read."""

    def __init__(self, executor: AsyncQueryExecutor) -> None:
        """wrap ``executor``.

        :param executor: the database
        :ptype executor: AsyncQueryExecutor
        """
        self._executor = executor
        self.binds_native_arrays = getattr(executor, "binds_native_arrays", None)

    async def execute(self, query: str, *args: Any) -> str:
        """run a statement, refusing an answer that carries no row count.

        :param query: SQL text
        :ptype query: str
        :param args: its parameters
        :ptype args: Any
        :return: the status tag
        :rtype: str
        :raises ValueError: when the tag carries no count
        """
        tag = await self._executor.execute(query, *args)
        _affected_rows(tag)
        return tag


def _affected_rows(tag: str) -> int:
    """the row count at the end of an asyncpg-style status tag such as ``"DELETE 3"``.

    :param tag: the status tag :meth:`AsyncQueryExecutor.execute` returned
    :ptype tag: str
    :return: rows the statement affected
    :rtype: int
    :raises ValueError: when the tag carries no count, so a prune never reports a number it did not read
    """
    count = tag.rsplit(" ", 1)[-1]
    if not count.isdigit():
        raise ValueError(f"the executor's status tag {tag!r} carries no row count")
    return int(count)


#: what an unreadable blob's report says, for a serializer that cannot decode or re-encode it
_UNREADABLE_BLOB: Final = (
    "a stored checkpoint blob cannot be anonymized and is left as it is; the erasure is incomplete "
    "for this row until it is repaired or removed"
)


def _unreadable_fields(reported: UnreadableCheckpointBlob) -> dict[str, Any]:
    """the log fields that name an unreadable blob's row.

    :param reported: the blob as reported
    :ptype reported: UnreadableCheckpointBlob
    :return: its location and error type, as log ``extra``
    :rtype: dict[str, Any]
    """
    return {
        "thread_id": reported.thread_id,
        "table": reported.table,
        "column": reported.column,
        "checkpoint_ns": reported.checkpoint_ns,
        "checkpoint_id": reported.checkpoint_id,
        "task_id": reported.task_id,
        "idx": reported.idx,
        "error_type": reported.error_type,
    }


class ThreeTierCheckpointSaver(BaseCheckpointSaver[int]):
    """LangGraph checkpoint saver using three-tier caching.

    L1 and L2 are optional cache layers in front of the L3
    (database) source of truth. reads check L1 -> L2 -> L3,
    promoting hits into warmer tiers. writes always go to L3 first,
    then warm L2 and L1 opportunistically.

    the database tier is reached through the
    :class:`AsyncQueryExecutor` protocol so one implementation
    serves two deployment contexts:

    - trusted services (e.g. the hub) hold a direct
      :class:`asyncpg.Pool` and wrap it in
      :class:`~threetears.langgraph.protocols.AsyncpgPoolAdapter`
      before passing to this saver.
    - sandboxed agents hold a
      :class:`~threetears.core.backends.nats_proxy.NatsProxyL3Backend`,
      which already implements the protocol natively, so they pass
      it straight through.

    **Tenancy.** ``scope`` is REQUIRED and has no default, so building a saver
    forces one of exactly three answers:

    - ``CheckpointScope.for_customer(customer_id)`` -- the customer is folded
      into the stored thread id (:meth:`storage_thread_id`) and therefore into
      every key the saver addresses: the ``thread_id`` bound into L3 statements,
      the L2 bucket key, and the L1 thread key. A saver scoped to one customer
      cannot NAME another customer's row, which is a structural property rather
      than a predicate a later statement can forget. See
      :meth:`storage_thread_id` for why the customer lives in the key rather
      than in a column.
    - ``CheckpointScope.from_config(key="customer_id")`` -- the saver serves
      MANY customers and resolves each call's customer out of
      ``config["configurable"][key]``, folding it into the key exactly as above.
      Fails CLOSED: a missing key, a ``None``, or a non-``UUID`` raises rather
      than degrading to the un-tenanted keyspace.
    - ``CheckpointScope.unscoped(reason="...")`` -- the saver addresses the
      un-tenanted keyspace, deliberately, with the reason recorded and logged.

    The parameter used to be ``customer_id: UUID | None = None``, and the
    DEFAULT was the defect: saying nothing meant "address every customer's
    keyspace", which is what every caller said, so tenancy was a convention
    rather than a gate. Omitting ``scope`` is now a :class:`TypeError` at
    construction.

    **The multi-tenant case, and why ``from_config`` exists.** The first two
    answers both assume ONE customer per saver INSTANCE. A host that serves
    every customer from one process, with one compiled graph and therefore one
    process-lifetime saver built in lifespan startup before any request exists,
    can say neither honestly: it has no single customer to name, and it is not
    un-tenanted -- it has many customers who must not share a keyspace. That
    host is not a corner case; it is the shape metallm already has and the shape
    the survey engine's admin pod is designed to have.

    ``from_config`` keeps the one saver and moves the customer onto the work.
    LangGraph already threads a ``RunnableConfig`` into every checkpoint call
    that reads or writes -- ``aget_tuple``, ``alist``, ``aput``, ``aput_writes``
    -- so the customer travels with the request that knows it, and one saver
    keeps every customer in a distinct keyspace with no per-request construction
    and no re-compilation.

    The two purge methods, :meth:`adelete_thread` and
    :meth:`adelete_customer_threads`, receive no config. They take the customer
    as a keyword-only argument instead, which leaves every existing positional
    call working under the other two scopes, and they REFUSE rather than guess
    when a config-resolved saver is asked to delete without one.

    **Upgrading an existing consumer.** The minimum viable change is one line::

        saver = ThreeTierCheckpointSaver(
            executor=executor,
            scope=CheckpointScope.unscoped(reason="single-tenant deployment"),
        )

    That is a legitimate destination for a genuinely SINGLE-TENANT deployment,
    not a placeholder. An unscoped saver produces byte-identical keys and
    statements to one built before tenancy existed, so it reads the rows that
    already exist and MIGRATES NOTHING.

    It is the wrong destination for a host that serves many customers from one
    process. That host wants ``from_config``, whose per-call resolution costs it
    one dict key rather than a construction-lifetime change -- see the metallm
    worked example below.

    Adopting a real customer later is a data change, not a code change:
    existing rows live under a bare thread id and a scoped saver will not find
    them, so they have to be re-keyed --
    ``UPDATE checkpoints SET thread_id = $customer || '/' || thread_id ...``
    plus the same over ``checkpoint_writes``, and the cached L2 bundles
    invalidated. No such script ships here, and cannot: which customer owns
    which thread lives in the HOST's own tables (a sessions table, a
    conversations table), which this library has never seen. Each consumer
    writes that mapping query itself.

    **Worked example: metallm, the multi-tenant case.** Its migration is
    ``from_config`` and it is two edits, neither of which changes a lifetime or
    a construction site's shape.

    1. At the build site, ``api/src/graph/checkpoint.py:292`` (the
       ``return ThreeTierCheckpointSaver(...)`` inside
       ``build_checkpoint_saver``), pass the scope::

           return ThreeTierCheckpointSaver(
               AsyncpgPoolAdapter(postgres_pool),
               scope=CheckpointScope.from_config(),
               l1_cache=l1_cache,
               l2_cache=l2_cache,
               l2_bucket=BUCKET_CHECKPOINTS,
               flush_callback=flush_callback,
           )

       Nothing about the singleton changes: it is still built once in lifespan
       startup at ``api/src/main.py:906`` and still baked into the compiled graph
       by ``get_graph(checkpointer=checkpointer)`` at ``api/src/main.py:915``.

    2. At the call site, ``api/src/graph/metallm_graph.py:1707`` (the
       ``config: RunnableConfig = {...}`` literal in ``run_conversation``), add
       one key beside the ``thread_id`` already set on line 1709::

           config: RunnableConfig = {
               "configurable": {
                   "thread_id": str(conversation_id),
                   "customer_id": user_id,
                   ...
               },
           }

       ``user_id: UUID`` is a parameter of ``run_conversation`` itself
       (``api/src/graph/metallm_graph.py:925``) and is in scope at that literal,
       so the customer is one dict key away and no plumbing is needed.

    Why ``user_id`` IS the customer here: metallm's tenant model maps
    ``customer_id -> user_id``, one customer per user, stated in
    ``api/src/services/metallm_memory_authorizer.py:449-467``
    (``metallm_memory_namespace_for_user``, whose docstring says "each user is
    their own customer" and whose body returns ``METALLM_AGENT_ID, user_id``).
    So metallm is not a single-tenant deployment that happens to lack a
    customer -- it is a MULTI-TENANT one whose customer is per request, which is
    exactly the case ``from_config`` was added for. Its checkpoints are
    currently isolated only by ``thread_id`` unguessability; after this they are
    isolated by the key itself, at all three tiers.

    The same data caveat as any other adoption applies and is not waived by
    ``from_config``: metallm's EXISTING checkpoint rows live under a bare
    ``thread_id``, and a config-resolved saver will not find them, so a cutover
    either re-keys them (``UPDATE checkpoints SET thread_id = <customer> || '/'
    || thread_id``, the same over ``checkpoint_writes``, L2 bundles invalidated)
    or accepts that in-flight conversations start a fresh checkpoint history.
    The mapping from conversation to user lives in metallm's own tables, so that
    statement is metallm's to write; no script ships here.

    An earlier revision of this docstring recorded metallm as "could not
    determine a customer" and pointed it at ``unscoped``. That is superseded and
    was a limitation of the two-answer API, not of metallm: the customer was
    always in scope at the call site, it just had nowhere to go. ``unscoped`` is
    NOT metallm's path.

    Where the customer is available today, from a reading of each consumer:

    - ``14-eng-ai-bot-agents`` bootstrap (``phases/backend.py``) -- available.
      ``state.customer_id`` is a sibling attribute on the same
      ``BootstrapState`` already in scope, checked non-None earlier in the same
      function. The pod serves one customer for its whole life, so a
      process-lifetime saver can be scoped to it directly.
    - ``14-eng-ai-survey`` (``core/checkpointer_factory.py``) -- available, one
      call away. ``get_platform_identity().customer_id`` is a process-wide
      accessor over the same one-customer-per-pod environment; it is simply not
      wired into the factory yet. Also a process-lifetime saver over a
      single-tenant deployment, so scoping it is safe.
    - ``scriob`` delete-session route (``chat/routes.py``) -- available.
      ``identity.tenant_id`` is a local in the same handler, used two lines
      above the construction. Per-request construction on a multi-tenant
      server, which is the shape a scoped saver fits best.
    - ``scriob`` history read (``chat/turn.py``, ``read_message_history``) --
      NOT in scope, one hop away. The caller holds ``identity.tenant_id``; the
      function takes only a pool and a conversation id, so adopting a customer
      means threading one parameter through one call.
    - ``scriob`` turn build (``chat/turn.py``, ``_build_compiled``) -- NOT in
      scope, two to three hops away. The same ``identity.tenant_id`` is already
      threaded down this chain for summarization wiring, so the path exists.
      ``from_config`` is also open to it, and is the better fit if the compiled
      graph is ever shared across tenants.
    - ``metallm`` (``api/src/graph/checkpoint.py``) -- available, one dict key
      away, via ``from_config``. Multi-tenant per process: see the worked
      example above for the two edits and the line numbers.

    :param executor: async query executor for database operations
    :ptype executor: AsyncQueryExecutor
    :param scope: required tenancy decision -- one customer, a customer per
        call, or an explicit reasoned opt-out
    :ptype scope: CheckpointScope
    :param l1_cache: optional L1 local cache (e.g. SQLite)
    :ptype l1_cache: CheckpointL1Cache | None
    :param l2_cache: optional L2 distributed cache (e.g. NATS KV)
    :ptype l2_cache: CheckpointL2Cache | None
    :param l2_bucket: bucket/namespace for L2 cache keys
    :ptype l2_bucket: str
    :param flush_callback: optional async callback invoked after
        each checkpoint write to drain pending writes; returns the
        count of items flushed
    :ptype flush_callback: FlushCallback | None
    """

    def __init__(
        self,
        executor: AsyncQueryExecutor,
        *,
        scope: CheckpointScope,
        l1_cache: CheckpointL1Cache | None = None,
        l2_cache: CheckpointL2Cache | None = None,
        l2_bucket: str = _DEFAULT_L2_BUCKET,
        flush_callback: FlushCallback | None = None,
    ) -> None:
        """initialize checkpoint saver.

        ``scope`` is keyword-only and has no default. Keyword-only because a
        second positional argument next to ``executor`` is a transposition
        nothing would catch; no default because the default was the defect this
        parameter replaces.

        :param executor: async query executor for database operations
        :ptype executor: AsyncQueryExecutor
        :param scope: required tenancy decision for every key this saver
            addresses
        :ptype scope: CheckpointScope
        :param l1_cache: optional L1 local cache
        :ptype l1_cache: CheckpointL1Cache | None
        :param l2_cache: optional L2 distributed cache
        :ptype l2_cache: CheckpointL2Cache | None
        :param l2_bucket: bucket name for L2 cache keys
        :ptype l2_bucket: str
        :param flush_callback: optional post-write flush callback
        :ptype flush_callback: FlushCallback | None
        :return: nothing
        :rtype: None
        """
        super().__init__()
        self.serde = UUIDSafeSerializer()
        self._exec = executor
        self._l1 = l1_cache
        self._l2 = l2_cache
        self._l2_bucket = l2_bucket
        self._scope = scope
        self._flush_callback = flush_callback
        # two reasons to read a thread from L3 alone, kept apart because they end differently.
        # purge: stored thread ids whose purge deleted L3 but could not clear a cache. an erased
        # thread is never served from cache, so only a purge of it that succeeds lifts this; a
        # write never does (a write cannot clear the namespaces a failed sweep left behind).
        # a frozenset replaced whole: changed only by a purge, never by a read or write
        self._cache_bypassed_threads: frozenset[str] = frozenset()
        # write: L2 keys whose put and then delete both failed, so the key may still hold an older
        # checkpoint. lifted by the next put or delete of that key that lands; bounded by
        # _L2_WRITE_BYPASS_LIMIT, oldest first. Immutable packed chunks replaced whole, merged
        # log-structured, so a change or a check costs O(log keys) and a reader holding it never
        # sees it change.
        self._l2_write_bypassed = _WriteBypass()
        if l2_cache is not None and not isinstance(l2_cache, CheckpointL2RevisionCache):
            # said once per saver, not per read: such a cache is never refilled from an L3 read
            log.info(
                "L2 checkpoint cache cannot fence a refill; a read that misses L1 asks L3 until the next write",
                extra={"l2_bucket": l2_bucket, "l2_cache": type(l2_cache).__name__},
            )

    # ------------------------------------------------------------------
    # Tenancy helpers
    # ------------------------------------------------------------------

    @property
    def scope(self) -> CheckpointScope:
        """the tenancy decision this saver was built with.

        :return: the scope passed at construction
        :rtype: CheckpointScope
        """
        return self._scope

    @property
    def l2_write_bypass(self) -> tuple[str, ...]:
        """the L2 keys this saver reads from L3 alone after their write and delete both failed, oldest first.

        Built on each call from the immutable bypass (O(keys)): for status and tests, not a hot path.

        :return: the bypassed L2 keys' texts
        :rtype: tuple[str, ...]
        """
        return self._l2_write_bypassed.keys()

    def customer_for_config(self, config: Mapping[str, Any] | None) -> UUID | None:
        """the customer a config-bearing call addresses, per this saver's scope.

        Every read and write path calls this once and threads the result down to
        the key builders, so the three scope answers differ in one place rather
        than at every call site. A ``for_customer`` saver returns its own
        customer and never consults the config; an ``unscoped`` one returns
        ``None``; a ``from_config`` one reads the config and RAISES rather than
        degrading when the customer is missing, ``None``, or not a
        :class:`~uuid.UUID`.

        :param config: the call's runnable config, or None
        :ptype config: Mapping[str, Any] | None
        :return: the customer this call addresses, or None when the scope names
            none
        :rtype: UUID | None
        :raises TypeError: when a config-resolved scope finds a non-UUID value
        :raises ValueError: when a config-resolved scope finds no usable value
        """
        return self._scope.customer_for_config(config)

    def _customer_prefix(self, customer: UUID | None) -> str | None:
        """render a resolved customer as the key prefix, or None for no customer.

        The single place a customer UUID becomes text, so the border is one line
        rather than one per statement.

        :param customer: the customer this call addresses, or None
        :ptype customer: UUID | None
        :return: the prefix including its separator, or None
        :rtype: str | None
        """
        if customer is None:
            return None
        return f"{customer}{_CUSTOMER_SEPARATOR}"  # convert at border: storage key text

    def storage_thread_id(self, thread_id: str, *, customer: UUID | None = None) -> str:
        """map a caller's thread id to the one this saver stores it under.

        Returns ``thread_id`` unchanged when the call names no customer, and
        ``"<customer_id>/<thread_id>"`` when it names one.

        ``customer`` reconciles against the saver's scope through
        :meth:`~threetears.langgraph.checkpoint_scope.CheckpointScope.customer_for_operation`,
        so omitting it means "use the answer the scope already holds". Under
        :meth:`~threetears.langgraph.checkpoint_scope.CheckpointScope.for_customer`
        and
        :meth:`~threetears.langgraph.checkpoint_scope.CheckpointScope.unscoped`
        there IS such an answer and every existing call keeps working unchanged.
        Under
        :meth:`~threetears.langgraph.checkpoint_scope.CheckpointScope.from_config`
        there is not, so omitting it RAISES.

        That last refusal is the backstop that makes the multi-tenant scope
        structural rather than a checklist: this is the only key builder in the
        class, so a path added later that forgets to resolve its customer cannot
        produce an un-tenanted key -- it fails instead.

        **Why the customer lives in the key rather than in a column.** The
        checkpoint tables are keyed ``(thread_id, checkpoint_ns,
        checkpoint_id)``. A ``customer_id`` column only makes a row unique
        THROUGH its customer if it joins that primary key, and altering the key
        of a table that holds live rows in several deployments is a different
        and much larger change than this one. Folding the customer into the
        leading key column buys the same uniqueness with no DDL at all: two
        customers using the same caller-chosen thread id occupy two rows, not
        one. It also reaches tiers a column cannot -- the L2 bucket and the L1
        cache are key-value stores with no columns to filter on, and tenanting
        L3 while leaving the KV bucket shared would be the leak this exists to
        close.

        It also works over both deployment transports unchanged. The proxied
        route cannot carry a customer: ``customer_scope`` exists only on the L3
        backend's READ methods, not on ``execute``, and the hub broker consults
        it only for its ``system.platform.rbac`` SELECT carve-out. A key scheme
        needs nothing from the transport.

        **What this is and is not.** It is defence in depth and a purge handle,
        not an authorization system. A host still decides which customer a
        request belongs to and builds the saver accordingly; what this adds is
        that a saver built for the wrong customer reads nothing rather than
        reading someone else's conversation. What the required ``scope``
        parameter adds on top is that the decision cannot be skipped -- a
        deployment addressing the un-tenanted keyspace did so on purpose and
        said why.

        The scheme fails CLOSED, which is the reason it beats a column: a bare
        thread id under a scoped saver matches nothing, whereas a statement that
        forgot a ``customer_id`` predicate would return every customer's rows.

        :param thread_id: conversation/thread identifier as the caller knows it
        :ptype thread_id: str
        :param customer: the customer this call addresses; omit to use the
            scope's own answer, which a config-resolved scope does not have
        :ptype customer: UUID | None
        :return: the identifier this saver reads and writes under
        :rtype: str
        :raises TypeError: when customer is neither None nor a UUID
        :raises ValueError: when the customer cannot be reconciled with the
            scope, or when the customer prefix would push the composite past the
            width of the ``thread_id`` column
        """
        prefix = self._customer_prefix(
            self._scope.customer_for_operation(customer, operation="storage_thread_id"),
        )
        if prefix is None:
            return thread_id
        composite = f"{prefix}{thread_id}"
        if len(composite) > _MAX_THREAD_ID_LENGTH:
            raise ValueError(
                f"customer-scoped thread id is {len(composite)} characters, over the "
                f"{_MAX_THREAD_ID_LENGTH}-character thread_id column: the customer prefix costs "
                f"{len(prefix)}, leaving {_MAX_THREAD_ID_LENGTH - len(prefix)} "
                f"for a thread id of {len(thread_id)}",
            )
        return composite

    # ------------------------------------------------------------------
    # L1 helpers
    # ------------------------------------------------------------------

    async def l1_get(self, thread_id: str, checkpoint_ns: str, *, customer: UUID | None = None) -> bytes | None:
        """read from L1 cache, returning None on a miss.

        :param thread_id: conversation/thread identifier
        :ptype thread_id: str
        :param checkpoint_ns: checkpoint namespace
        :ptype checkpoint_ns: str
        :param customer: the customer this call addresses; omit to use the
            scope's own answer
        :ptype customer: UUID | None
        :return: cached blob, or None when nothing is cached (or no L1 is wired)
        :rtype: bytes | None
        :raises CheckpointCacheError: when the L1 read itself failed -- a failure is not a miss
        """
        result: bytes | None = None
        if self._l1 is not None:
            # scoped OUTSIDE the guard: an over-long composite, or a missing
            # customer under a config-resolved scope, is a caller error that
            # fails identically every time, and reporting it as an L1 fault would
            # degrade it into a warning the caller never acts on -- which for the
            # missing customer would leave the un-tenanted key being read.
            storage_thread_id = self.storage_thread_id(thread_id, customer=customer)
            try:
                result = await self._l1.get(storage_thread_id, checkpoint_ns)
            except Exception as exc:
                raise CheckpointCacheError(f"L1 checkpoint read failed: {type(exc).__name__}: {exc}") from exc
        return result

    async def l1_put(self, thread_id: str, checkpoint_ns: str, data: bytes, *, customer: UUID | None = None) -> None:
        """write to L1 cache, swallowing errors.

        :param thread_id: conversation/thread identifier
        :ptype thread_id: str
        :param checkpoint_ns: checkpoint namespace
        :ptype checkpoint_ns: str
        :param data: serialized cache blob
        :ptype data: bytes
        :param customer: the customer this call addresses; omit to use the
            scope's own answer
        :ptype customer: UUID | None
        :return: nothing
        :rtype: None
        """
        if self._l1 is None:
            return
        storage_thread_id = self.storage_thread_id(thread_id, customer=customer)
        try:
            await self._l1.put(storage_thread_id, checkpoint_ns, data)
        except Exception as exc:
            contain(exc, log=log, what="L1 checkpoint write failed")

    async def l1_delete(self, thread_id: str, *, customer: UUID | None = None) -> None:
        """delete a thread's L1 entry.

        :param thread_id: conversation/thread identifier
        :ptype thread_id: str
        :param customer: the customer this call addresses; omit to use the
            scope's own answer
        :ptype customer: UUID | None
        :return: nothing
        :rtype: None
        :raises CheckpointCacheError: when the L1 delete failed -- the entry may still be cached
        """
        if self._l1 is None:
            return
        storage_thread_id = self.storage_thread_id(thread_id, customer=customer)
        try:
            await self._l1.delete(storage_thread_id)
        except Exception as exc:
            raise CheckpointCacheError(f"L1 checkpoint delete failed ({type(exc).__name__})") from exc

    # ------------------------------------------------------------------
    # L2 helpers
    # ------------------------------------------------------------------

    def l2_key(self, thread_id: str, checkpoint_ns: str, *, customer: UUID | None = None) -> str:
        """build L2 cache key from thread and namespace.

        Built on :meth:`storage_thread_id`, so a key carries the call's customer
        and two customers sharing one bucket cannot read each other's bundles
        even when they chose the same thread id. Under a config-resolved scope
        that bucket is shared by construction -- one saver, one bucket, every
        customer -- which is exactly why the key rather than the bucket carries
        the customer.

        :param thread_id: conversation/thread identifier as the caller knows it
        :ptype thread_id: str
        :param checkpoint_ns: checkpoint namespace
        :ptype checkpoint_ns: str
        :param customer: the customer this call addresses; omit to use the
            scope's own answer
        :ptype customer: UUID | None
        :return: composite cache key
        :rtype: str
        """
        storage_thread_id = self.storage_thread_id(thread_id, customer=customer)
        if checkpoint_ns == "":
            result = storage_thread_id
        else:
            result = f"{storage_thread_id}.{checkpoint_ns}"
        return result

    async def l2_get(self, thread_id: str, checkpoint_ns: str, *, customer: UUID | None = None) -> bytes | None:
        """read from L2 cache, returning None on a miss.

        :param thread_id: conversation/thread identifier
        :ptype thread_id: str
        :param checkpoint_ns: checkpoint namespace
        :ptype checkpoint_ns: str
        :param customer: the customer this call addresses; omit to use the
            scope's own answer
        :ptype customer: UUID | None
        :return: cached blob, or None when nothing is cached (or no L2 is wired)
        :rtype: bytes | None
        :raises CheckpointCacheError: when the L2 read itself failed -- a failure is not a miss
        """
        result: bytes | None = None
        if self._l2 is not None:
            # scoped OUTSIDE the guard, for the reason given in :meth:`l1_get`
            key = self.l2_key(thread_id, checkpoint_ns, customer=customer)
            try:
                result = await self._l2.get(self._l2_bucket, key)
            except Exception as exc:
                raise CheckpointCacheError(f"L2 checkpoint read failed: {type(exc).__name__}: {exc}") from exc
        return result

    async def l2_put(self, thread_id: str, checkpoint_ns: str, data: bytes, *, customer: UUID | None = None) -> None:
        """write to L2 cache; a blob that cannot be cached leaves no entry rather than an old one.

        The key is per thread and namespace, not per checkpoint, so a put that does
        not land leaves the PREVIOUS checkpoint under it -- and every worker whose
        L1 misses is served that older state from L2 and never reaches L3. So:

        - a blob over the cache's :attr:`CheckpointL2ValueLimit.max_value_bytes` is
          not put; the key is deleted instead, with one WARNING naming both sizes;
        - any other put failure is contained and the key is deleted too;
        - only when that delete also fails is the key put on this saver's write
          bypass, so that thread and namespace read from L3 alone until a later put
          or delete of the key lands (at most 4096 keys,
          oldest dropped first). Other processes are not reached by it; for them the
          delete was the fix.

        Nothing here raises: the L3 row was written first and is the answer of record.

        :param thread_id: conversation/thread identifier
        :ptype thread_id: str
        :param checkpoint_ns: checkpoint namespace
        :ptype checkpoint_ns: str
        :param data: serialized cache blob
        :ptype data: bytes
        :param customer: the customer this call addresses; omit to use the
            scope's own answer
        :ptype customer: UUID | None
        :return: nothing
        :rtype: None
        """
        if self._l2 is None:
            return
        key = self.l2_key(thread_id, checkpoint_ns, customer=customer)
        limit = self._l2.max_value_bytes if isinstance(self._l2, CheckpointL2ValueLimit) else None
        if limit is not None and len(data) > limit:
            log.warning(
                "L2 checkpoint blob is over the cache's value limit; deleting the cached entry so readers use L3",
                extra={
                    "l2_bucket": self._l2_bucket,
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "size_bytes": len(data),
                    "max_value_bytes": limit,
                },
            )
        else:
            try:
                await self._l2.put(self._l2_bucket, key, data)
            except Exception as exc:
                contain(exc, log=log, what="L2 checkpoint write failed; deleting the cached entry so readers use L3")
            else:
                # the key now holds the newest checkpoint
                self._l2_write_bypassed = self._l2_write_bypassed.without(key)
                return
        try:
            await self.l2_delete(thread_id, checkpoint_ns, customer=customer)
        except CheckpointCacheError as exc:
            contain(
                exc,
                log=log,
                what="L2 checkpoint entry could not be deleted after a failed write; this saver reads it from L3",
            )
            self._bypass_l2_key(key)

    def _bypass_l2_key(self, key: str) -> None:
        """keep ``key`` off this saver's caches until a put or delete of it lands, within the bound.

        :param key: the L2 key whose write and delete both failed
        :ptype key: str
        :return: nothing
        :rtype: None
        """
        # a key already bypassed moves to the newest end, held once
        self._l2_write_bypassed, gone = self._l2_write_bypassed.with_newest(key, _L2_WRITE_BYPASS_LIMIT)
        for dropped in gone:
            log.warning(
                "L2 write bypass is full; the oldest key returns to the caches and may meet an older checkpoint",
                extra={"l2_bucket": self._l2_bucket, "l2_key": dropped, "limit": _L2_WRITE_BYPASS_LIMIT},
            )

    async def l2_delete(self, thread_id: str, checkpoint_ns: str, *, customer: UUID | None = None) -> None:
        """delete one thread+namespace L2 entry.

        Takes ``checkpoint_ns`` because L2 is keyed on it and the protocol offers
        only exact-key deletes -- no prefix sweep, no listing. This used to
        hardcode ``""`` and so cleared only the root-namespace key, which meant a
        caller invalidating a namespaced thread silently left the stale bundle in
        place. The parameter makes the caller name the key it wrote, and turns
        "every namespace" from a thing the signature implied into a thing a caller
        has to loop for.

        :param thread_id: conversation/thread identifier
        :ptype thread_id: str
        :param checkpoint_ns: checkpoint namespace whose entry to drop
        :ptype checkpoint_ns: str
        :param customer: the customer this call addresses; omit to use the
            scope's own answer
        :ptype customer: UUID | None
        :return: nothing
        :rtype: None
        :raises CheckpointCacheError: when the L2 delete failed -- the entry may still be cached
        """
        if self._l2 is None:
            return
        key = self.l2_key(thread_id, checkpoint_ns, customer=customer)
        try:
            await self._l2.delete(self._l2_bucket, key)
        except Exception as exc:
            raise CheckpointCacheError(f"L2 checkpoint delete failed ({type(exc).__name__})") from exc
        # the key holds nothing now, so nothing older can be read from it
        self._l2_write_bypassed = self._l2_write_bypassed.without(key)

    async def l2_delete_prefix(self, prefix: str) -> bool:
        """sweep every L2 key under ``prefix``, reporting whether it happened.

        :meth:`l2_delete` is exact-key because :class:`CheckpointL2Cache` offers
        nothing else, which is why a purge could clear a thread's root-namespace
        bundle and leave every ``thread.checkpoint_ns`` bundle cached. A cache
        that also satisfies :class:`CheckpointL2PrefixCache` closes that; one
        that does not is not an error, so the caller learns which happened from
        the return value and can say so rather than purging silently and
        incompletely.

        A sweep that FAILS is not a cache that cannot sweep, so it does not
        answer ``False``: it raises. The purges that call this finish their
        other tiers first and then raise it, so a purge whose L3 half already
        committed is not cut short by a cache timeout, and still tells its
        caller that cached bundles may have survived it.

        :param prefix: key prefix to sweep, including any separator
        :ptype prefix: str
        :return: True when a prefix-capable cache completed the sweep, False when
            the wired cache has no prefix sweep
        :rtype: bool
        :raises CheckpointCacheError: when a prefix-capable cache's sweep failed
        """
        if not isinstance(self._l2, CheckpointL2PrefixCache):
            return False
        try:
            await self._l2.delete_prefix(self._l2_bucket, prefix)
        except Exception as exc:
            raise CheckpointCacheError(
                f"L2 checkpoint prefix sweep of {prefix!r} failed: {type(exc).__name__}: {exc}"
            ) from exc
        return True

    # ------------------------------------------------------------------
    # Serialization helpers
    # ------------------------------------------------------------------

    def serialize_checkpoint_tuple(
        self,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        parent_checkpoint_id: str | None,
        pending_writes: list[tuple[str, str, Any]] | None,
    ) -> bytes:
        """serialize full checkpoint tuple for cache storage (L1/L2).

        public extension point for subclasses that customize
        checkpoint envelope serialization. override in tandem with
        :meth:`deserialize_checkpoint_tuple` to change the on-wire
        cache format; the base implementation prepends the serde
        type tag so the matching deserializer can recover the
        encoded payload without ambiguity.

        :param checkpoint: checkpoint state
        :ptype checkpoint: Checkpoint
        :param metadata: checkpoint metadata
        :ptype metadata: CheckpointMetadata
        :param parent_checkpoint_id: parent checkpoint id or None
        :ptype parent_checkpoint_id: str | None
        :param pending_writes: optional pending-writes list
        :ptype pending_writes: list[tuple[str, str, Any]] | None
        :return: encoded cache blob
        :rtype: bytes
        """
        bundle = {
            "checkpoint": checkpoint,
            "metadata": metadata,
            "parent_checkpoint_id": parent_checkpoint_id,
            "pending_writes": pending_writes,
        }
        _type, blob = self.serde.dumps_typed(bundle)
        type_bytes = _type.encode("utf-8")
        return len(type_bytes).to_bytes(4, "big") + type_bytes + blob

    def deserialize_checkpoint_tuple(self, data: bytes) -> dict[str, Any]:
        """deserialize checkpoint tuple from cache blob.

        public extension point for subclasses that customize
        checkpoint envelope serialization. must round-trip with
        :meth:`serialize_checkpoint_tuple`; the base implementation
        reads the serde type tag prepended by the matching serializer
        and hands the remainder to the serde's typed loader.

        :param data: cache blob produced by
            :meth:`serialize_checkpoint_tuple`
        :ptype data: bytes
        :return: decoded bundle dict
        :rtype: dict[str, Any]
        """
        type_len = int.from_bytes(data[:4], "big")
        type_str = data[4 : 4 + type_len].decode("utf-8")
        blob = data[4 + type_len :]
        result: dict[str, Any] = self.serde.loads_typed((type_str, blob))
        return result

    def _bundle_to_tuple(
        self,
        thread_id: str,
        checkpoint_ns: str,
        bundle: dict[str, Any],
    ) -> CheckpointTuple:
        """convert a deserialized cache bundle back to CheckpointTuple.

        :param thread_id: conversation/thread identifier
        :ptype thread_id: str
        :param checkpoint_ns: checkpoint namespace
        :ptype checkpoint_ns: str
        :param bundle: bundle from
            :meth:`deserialize_checkpoint_tuple`
        :ptype bundle: dict[str, Any]
        :return: reconstituted checkpoint tuple
        :rtype: CheckpointTuple
        """
        checkpoint = bundle["checkpoint"]
        metadata = bundle["metadata"]
        parent_checkpoint_id = bundle.get("parent_checkpoint_id")
        pending_writes = bundle.get("pending_writes")

        cp_id = checkpoint.get("id", "")

        result_config: RunnableConfig = {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": cp_id,
            },
        }
        parent_config: RunnableConfig | None = (
            {
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": parent_checkpoint_id,
                },
            }
            if parent_checkpoint_id
            else None
        )

        return CheckpointTuple(
            config=result_config,
            checkpoint=checkpoint,
            metadata=metadata,
            parent_config=parent_config,
            pending_writes=pending_writes,
        )

    # ------------------------------------------------------------------
    # Async interface -- required by LangGraph
    # ------------------------------------------------------------------

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        """fetch latest or specific checkpoint: L1 -> L2 -> L3.

        :param config: runnable config with ``thread_id`` in
            ``configurable``
        :ptype config: RunnableConfig
        :return: checkpoint tuple or None when nothing is stored
        :rtype: CheckpointTuple | None
        :raises TypeError: when a config-resolved scope finds a non-UUID customer
        :raises ValueError: when a config-resolved scope finds no usable customer
        """
        # resolved FIRST, before any tier is touched: under a config-resolved
        # scope a missing customer must refuse rather than read, and a refusal
        # that lands after a read has already returned another customer's row is
        # no refusal at all.
        customer = self.customer_for_config(config)
        thread_id: str = config["configurable"]["thread_id"]
        checkpoint_ns: str = config["configurable"].get("checkpoint_ns", "")
        checkpoint_id = get_checkpoint_id(config)

        # a thread whose purge could not clear a cache is read from L3 alone: what the cache
        # still holds is the erased thread
        l2_key = self.l2_key(thread_id, checkpoint_ns, customer=customer)
        bypassed = self.storage_thread_id(thread_id, customer=customer) in self._cache_bypassed_threads or (
            self._l2_write_bypassed.holds(l2_key)
        )
        # the L2 key's revision as read BEFORE the L3 query; the refill after that query lands
        # only if the key is unchanged since (:meth:`_refill_l2`). None: no refill.
        l2_revision: int | None = None
        if checkpoint_id is None and not bypassed:
            # --- L1 attempt ---
            cached = await self._l1_or_recorded_miss(thread_id, checkpoint_ns, customer)
            if cached is not None:
                try:
                    bundle = self.deserialize_checkpoint_tuple(cached)
                    return self._bundle_to_tuple(thread_id, checkpoint_ns, bundle)
                except Exception as exc:
                    contain(exc, log=log, what="L1 checkpoint deserialization failed, falling through")

            # --- L2 attempt ---
            cached, l2_revision = await self._l2_read_with_revision(thread_id, checkpoint_ns, customer)
            if cached is not None:
                try:
                    bundle = self.deserialize_checkpoint_tuple(cached)
                    tup = self._bundle_to_tuple(thread_id, checkpoint_ns, bundle)
                    await self.l1_put(thread_id, checkpoint_ns, cached, customer=customer)
                    return tup
                except Exception as exc:
                    contain(exc, log=log, what="L2 checkpoint deserialization failed, falling through")

        # --- L3 (executor-backed) ---
        # the durable store is the answer of record, so its failure is not contained: a cache
        # that failed above and an L3 that fails here leave nothing to answer with.
        return await self._l3_get_tuple(
            thread_id, checkpoint_ns, checkpoint_id, customer=customer, l2_revision=l2_revision
        )

    async def _l1_or_recorded_miss(self, thread_id: str, checkpoint_ns: str, customer: UUID | None) -> bytes | None:
        """:meth:`l1_get` for :meth:`aget_tuple`, a failure recorded as a miss caused by an error.

        a cache tier is only ever a copy of L3, so a read that failed falls through to the tiers
        below rather than failing the turn. it is not a plain miss, though: it is contained --
        logged with its traceback and counted on ``contained_errors_total`` against THIS site,
        one per tier -- so an L1 that is down shows as down, not as a cold cache.

        :param thread_id: conversation/thread identifier
        :ptype thread_id: str
        :param checkpoint_ns: checkpoint namespace
        :ptype checkpoint_ns: str
        :param customer: the customer this call addresses, already resolved
        :ptype customer: UUID | None
        :return: the cached blob, or None on a miss or a recorded failed read
        :rtype: bytes | None
        """
        try:
            return await self.l1_get(thread_id, checkpoint_ns, customer=customer)
        except CheckpointCacheError as exc:
            contain(exc, log=log, what="L1 checkpoint read failed; reading the next tier", extra={"miss": "error"})
            return None

    async def _l2_or_recorded_miss(self, thread_id: str, checkpoint_ns: str, customer: UUID | None) -> bytes | None:
        """:meth:`l2_get` for :meth:`aget_tuple`, a failure recorded as a miss caused by an error.

        the L2 counterpart of :meth:`_l1_or_recorded_miss`, a site of its own so the two tiers
        count apart on ``contained_errors_total``.

        :param thread_id: conversation/thread identifier
        :ptype thread_id: str
        :param checkpoint_ns: checkpoint namespace
        :ptype checkpoint_ns: str
        :param customer: the customer this call addresses, already resolved
        :ptype customer: UUID | None
        :return: the cached blob, or None on a miss or a recorded failed read
        :rtype: bytes | None
        """
        try:
            return await self.l2_get(thread_id, checkpoint_ns, customer=customer)
        except CheckpointCacheError as exc:
            contain(exc, log=log, what="L2 checkpoint read failed; reading the durable store", extra={"miss": "error"})
            return None

    async def _l2_read_with_revision(
        self, thread_id: str, checkpoint_ns: str, customer: UUID | None
    ) -> tuple[bytes | None, int | None]:
        """read L2 for :meth:`aget_tuple`, with the key's revision when the cache can fence a refill.

        A cache satisfying :class:`CheckpointL2RevisionCache` answers with the key's latest
        revision, which a refill after the L3 read is written at. Any other cache answers with
        ``None`` for the revision, and is not refilled from the read. A failed read is contained
        as :meth:`_l2_or_recorded_miss` contains it, and also refills nothing.

        :param thread_id: conversation/thread identifier
        :ptype thread_id: str
        :param checkpoint_ns: checkpoint namespace
        :ptype checkpoint_ns: str
        :param customer: the customer this call addresses, already resolved
        :ptype customer: UUID | None
        :return: the cached blob or None, and the key's revision or None
        :rtype: tuple[bytes | None, int | None]
        """
        if not isinstance(self._l2, CheckpointL2RevisionCache):
            return await self._l2_or_recorded_miss(thread_id, checkpoint_ns, customer), None
        key = self.l2_key(thread_id, checkpoint_ns, customer=customer)
        try:
            try:
                return await self._l2.get_latest(self._l2_bucket, key)
            except Exception as exc:
                raise CheckpointCacheError(f"L2 checkpoint read failed: {type(exc).__name__}: {exc}") from exc
        except CheckpointCacheError as exc:
            contain(exc, log=log, what="L2 checkpoint read failed; reading the durable store", extra={"miss": "error"})
            return None, None

    async def _refill_l2(
        self, thread_id: str, checkpoint_ns: str, data: bytes, revision: int | None, *, customer: UUID | None
    ) -> bool:
        """put a checkpoint read from L3 into L2 only if nothing has happened to the key since it was read.

        The read is only as new as the moment its query ran. A writer whose newer checkpoint
        reached L2 after that moment would be overwritten by an unconditional put, and every
        worker whose L1 misses would then be served the older state. So the refill is written at
        ``revision`` -- the key's latest revision, a deletion included, read BEFORE the query --
        and any write or deletion since refuses it. With no revision (a cache without
        :class:`CheckpointL2RevisionCache`, a failed read, a bypassed thread) nothing is written:
        only :meth:`aput` fills the key.

        Unlike :meth:`l2_put` this never deletes the key: whatever is there may be newer than
        what the read found. An oversized blob or a failed write simply writes nothing.

        :param thread_id: conversation/thread identifier
        :ptype thread_id: str
        :param checkpoint_ns: checkpoint namespace
        :ptype checkpoint_ns: str
        :param data: serialized cache blob of the checkpoint read
        :ptype data: bytes
        :param revision: the key's revision as read before the L3 query, or None
        :ptype revision: int | None
        :param customer: the customer this call addresses, already resolved
        :ptype customer: UUID | None
        :return: False when the key changed since the read, so a newer checkpoint stands and the
            caller must not cache the one it read; True otherwise
        :rtype: bool
        """
        if revision is None or not isinstance(self._l2, CheckpointL2RevisionCache):
            return True
        limit = self._l2.max_value_bytes if isinstance(self._l2, CheckpointL2ValueLimit) else None
        if limit is not None and len(data) > limit:
            return True
        key = self.l2_key(thread_id, checkpoint_ns, customer=customer)
        try:
            landed = await self._l2.update(self._l2_bucket, key, data, revision)
        except Exception as exc:
            contain(exc, log=log, what="L2 checkpoint refill after an L3 read failed; the next read asks L3 again")
            return True
        if landed is None:
            log.debug(
                "L2 checkpoint refill lost to a write made since the read; the newer checkpoint stands",
                extra={"l2_bucket": self._l2_bucket, "thread_id": thread_id, "checkpoint_ns": checkpoint_ns},
            )
            return False
        return True

    async def _l3_get_tuple(
        self,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str | None,
        *,
        customer: UUID | None,
        l2_revision: int | None = None,
    ) -> CheckpointTuple | None:
        """load checkpoint from the executor (L3 tier).

        :param thread_id: conversation/thread identifier
        :ptype thread_id: str
        :param checkpoint_ns: checkpoint namespace
        :ptype checkpoint_ns: str
        :param checkpoint_id: specific checkpoint id or None for
            latest
        :ptype checkpoint_id: str | None
        :param customer: the customer this call addresses, already resolved by
            the caller
        :ptype customer: UUID | None
        :param l2_revision: the L2 key's revision as read before this query, which a refill is
            fenced on; None refills nothing in L2
        :ptype l2_revision: int | None
        :return: checkpoint tuple or None
        :rtype: CheckpointTuple | None
        """
        # the statements address the customer-scoped keyspace; every config
        # built below reports the caller's own thread id, because LangGraph
        # feeds a returned config straight back into the next call and a leaked
        # prefix would be scoped a second time.
        storage_thread_id = self.storage_thread_id(thread_id, customer=customer)

        if checkpoint_id:
            row = await read_row(
                self._exec,
                "checkpoints",
                by={"thread_id": storage_thread_id, "checkpoint_ns": checkpoint_ns, "checkpoint_id": checkpoint_id},
                columns=("checkpoint_id", "parent_checkpoint_id", "type", "checkpoint", "metadata_"),
                records=True,
            )
        else:
            # the thread's newest checkpoint: the first page of one, newest first by the key
            latest = await keyset_page(
                self._exec,
                "checkpoints",
                columns=("checkpoint_id", "parent_checkpoint_id", "type", "checkpoint", "metadata_"),
                by={"thread_id": storage_thread_id, "checkpoint_ns": checkpoint_ns},
                order=_NEWEST_FIRST,
                limit=1,
            )
            row = latest.rows[0] if latest.rows else None

        if row is None:
            return None

        cp_id = row["checkpoint_id"]
        parent_id = row["parent_checkpoint_id"]
        cp_type = row["type"]
        cp_blob = bytes(row["checkpoint"])
        md_blob = bytes(row["metadata_"])

        checkpoint: Checkpoint = self.serde.loads_typed((cp_type or "msgpack", cp_blob))
        metadata: CheckpointMetadata = cast(
            CheckpointMetadata,
            (self.serde.loads_typed((cp_type or "msgpack", md_blob)) if md_blob and md_blob != b"\x00" else {}),
        )

        # the checkpoint's writes by its key, in their idx order as the statement ordered them (ties between tasks in
        # the order read)
        write_rows = await read_by(
            self._exec,
            "checkpoint_writes",
            by={"thread_id": storage_thread_id, "checkpoint_ns": checkpoint_ns, "checkpoint_id": cp_id},
            columns=("task_id", "idx", "channel", "type", "blob"),
            records=True,
        )
        pending_writes: list[tuple[str, str, Any]] = []
        for wr in sorted(write_rows, key=itemgetter("idx")):
            pending_writes.append(
                (
                    wr["task_id"],
                    wr["channel"],
                    self.serde.loads_typed(
                        (wr["type"] or "msgpack", bytes(wr["blob"])),
                    ),
                ),
            )

        result_config: RunnableConfig = {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": cp_id,
            },
        }
        parent_config: RunnableConfig | None = (
            {
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": parent_id,
                },
            }
            if parent_id
            else None
        )

        tup = CheckpointTuple(
            config=result_config,
            checkpoint=checkpoint,
            metadata=metadata,
            parent_config=parent_config,
            pending_writes=pending_writes,
        )

        # Warm L1 and L2 -- only from a read of the LATEST checkpoint. The cache keys are per
        # thread and namespace and are read as "latest", so warming them from a read pinned to an
        # older checkpoint_id would serve that older state to every later unpinned read. The test is
        # the one that chose the statement above, so "warmed" and "read the latest" cannot disagree.
        # L2 is refilled only if no write reached it since the revision read before the query; a
        # refill that lost says a newer checkpoint exists, so L1 is not given this one either.
        if not checkpoint_id:
            try:
                cache_blob = self.serialize_checkpoint_tuple(
                    checkpoint,
                    metadata,
                    parent_id,
                    pending_writes,
                )
                if await self._refill_l2(thread_id, checkpoint_ns, cache_blob, l2_revision, customer=customer):
                    await self.l1_put(thread_id, checkpoint_ns, cache_blob, customer=customer)
            except Exception as exc:
                contain(exc, log=log, what="Failed to warm caches after L3 read")

        return tup

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        """list checkpoints via executor.

        :param config: runnable config with ``thread_id``
        :ptype config: RunnableConfig | None
        :param filter: optional metadata filter
        :ptype filter: dict[str, Any] | None
        :param before: only return checkpoints before this config
        :ptype before: RunnableConfig | None
        :param limit: max number of checkpoints to return
        :ptype limit: int | None
        :return: async iterator of checkpoint tuples
        :rtype: AsyncIterator[CheckpointTuple]
        :raises TypeError: when a config-resolved scope finds a non-UUID customer
        :raises ValueError: when a config-resolved scope finds no usable customer
        """
        if config is None:
            return

        customer = self.customer_for_config(config)
        thread_id: str = config["configurable"]["thread_id"]
        checkpoint_ns: str = config["configurable"].get("checkpoint_ns", "")

        # the thread's checkpoints by its key, newest first: a page of ``limit``, or every one page by page
        storage_thread_id = self.storage_thread_id(thread_id, customer=customer)
        where = (
            [Fragment('t."checkpoint_id" < $1', (before_id,))]
            if before and (before_id := get_checkpoint_id(before))
            else []
        )
        columns = ("checkpoint_id", "parent_checkpoint_id", "type", "checkpoint", "metadata_")
        rows: list[dict[str, Any]]
        if limit is None:
            rows = await keyset_rows(
                self._exec,
                "checkpoints",
                columns=columns,
                by={"thread_id": storage_thread_id, "checkpoint_ns": checkpoint_ns},
                order=_NEWEST_FIRST,
                where=where,
            )
        elif limit < 1:
            rows = []
        else:
            page = await keyset_page(
                self._exec,
                "checkpoints",
                columns=columns,
                by={"thread_id": storage_thread_id, "checkpoint_ns": checkpoint_ns},
                order=_NEWEST_FIRST,
                limit=limit,
                where=where,
            )
            rows = page.rows

        for row in rows:
            cp_id = row["checkpoint_id"]
            parent_id = row["parent_checkpoint_id"]
            cp_type = row["type"]
            cp_blob = bytes(row["checkpoint"])
            md_blob = bytes(row["metadata_"])

            checkpoint: Checkpoint = self.serde.loads_typed(
                (cp_type or "msgpack", cp_blob),
            )
            metadata: CheckpointMetadata = cast(
                CheckpointMetadata,
                (self.serde.loads_typed((cp_type or "msgpack", md_blob)) if md_blob and md_blob != b"\x00" else {}),
            )

            if filter and not all(metadata.get(k) == v for k, v in filter.items()):
                continue

            result_config: RunnableConfig = {
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": cp_id,
                },
            }
            parent_config: RunnableConfig | None = (
                {
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": checkpoint_ns,
                        "checkpoint_id": parent_id,
                    },
                }
                if parent_id
                else None
            )

            yield CheckpointTuple(
                config=result_config,
                checkpoint=checkpoint,
                metadata=metadata,
                parent_config=parent_config,
                pending_writes=None,
            )

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        """store a checkpoint: write to L3, warm L2 and L1, flush.

        :param config: runnable config with ``thread_id``
        :ptype config: RunnableConfig
        :param checkpoint: checkpoint state to store
        :ptype checkpoint: Checkpoint
        :param metadata: checkpoint metadata
        :ptype metadata: CheckpointMetadata
        :param new_versions: channel version updates
        :ptype new_versions: ChannelVersions
        :return: config with ``checkpoint_id`` set
        :rtype: RunnableConfig
        :raises TypeError: when a config-resolved scope finds a non-UUID customer
        :raises ValueError: when a config-resolved scope finds no usable customer
        """
        # resolved before anything is serialized or written, so a call that
        # names no customer under a config-resolved scope writes nothing at all
        # rather than landing a row in the un-tenanted keyspace.
        customer = self.customer_for_config(config)
        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        parent_checkpoint_id = config["configurable"].get("checkpoint_id")

        serializable_metadata = get_checkpoint_metadata(config, metadata)

        cp_type, cp_blob = self.serde.dumps_typed(checkpoint)
        _md_type, md_blob = self.serde.dumps_typed(serializable_metadata)

        # --- L3: executor (source of truth) ---
        await self._exec.execute(
            "INSERT INTO checkpoints "
            "(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, "
            "type, checkpoint, metadata_) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7) "
            "ON CONFLICT (thread_id, checkpoint_ns, checkpoint_id) "
            "DO UPDATE SET parent_checkpoint_id = EXCLUDED.parent_checkpoint_id, "
            "type = EXCLUDED.type, checkpoint = EXCLUDED.checkpoint, "
            "metadata_ = EXCLUDED.metadata_",
            self.storage_thread_id(thread_id, customer=customer),
            checkpoint_ns,
            checkpoint["id"],
            parent_checkpoint_id,
            cp_type,
            cp_blob,
            md_blob,
        )

        result_config: RunnableConfig = {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint["id"],
            },
        }

        # --- Warm L2 and L1 caches ---
        try:
            cache_blob = self.serialize_checkpoint_tuple(
                checkpoint,
                serializable_metadata,
                parent_checkpoint_id,
                [],
            )
            await self.l2_put(thread_id, checkpoint_ns, cache_blob, customer=customer)
            await self.l1_put(thread_id, checkpoint_ns, cache_blob, customer=customer)
        except Exception as exc:
            contain(exc, log=log, what="Failed to warm caches after L3 write")

        # --- Flush callback ---
        if self._flush_callback is not None:
            try:
                flushed = await self._flush_callback()
                if flushed > 0:
                    log.debug(
                        "Flushed pending writes on checkpoint",
                        extra={"flushed_count": flushed},
                    )
            except Exception as exc:
                contain(exc, log=log, what="Failed to flush pending writes on checkpoint")

        return result_config

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        """store intermediate writes, degrading only where degrading is safe.

        Two kinds of row arrive here and they get OPPOSITE treatment, because the
        cost of losing them differs in kind:

        - **crash-recovery rows** (ordinary channel writes) let a CRASHED run
          resume. Losing one costs resumability of a turn that has already
          answered, so a failure DEGRADES with a warning.
        - **control-channel writes** (the members of
          :data:`~langgraph.checkpoint.base.WRITES_IDX_MAP` --
          ``__error__``, ``__scheduled__``, ``__interrupt__``, ``__resume__``)
          carry the run's control flow, not merely its resumability. A failure
          RAISES.

        Why the split is not cosmetic: pregel builds a state snapshot's
        interrupts out of the very rows this method writes
        (``saved.pending_writes``), and
        :func:`~threetears.langgraph.streaming.detect_interrupt` derives "the
        graph PAUSED" solely from that snapshot. So swallowing a failed
        ``__interrupt__`` write leaves a snapshot with no interrupt in it, the
        turn ends as an ordinary ``StreamEndEvent``, and a human-approval gate is
        silently skipped with its payload lost. ``detect_interrupt`` already
        refuses to swallow a failing ``aget_state`` for exactly this reason; a
        blanket guard here would reintroduce that bug one layer down.

        LangGraph calls this from its executor teardown, so anything raised here
        propagates out of ``run_graph`` and terminates the whole turn. For a
        crash-recovery row that trade is inverted -- it discards an answer that
        already exists to protect the ability to recover an answer nobody needs
        any more. Observed on a cluster: two identical L3 timeouts on the same
        NATS subject inside one log window. The first hit memory retrieval, which
        guards its call, and soft-failed -- that turn answered normally. The
        second hit this method, which guarded nothing, and the turn died as
        ``AGENT_FAILED``. For a control-channel write the trade runs the other
        way: a turn that dies loudly is recoverable, an approval gate that
        vanishes is not.

        The write set is persisted in ONE statement (see :meth:`_write_pending`),
        so a failure leaves NO rows behind. What that costs is a REPLAY, not a
        lost turn: pregel treats a task with any writes as already run, so a task
        with none looks not-run and its node RE-EXECUTES when the run resumes,
        repeating whatever side effects it already performed. The reason to
        prefer that over a truncated set is that pregel also applies a task's
        pending writes to channels, so half a set resumes by SKIPPING the node
        with partially updated channels -- silent divergence, which is worse than
        doing the work twice.

        :param config: runnable config with ``thread_id`` and
            ``checkpoint_id``
        :ptype config: RunnableConfig
        :param writes: list of (channel, value) tuples
        :ptype writes: Sequence[tuple[str, Any]]
        :param task_id: task identifier for crash recovery
        :ptype task_id: str
        :param task_path: optional task path
        :ptype task_path: str
        :return: nothing
        :rtype: None
        :raises TypeError: when a config-resolved scope finds a non-UUID customer
        :raises ValueError: when a config-resolved scope finds no usable customer
        :raises Exception: whatever the write raises, when the set contains a
            control-channel write
        """
        control_channels = sorted({channel for channel, _ in writes if channel in WRITES_IDX_MAP})

        # resolved OUTSIDE the degrade guard below, alongside serialization and
        # for the same reason: the guard exists for transport faults on the
        # crash-recovery path, and a host that never supplied a customer is a
        # programming error that fails identically every time. Degrading it would
        # hide a permanent tenancy bug behind one warning per turn.
        customer = self.customer_for_config(config)

        # ``or {}`` rather than a .get default: a config carrying an explicit
        # ``configurable: None`` would still raise AttributeError on the next
        # lookup, which is the shape a malformed config most often takes.
        configurable = config.get("configurable") or {}
        thread_id = configurable.get("thread_id")
        checkpoint_ns = configurable.get("checkpoint_ns", "")
        checkpoint_id = configurable.get("checkpoint_id")

        # Serialization happens OUTSIDE the guard below. An unserializable
        # channel value is a programming error, not a transport fault: it fails
        # identically on every retry, so degrading it would hide a permanent bug
        # behind one warning per turn. Only the write itself is guarded.
        #
        # The isinstance guard below, rather than an unconditional call:
        # ``thread_id`` arrives out of the config unvalidated, and a non-str one
        # has no scoped form. Passing it through unchanged keeps the existing
        # behaviour -- the statement rejects it, so no row lands -- whereas
        # coercing it would invent a thread id nobody asked for.
        rows = self._build_write_rows(
            writes,
            task_id,
            storage_thread_id=(
                self.storage_thread_id(thread_id, customer=customer) if isinstance(thread_id, str) else thread_id
            ),
            checkpoint_ns=checkpoint_ns,
            checkpoint_id=checkpoint_id,
            task_path=task_path,
        )

        try:
            await self._write_pending(rows)
        except Exception:  # prawduct:allow prawduct/broad-except -- teardown path: a crash-recovery row must degrade, never terminate the turn; control-channel writes re-raise below
            if control_channels:
                # Losing these changes what the run DOES. Fail the turn loudly
                # rather than let it resolve to a wrong control flow. Logged
                # before re-raising because the channel names are the whole
                # diagnosis and the traceback does not carry them.
                log.warning(
                    "Failed to store control-channel writes; re-raising rather than skipping the control flow",
                    extra={
                        "thread_id": thread_id,
                        "checkpoint_ns": checkpoint_ns,
                        "checkpoint_id": checkpoint_id,
                        "task_id": task_id,
                        "control_channels": control_channels,
                    },
                    exc_info=True,
                )
                raise
            # WARNING, not debug: a silent replay is worth one line, and the
            # cluster incident that motivated this guard was invisible until
            # someone read a traceback.
            log.warning(
                "Failed to store crash-recovery writes; this task will re-execute if the run resumes",
                extra={
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": checkpoint_id,
                    "task_id": task_id,
                    "write_count": len(writes),
                },
                exc_info=True,
            )
        else:
            # isinstance rather than a cast: thread_id comes from the config
            # unvalidated, and a write that succeeded without one has nothing
            # cacheable to invalidate.
            if control_channels and isinstance(thread_id, str):
                # The cached bundle is written by :meth:`aput` with
                # ``pending_writes=[]``, and :meth:`aget_tuple` serves it
                # verbatim when no ``checkpoint_id`` is pinned -- which is
                # exactly how ``detect_interrupt`` reads state. Without this
                # invalidation a wired L1/L2 would hide the interrupt row we
                # just persisted, and the approval gate would vanish anyway.
                #
                # Deliberately NOT via l1_delete / l2_delete: those swallow their
                # own failures by design, and a silently-failed invalidation here
                # leaves the cache serving the pre-interrupt bundle -- the same end
                # state as never writing the row, which is the failure the re-raise
                # above exists to prevent. This invalidation is load-bearing, so it
                # fails the way the write does.
                await self._invalidate_for_control_write(
                    thread_id,
                    checkpoint_ns if isinstance(checkpoint_ns, str) else "",
                    customer=customer,
                )

    async def _invalidate_for_control_write(
        self,
        thread_id: str,
        checkpoint_ns: str,
        *,
        customer: UUID | None,
    ) -> None:
        """drop the cached bundle for a control-channel write, RAISING on failure.

        The read caches hold a bundle :meth:`aput` wrote with
        ``pending_writes=[]``, and :meth:`aget_tuple` serves it verbatim when no
        ``checkpoint_id`` is pinned -- which is exactly how interrupt detection
        reads state. So a control-channel row that reached L3 is still invisible
        until the cache is dropped, and an invalidation that fails quietly leaves
        the run in the same place as one that never happened: no interrupt in the
        snapshot, an ordinary end of turn, a human-approval gate skipped.

        That is why this bypasses :meth:`l1_delete` / :meth:`l2_delete`. Those
        degrade on purpose, which is right for opportunistic cache warming and
        wrong here -- losing this invalidation changes what the run does, so it
        gets the same treatment as losing the write itself.

        L1 is dropped across every namespace by its protocol; L2 is exact-key, so
        only the namespace just written is cleared.

        :param thread_id: conversation/thread identifier
        :ptype thread_id: str
        :param checkpoint_ns: the namespace whose cached bundle is now stale
        :ptype checkpoint_ns: str
        :param customer: the customer this call addresses, already resolved by
            the caller
        :ptype customer: UUID | None
        :return: nothing
        :rtype: None
        :raises Exception: whatever the cache raises; the caller does not degrade
        """
        if self._l1 is not None:
            await self._l1.delete(self.storage_thread_id(thread_id, customer=customer))
        if self._l2 is not None:
            await self._l2.delete(self._l2_bucket, self.l2_key(thread_id, checkpoint_ns, customer=customer))

    def _build_write_rows(
        self,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        *,
        storage_thread_id: Any,
        checkpoint_ns: Any,
        checkpoint_id: Any,
        task_path: str,
    ) -> list[tuple[Any, ...]]:
        """serialize a write set into per-row parameter tuples, deduplicated.

        Deduplication mirrors the reference saver's ``put_writes`` exactly, and
        the two halves differ: an ordinary channel (``idx >= 0``) is FIRST-wins,
        a control channel (negative index, from
        :data:`~langgraph.checkpoint.base.WRITES_IDX_MAP`) is LAST-wins. Getting
        that backwards drops a second ``Command(resume=...)`` against the same
        checkpoint and task, so the graph resumes on the STALE earlier approve or
        deny -- a wrong human decision applied silently, which is the failure the
        control-channel guard exists to prevent.

        Deduplicating here rather than in SQL is forced: the statement upserts
        control rows with ``DO UPDATE``, and Postgres refuses a command whose own
        ``VALUES`` list hits one conflict key twice ("cannot affect row a second
        time"). Two writes on one control channel collapse to that channel's
        single index, so the collision is reachable, not theoretical.

        Splitting this out of the write also puts serialization OUTSIDE the
        caller's degrade guard, so an unserializable value surfaces as the
        programming error it is instead of degrading identically forever.

        The ids are typed :class:`~typing.Any` because they arrive out of
        ``config["configurable"]`` unvalidated; they ride as bound parameters, so
        a missing one fails the statement rather than corrupting a row. They are
        keyword-only for the same reason they are all ``Any``: three
        interchangeable ids in a row is a transposition that no type checker
        would catch.

        :param storage_thread_id: the customer-scoped identifier the rows are
            stored under, from :meth:`storage_thread_id`
        :ptype storage_thread_id: Any
        :param checkpoint_ns: checkpoint namespace
        :ptype checkpoint_ns: Any
        :param checkpoint_id: checkpoint identifier
        :ptype checkpoint_id: Any
        :param writes: list of (channel, value) tuples
        :ptype writes: Sequence[tuple[str, Any]]
        :param task_id: task identifier for crash recovery
        :ptype task_id: str
        :param task_path: task path
        :ptype task_path: str
        :return: one parameter tuple per surviving write, in insertion order
        :rtype: list[tuple[Any, ...]]
        """
        by_idx: dict[int, tuple[Any, ...]] = {}
        for idx, (channel, value) in enumerate(writes):
            write_idx = WRITES_IDX_MAP.get(channel, idx)
            if write_idx >= 0 and write_idx in by_idx:
                # ordinary channel: the first write for an index wins
                continue
            w_type, w_blob = self.serde.dumps_typed(value)
            by_idx[write_idx] = (
                storage_thread_id,
                checkpoint_ns,
                checkpoint_id,
                task_id,
                task_path,
                write_idx,
                channel,
                w_type,
                w_blob,
            )
        return list(by_idx.values())

    async def _write_pending(self, rows: Sequence[tuple[Any, ...]]) -> None:
        """persist prepared write rows as ONE statement, raising on failure.

        The whole set goes in a single multi-row ``INSERT`` so it is
        all-or-nothing: a failure leaves no rows at all, never a truncated set. A
        statement-per-write cannot promise that, because the
        :class:`~threetears.langgraph.protocols.AsyncQueryExecutor` protocol
        declares no transaction. A batch API was the alternative and was
        rejected: ``NatsProxyL3Backend`` does expose
        ``execute_batch(..., transaction=True)``, but the protocol does not
        declare it and the direct-pool adapter does not implement it, so taking
        that route means widening the protocol and teaching the adapter
        transactions to buy an atomicity that one statement already has.

        The upsert is asymmetric on purpose, matching the reference saver: an
        ordinary channel keeps the row already stored, a control channel
        overwrites it. ``DO UPDATE ... WHERE checkpoint_writes.idx < 0`` says
        exactly that in one clause -- for a non-negative index the predicate is
        false and the statement leaves the existing row alone.

        Verified against the engine rather than assumed: a mid-statement failure
        commits zero rows, a control row is overwritten while an ordinary row is
        not, and a conflict key repeated inside one statement is rejected outright
        (hence the caller's deduplication).

        One statement means one parameter list, so a set is ultimately bounded by
        what the transport accepts -- the bind-parameter ceiling on a direct pool,
        ``max_payload`` on the NATS proxy. Real write sets are a handful of
        channels; a set large enough to hit either limit fails the statement and
        takes the caller's degrade path.

        :param rows: parameter tuples from :meth:`_build_write_rows`
        :ptype rows: Sequence[tuple[Any, ...]]
        :return: nothing
        :rtype: None
        :raises Exception: whatever the executor raises; the caller decides
            whether to degrade
        """
        if not rows:
            return

        row_placeholders: list[str] = []
        params: list[Any] = []
        for row in rows:
            # placeholder count derives from the row itself, so adding a column
            # cannot desynchronise the SQL from the parameter list
            row_placeholders.append("(" + ", ".join(f"${len(params) + n}" for n in range(1, len(row) + 1)) + ")")
            params.extend(row)

        await self._exec.execute(
            "INSERT INTO checkpoint_writes "
            "(thread_id, checkpoint_ns, checkpoint_id, task_id, "
            "task_path, idx, channel, type, blob) "
            f"VALUES {', '.join(row_placeholders)} "
            "ON CONFLICT (thread_id, checkpoint_ns, checkpoint_id, task_id, idx) "
            "DO UPDATE SET "
            "task_path = EXCLUDED.task_path, "
            "channel = EXCLUDED.channel, "
            "type = EXCLUDED.type, "
            "blob = EXCLUDED.blob "
            "WHERE checkpoint_writes.idx < 0",
            *params,
        )

    async def adelete_thread(self, thread_id: str, *, customer: UUID | None = None) -> None:
        """delete all checkpoints and writes for a thread from all tiers.

        This is one of the two methods LangGraph hands NO ``RunnableConfig``, so
        a config-resolved scope has nothing to read a customer out of. The
        customer therefore arrives as a KEYWORD-ONLY argument, which keeps the
        existing call shape intact: this method has a live production consumer
        that passes a rendered session id positionally and nothing else, and
        under ``for_customer`` or ``unscoped`` the saver still answers from its
        own scope, so that call keeps working byte for byte.

        Under
        :meth:`~threetears.langgraph.checkpoint_scope.CheckpointScope.from_config`
        the argument is REQUIRED and its absence raises. A delete that cannot
        know its customer must refuse: purging under the bare thread id would
        address the un-tenanted keyspace (the wrong rows, and none of the
        caller's), and picking a customer would be a guess about whose data to
        destroy. Naming a customer a ``for_customer`` saver was not built for, or
        naming one at all on an ``unscoped`` saver, is refused for the same
        reason and names the scope in the error.

        :param thread_id: conversation/thread identifier as the caller knows it
        :ptype thread_id: str
        :param customer: whose thread this is; required under a config-resolved
            scope, refused when it contradicts any other scope
        :ptype customer: UUID | None
        :return: nothing
        :rtype: None
        :raises TypeError: when customer is neither None nor a UUID
        :raises ValueError: when the customer cannot be reconciled with the scope
        :raises CheckpointPurgeIncompleteError: when a cache delete or the L2 sweep failed; raised
            after every tier was tried, the L3 rows deleted. retrying is safe, and until a retry
            succeeds this saver reads the thread from L3 alone
        """
        # reconciled here rather than left to :meth:`storage_thread_id` so a
        # refusal names THIS method -- the one the caller invoked -- instead of
        # the key builder it happens to delegate to.
        resolved = self._scope.customer_for_operation(customer, operation="adelete_thread")
        storage_thread_id = self.storage_thread_id(thread_id, customer=resolved)

        await delete_keyed(self._exec, "checkpoint_writes", by={"thread_id": storage_thread_id})
        await delete_keyed(self._exec, "checkpoints", by={"thread_id": storage_thread_id})

        failures: list[CheckpointCacheError] = []
        swept = await self._evict_thread_caches(thread_id, storage_thread_id, customer=resolved, failures=failures)
        if not swept:
            log.warning(
                "L2 cache cannot sweep by prefix; bundles cached under a non-empty checkpoint_ns "
                "survive this purge. Give the cache a delete_prefix (CheckpointL2PrefixCache) to close it.",
                extra={"l2_bucket": self._l2_bucket},
            )
        if failures:
            raise CheckpointPurgeIncompleteError(f"purge of thread {thread_id!r}", failures)

    async def _evict_thread_caches(
        self,
        thread_id: str,
        storage_thread_id: str,
        *,
        customer: UUID | None,
        failures: list[CheckpointCacheError],
    ) -> bool:
        """drop every cached bundle of one thread after its L3 rows changed, collecting failures.

        L2 is exact-key, so the root-namespace entry needs its own delete and
        every ``thread.checkpoint_ns`` entry needs a sweep. A cache that
        cannot sweep leaves those namespaced bundles cached; the return value
        says so, and the caller reports it rather than assuming it away: a purge
        that answers an erasure request has to say what it could not reach. L1
        drops the thread across every namespace by its own protocol.

        Every step is tried; a failure is appended to ``failures`` rather than
        raised, so one failed delete never leaves another tier holding the
        thread too. The thread is put on this saver's purge bypass when any step
        failed (it is then read from L3 alone) and taken off it when all
        succeeded -- the bypass is lifted only by an eviction that lands.

        :param thread_id: the thread as the caller knows it
        :ptype thread_id: str
        :param storage_thread_id: its stored id
        :ptype storage_thread_id: str
        :param customer: the resolved customer
        :ptype customer: UUID | None
        :param failures: the purge's cache failures, appended to
        :ptype failures: list[CheckpointCacheError]
        :return: False when a wired L2 cannot sweep by prefix, so namespaced bundles may survive;
            True otherwise
        :rtype: bool
        """
        failed_before = len(failures)
        try:
            swept = await self.l2_delete_prefix(f"{storage_thread_id}.")
        except CheckpointCacheError as exc:
            failures.append(exc)
            swept = True
        try:
            await self.l2_delete(thread_id, "", customer=customer)
        except CheckpointCacheError as exc:
            failures.append(exc)
        try:
            await self.l1_delete(thread_id, customer=customer)
        except CheckpointCacheError as exc:
            failures.append(exc)
        if len(failures) > failed_before:
            self._cache_bypassed_threads = self._cache_bypassed_threads | {storage_thread_id}
        elif storage_thread_id in self._cache_bypassed_threads:
            self._cache_bypassed_threads = self._cache_bypassed_threads - {storage_thread_id}
        return swept or self._l2 is None

    async def aprune(  # type: ignore[override] # LangGraph's returns None; a caller ignoring the result is unaffected
        self,
        thread_ids: Sequence[str],
        *,
        strategy: str = "keep_latest",
        customer: UUID | None = None,
    ) -> CheckpointPruneResult:
        """prune the named threads' checkpoints at every tier: LangGraph's ``aprune`` contract.

        - ``keep_latest`` keeps, in every namespace of every named thread (the root and each
          nested subgraph namespace), the newest checkpoint and the pending writes recorded
          against it, and deletes every older checkpoint and every write recorded against one.
          "Newest" is the largest ``checkpoint_id``, the order :meth:`aget_tuple` and
          :meth:`alist` read in, so a paused run resumes from the checkpoint kept, with its
          interrupt and resume writes. What goes is history: ``alist`` / ``get_state_history``
          and a read pinned to a pruned ``checkpoint_id`` no longer find it.
        - ``delete`` calls :meth:`adelete_thread` for each thread, so the purge is that method's,
          statements and cache eviction alike. The counts it reports are read just before, by the
          same stored ids; a write landing between the count and the purge is deleted uncounted.

        **DeltaChannel.** LangGraph warns that a naive ``keep_latest`` corrupts a graph using
        ``DeltaChannel``: such a channel is rebuilt by walking the kept checkpoint's ancestors and
        their writes, so dropping them reconstructs it as empty with no error. A namespace whose
        newest checkpoint still needs its ancestors carries :data:`DELTA_COUNTERS_METADATA_KEY` in
        its metadata, and ``keep_latest`` leaves such a namespace whole and counts it in
        ``namespaces_held``. A graph without delta channels never writes the key.

        **Keyed, set-based** (``keep_latest``). The writes go first, then the checkpoints, each a keyed
        ``DELETE`` by thread (a batch of threads a statement), matching :meth:`adelete_thread`'s order. Each
        statement's guard decides "newest", within the row's own namespace, at the moment it runs,
        so a checkpoint written between the two can only make the second delete a checkpoint whose writes the first kept: those
        writes then belong to no checkpoint, read by nothing, and the next prune removes them. The
        other order could leave a stored checkpoint without its writes. Plain ``DELETE``
        statements rather than one data-modifying CTE because the executor's proxied transport
        routes a statement by its leading verb.

        **Caches.** After the L3 rows are gone every named thread's cached bundles are evicted
        -- by :meth:`adelete_thread` itself under ``delete``, and under ``keep_latest`` by the
        eviction it uses: the L2 root key, the L2 namespaced keys by prefix sweep, and this pod's
        L1. Failures are collected and raised together once every thread and tier was tried. Under ``keep_latest`` a cached bundle is normally the kept checkpoint already, but
        an L1 that missed another pod's write can hold an older one; evicting means the next read
        refills from L3 rather than serving a pruned checkpoint. Another pod's L1 is not reached
        (the protocol has no broadcast).

        **Customer.** LangGraph hands this method no ``RunnableConfig``, so the customer arrives
        as a keyword-only argument reconciled against the scope exactly as on
        :meth:`adelete_thread`: required under ``from_config``, optional and checked under
        ``for_customer``, refused under ``unscoped``.

        :param thread_ids: the threads, as the caller knows them
        :ptype thread_ids: Sequence[str]
        :param strategy: ``"keep_latest"`` (the default) or ``"delete"``
        :ptype strategy: str
        :param customer: whose threads these are; required under a config-resolved scope,
            refused when it contradicts any other scope
        :ptype customer: UUID | None
        :return: how many rows each table lost, and how many namespaces were left whole
        :rtype: CheckpointPruneResult
        :raises TypeError: when thread_ids is a bare string, or customer is neither None nor a UUID
        :raises ValueError: when the strategy is unknown, or the customer cannot be reconciled with
            the scope
        :raises CheckpointPurgeIncompleteError: when a cache eviction failed; raised after every tier
            was tried, the L3 rows deleted. retrying is safe, and until a retry succeeds this saver
            reads the affected threads from L3 alone
        """
        if isinstance(thread_ids, str):
            raise TypeError(f"thread_ids must be a collection of thread ids, not the bare string {thread_ids!r}")
        if strategy not in _PRUNE_STRATEGIES:
            raise ValueError(f"unknown prune strategy {strategy!r}; expected one of {', '.join(_PRUNE_STRATEGIES)}")
        resolved = self._scope.customer_for_operation(customer, operation="aprune")
        # caller id -> stored id, each thread once
        threads = {thread_id: self.storage_thread_id(thread_id, customer=resolved) for thread_id in thread_ids}
        storage_thread_ids = list(threads.values())
        held = writes_deleted = checkpoints_deleted = 0
        failures: list[CheckpointCacheError] = []
        if storage_thread_ids and strategy == "delete":
            # counted before the purge, by the same stored ids, so the result says what went
            threads_named = {"thread_id": AnyOf(storage_thread_ids)}
            [checkpoints] = await aggregate_keyed(
                self._exec, "checkpoints", aggregates={"rows": Count()}, by=threads_named
            )
            [writes] = await aggregate_keyed(
                self._exec, "checkpoint_writes", aggregates={"rows": Count()}, by=threads_named
            )
            checkpoints_deleted, writes_deleted = _number(checkpoints["rows"]), _number(writes["rows"])
            for thread_id in threads:
                try:
                    await self.adelete_thread(thread_id, customer=resolved)
                except CheckpointPurgeIncompleteError as exc:
                    # every thread is still purged; the cache failures are raised together below
                    failures.extend(exc.failures)
        elif storage_thread_ids:
            held = await _held_namespaces(self._exec, storage_thread_ids)
            # by thread, a batch of keys a statement; each row's namespace decided when the statement runs
            marker = (DELTA_COUNTERS_METADATA_KEY.encode(),)
            counted = _CountedTags(self._exec)
            writes_deleted = (
                await delete_keyed(
                    counted,
                    "checkpoint_writes",
                    keys=KeyBatch(("thread_id",), [list(storage_thread_ids)]),
                    where=[Fragment(_PRUNED_WRITE, marker)],
                )
            ).count
            checkpoints_deleted = (
                await delete_keyed(
                    counted,
                    "checkpoints",
                    keys=KeyBatch(("thread_id",), [list(storage_thread_ids)]),
                    where=[Fragment(_PRUNED_CHECKPOINT, marker)],
                )
            ).count
            swept_all = True
            for thread_id, storage_thread_id in threads.items():
                swept = await self._evict_thread_caches(
                    thread_id, storage_thread_id, customer=resolved, failures=failures
                )
                swept_all = swept_all and swept
            if not swept_all:
                log.warning(
                    "L2 cache cannot sweep by prefix; bundles cached under a non-empty checkpoint_ns "
                    "survive this prune. Give the cache a delete_prefix (CheckpointL2PrefixCache) to close it.",
                    extra={"l2_bucket": self._l2_bucket},
                )
        result = CheckpointPruneResult(
            strategy=strategy,
            threads=len(threads),
            checkpoints_deleted=checkpoints_deleted,
            writes_deleted=writes_deleted,
            namespaces_held=held,
        )
        log.info(
            "checkpoint threads pruned",
            extra={
                "strategy": strategy,
                "threads": result.threads,
                "checkpoints_deleted": result.checkpoints_deleted,
                "writes_deleted": result.writes_deleted,
                "namespaces_held": result.namespaces_held,
                "cache_failures": len(failures),
            },
        )
        if failures:
            raise CheckpointPurgeIncompleteError(
                f"prune ({strategy}) of {result.threads} thread(s), {result.checkpoints_deleted} checkpoint(s) "
                f"and {result.writes_deleted} write(s) deleted",
                failures,
            )
        return result

    @operator_command(
        "tenant offboarding: erases every checkpoint thread of one customer, by its thread-key prefix",
        proof="packages/langgraph/tests/test_checkpoint_tenancy.py::test_adelete_customer_threads_refuses_without_a_customer",
    )
    async def adelete_customer_threads(self, *, customer: UUID | None = None) -> None:
        """delete every checkpoint and write belonging to this saver's customer.

        The per-thread purge answers an erasure request aimed at one
        conversation; this answers one aimed at a whole customer -- tenant
        offboarding, or an erasure whose subject is the tenant rather than a
        conversation within it. Tenancy without a purge path is why the column
        would have been added in the first place, so the two ship together.

        The second of the two methods that receive no ``RunnableConfig``, so the
        customer arrives the same way it does on :meth:`adelete_thread` -- as a
        keyword-only argument reconciled against the scope. What each scope makes
        of it:

        - ``for_customer`` -- omit it and the saver purges the customer it was
          built for, exactly as before. Restating that same customer is accepted;
          naming a DIFFERENT one is refused, so there is still no way to ask an
          instance to erase a customer it was not built for.
        - ``from_config`` -- the argument is required, because a saver serving
          many customers with no config in hand cannot know which tenant is being
          offboarded, and omitting it would leave a pattern matching every row.
        - ``unscoped`` -- refused either way, for the reason it always was: the
          pattern would match every row in the table.

        The L3 half deletes the rows whose ``customer_id`` is the customer: the
        column langgraph v002 adds, set from the stored thread id's customer
        prefix by a trigger on every write (and backfilled for older rows), so
        it names exactly the rows the prefix names, through its partial index
        rather than a read of every row.

        Caches are best-effort and say so. L2 is swept when it can be; L1's
        protocol deletes one thread at a time with no way to enumerate a
        customer's threads, so a wired L1 keeps its entries until they are
        evicted. Both are reported at WARNING rather than passed over, because
        a blob still served from cache after a purge is the failure the purge
        exists to prevent.

        :param customer: the customer to purge; required under a config-resolved
            scope, refused when it contradicts any other scope
        :ptype customer: UUID | None
        :return: nothing
        :rtype: None
        :raises TypeError: when customer is neither None nor a UUID
        :raises ValueError: when the customer cannot be reconciled with the
            scope, or when no customer is named at all, since the pattern would
            then match every row in the table
        :raises CheckpointPurgeIncompleteError: when the L2 prefix sweep failed; raised after the
            L3 rows are deleted, so this customer's bundles may still be cached. retrying is safe
        """
        resolved = self._scope.customer_for_operation(customer, operation="adelete_customer_threads")
        prefix = self._customer_prefix(resolved)
        if prefix is None:
            raise ValueError(
                "adelete_customer_threads() needs a saver built with CheckpointScope.for_customer(...), "
                "or a customer= argument on a CheckpointScope.from_config(...) saver. This saver is "
                f"unscoped (reason: {self._scope.reason}), so it has no customer to scope the purge to "
                "and the pattern would match every thread in the table.",
            )

        # every row whose thread id starts with the customer's prefix: the rows whose customer_id (set from that
        # prefix by langgraph v002's trigger, and backfilled) is this customer, read through its partial index
        await delete_keyed(self._exec, "checkpoint_writes", by={"customer_id": resolved})
        await delete_keyed(self._exec, "checkpoints", by={"customer_id": resolved})

        failures: list[CheckpointCacheError] = []
        try:
            swept = self._l2 is None or await self.l2_delete_prefix(prefix)
        except CheckpointCacheError as exc:
            # raised after the L1 report below, so the caller hears about both tiers
            failures.append(exc)
            swept = True
        if not swept:
            log.warning(
                "L2 cache cannot sweep by prefix; this customer's cached checkpoint bundles survive "
                "the purge. Give the cache a delete_prefix (CheckpointL2PrefixCache) to close it.",
                extra={"l2_bucket": self._l2_bucket},
            )
        if self._l1 is not None:
            log.warning(
                "L1 cache deletes one thread at a time and cannot enumerate a customer's threads; "
                "this customer's cached checkpoint bundles survive the purge until they are evicted.",
            )
        if failures:
            raise CheckpointPurgeIncompleteError(f"purge of customer prefix {prefix!r}", failures)

    async def aanonymize_threads(
        self,
        thread_ids: Iterable[str],
        *,
        customer: UUID | None = None,
        batch_size: int = _DEFAULT_ANONYMIZE_BATCH,
    ) -> CheckpointAnonymization:
        """anonymize every stored checkpoint and pending write of the named threads, in place.

        The erasure counterpart of :meth:`adelete_thread`: nothing is deleted. Every row
        keeps its keys (thread, namespace, checkpoint and task ids), every message keeps
        its id and content, and every blob keeps its serialization format, so the graph
        still loads and resumes. What changes is each field
        :func:`~threetears.langgraph.anonymize.anonymize_checkpoint_value` names as
        identifying -- a human message's display name and the sender metadata keys --
        which takes the platform's erasure marker.

        **Thread ids, not a predicate.** The caller names the threads: an erasure knows its
        subject's conversations from its own tables (the same mapping a re-key needs), and
        a content predicate would have to decode every checkpoint in the table to find
        them. Every sender in a named thread is anonymized, not only the subject: a
        checkpoint cannot attribute an older message to a sender id (the ``metadata``
        channel holds only the latest turn's), and matching on the display name alone
        would miss a renamed or differently cased one -- a missed match leaks, an extra
        one costs only a display name.

        **Batching and idempotence.** Rows are read ``batch_size`` at a time in key
        order, and only a row whose decoded value actually changes is written, so a
        second run reads everything and writes nothing. There is no transaction over a
        thread (the executor protocol declares none).

        **Where the work runs.** The event loop does only the database I/O. Each page's
        blobs are decoded, anonymized and re-encoded in worker processes
        (:mod:`threetears.langgraph.anonymize_workers`), handed over as their type tags and
        bytes with this process's classification, and answered as bytes. The saver's
        serializer is re-made there from its class, which must therefore be importable by
        name and take no arguments (:class:`~threetears.langgraph.serde.UUIDSafeSerializer`
        does).

        **Failures.** Two kinds, handled differently because rerunning cures only one:

        - a blob the serializer cannot decode or re-encode (or whose re-encoding would
          change its serialization type) fails the same way on every run. It is logged at ERROR
          naming the thread, table, column and row keys, reported in the result's
          ``unreadable``, and SKIPPED -- every other row and thread is still rewritten.
          Failing the run on it would stop the erasure at that row forever, leaving every
          row after it holding the person's data; reporting it leaves exactly that one
          row for an operator, named. The erasure is complete only when ``unreadable`` is
          empty.
        - anything else (the executor, a cache eviction, a fault in the rule itself) is logged at ERROR naming the
          thread and the stage it failed in -- and the row, for a failed write -- and
          re-raised with that context noted on the exception. A run that fails part-way
          this way is completed by running it again.

        **Keys no rule classifies.** A turn-metadata key that
        :func:`~threetears.langgraph.anonymize.metadata_key_classification` does not name --
        neither the built-in sets nor a declaration made IN THIS PROCESS through
        :func:`~threetears.langgraph.anonymize.declare_identifying_metadata_keys` or
        :func:`~threetears.langgraph.anonymize.declare_kept_metadata_keys` -- is kept
        (masking state the graph reloads could change what it does), but it is never passed
        over silently: every such key is reported on the result's
        ``unclassified_metadata_keys`` and logged at WARNING. The erasure is complete only
        when ``unreadable`` AND ``unclassified_metadata_keys`` are both empty; a key a
        producer added that identifies a person stays stored until it is classified and the
        run repeated.

        **Caches.** After a thread's rows are rewritten its cached bundles are evicted:
        this pod's L1 across every namespace, and the shared L2 -- the root-namespace key
        exactly, every namespaced key by prefix sweep when the cache can. L2 is the only
        tier other pods share, so its eviction is what reaches them. Unlike the
        opportunistic cache paths, a failed eviction RAISES: a cache still serving the
        name is the failure erasure exists to prevent. Another pod's own L1 cannot be
        reached from here (the protocol has no broadcast); no deployment wires one today.

        **Concurrency.** Run it on threads that are not in a live turn. A turn in flight
        holds the old state in memory and writes it back in its next checkpoint, and a
        read racing the rewrite can re-warm L2 with the old bundle; a second run after the
        turn settles repairs both.

        :param thread_ids: the threads, as the caller knows them
        :ptype thread_ids: Iterable[str]
        :param customer: whose threads these are; required under a config-resolved
            scope, refused when it contradicts any other scope
        :ptype customer: UUID | None
        :param batch_size: rows read per page
        :ptype batch_size: int
        :return: what was rewritten, every blob that could not be, and every metadata key
            no rule classifies
        :rtype: CheckpointAnonymization
        :raises TypeError: when thread_ids is a bare string, or customer is neither None nor a UUID
        :raises ValueError: when the customer cannot be reconciled with the scope, or when
            ``batch_size`` is below 1
        :raises Exception: whatever the executor, a cache eviction or the rule (in its
            worker) raises, noted with the thread and stage; ``BrokenProcessPool`` when a
            worker died
        """
        if isinstance(thread_ids, str):
            raise TypeError(f"thread_ids must be a collection of thread ids, not the bare string {thread_ids!r}")
        if batch_size < 1:
            raise ValueError(f"batch_size must be at least 1; received {batch_size}")
        resolved = self._scope.customer_for_operation(customer, operation="aanonymize_threads")
        threads = checkpoints = writes = 0
        swept_all: bool | None = None if self._l2 is None else True
        unreadable: list[UnreadableCheckpointBlob] = []
        unclassified: set[str] = set()
        # taken once, here: a declaration is visible only in the process that makes it, so the workers apply this
        classification = metadata_key_classification()
        for thread_id in thread_ids:
            storage_thread_id = self.storage_thread_id(thread_id, customer=resolved)
            stage = "checkpoints"
            try:
                thread_checkpoints = await self._anonymize_checkpoint_rows(
                    thread_id, storage_thread_id, batch_size, classification, unreadable, unclassified
                )
                stage = "writes"
                thread_writes = await self._anonymize_write_rows(
                    thread_id, storage_thread_id, batch_size, classification, unreadable, unclassified
                )
                stage = "eviction"
                swept = await self._evict_anonymized(thread_id, storage_thread_id, customer=resolved)
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- boundary: names the thread and stage, then re-raises unchanged in type
                log.error(
                    "checkpoint anonymization failed; rerun it once the cause is fixed",
                    extra={"thread_id": thread_id, "stage": stage, "error_type": type(exc).__name__},
                )
                exc.add_note(f"while anonymizing checkpoint thread {thread_id!r} ({stage})")
                raise
            checkpoints += thread_checkpoints
            writes += thread_writes
            if swept_all is not None:
                swept_all = swept_all and swept
            threads += 1
            log.debug(
                "checkpoint thread anonymized",
                extra={
                    "thread_id": thread_id,
                    "checkpoints_rewritten": thread_checkpoints,
                    "writes_rewritten": thread_writes,
                },
            )
        if swept_all is False:
            log.warning(
                "L2 cache cannot sweep by prefix; namespaced bundles of anonymized threads stay cached "
                "until rewritten or expired. Give the cache a delete_prefix (CheckpointL2PrefixCache).",
                extra={"l2_bucket": self._l2_bucket},
            )
        unclassified_keys = tuple(sorted(unclassified))
        if unclassified_keys:
            log.warning(
                "checkpoint anonymization kept turn-metadata keys no rule classifies; if any identifies a person "
                "the erasure is incomplete. Classify each in the process that runs this anonymization "
                "(threetears.langgraph declare_identifying_metadata_keys or declare_kept_metadata_keys) "
                "and run it again.",
                extra={"unclassified_metadata_keys": list(unclassified_keys)},
            )
        log.info(
            "checkpoint threads anonymized",
            extra={
                "threads": threads,
                "checkpoints_rewritten": checkpoints,
                "writes_rewritten": writes,
                "unreadable_blobs": len(unreadable),
                "unclassified_metadata_keys": list(unclassified_keys),
            },
        )
        return CheckpointAnonymization(
            threads=threads,
            checkpoints_rewritten=checkpoints,
            writes_rewritten=writes,
            l2_prefix_swept=swept_all,
            unreadable=tuple(unreadable),
            unclassified_metadata_keys=unclassified_keys,
        )

    @staticmethod
    def _rewritten_or_reported(
        outcome: BlobOutcome, type_tag: str, where: UnreadableCheckpointBlob, unreadable: list[UnreadableCheckpointBlob]
    ) -> bytes | None:
        """one blob's new bytes as its worker answered them, with a blob the rule could not be applied to reported.

        :param outcome: the worker's answer for the blob
        :ptype outcome: BlobOutcome
        :param type_tag: the stored serde type tag
        :ptype type_tag: str
        :param where: the blob's location
        :ptype where: UnreadableCheckpointBlob
        :param unreadable: the run's report, appended to when the blob could not be rewritten
        :ptype unreadable: list[UnreadableCheckpointBlob]
        :return: the new bytes, or None when unchanged or reported
        :rtype: bytes | None
        """
        new_blob, error_type, rewritten_type = outcome
        if not error_type:
            return new_blob
        reported = replace(where, error_type=error_type)
        unreadable.append(reported)
        if rewritten_type:
            log.error(
                "anonymizing a stored checkpoint blob would change its serde type, so it is left as it is; the "
                "erasure is incomplete for this row until it is repaired or removed",
                extra={**_unreadable_fields(reported), "stored_type": type_tag, "rewritten_type": rewritten_type},
            )
        else:
            # the serializer's failure, absorbed in the worker: its type only, since a decoder's message can echo
            # the bytes it could not read
            log.error(_UNREADABLE_BLOB, extra={"extra_data": {**_unreadable_fields(reported), "exc_type": error_type}})
        return None

    async def _anonymize_checkpoint_rows(
        self,
        thread_id: str,
        storage_thread_id: str,
        batch_size: int,
        classification: MetadataKeyClassification,
        unreadable: list[UnreadableCheckpointBlob],
        unclassified: set[str],
    ) -> int:
        """rewrite one thread's checkpoint rows, a page at a time, each page's blobs worked in the workers.

        :param thread_id: the thread as the caller named it, for the report
        :ptype thread_id: str
        :param storage_thread_id: the thread's stored id
        :ptype storage_thread_id: str
        :param batch_size: rows per page
        :ptype batch_size: int
        :param classification: the classification this process holds, applied in the workers
        :ptype classification: MetadataKeyClassification
        :param unreadable: the run's report of blobs the rule could not be applied to
        :ptype unreadable: list[UnreadableCheckpointBlob]
        :param unclassified: the run's report of metadata keys no rule classifies
        :ptype unclassified: set[str]
        :return: rows rewritten
        :rtype: int
        """
        rewritten = 0
        cursor: str | None = None
        while True:
            page = await keyset_page(
                self._exec,
                "checkpoints",
                columns=("checkpoint_ns", "checkpoint_id", "type", "checkpoint", "metadata_"),
                by={"thread_id": storage_thread_id},
                order=_CHECKPOINT_KEY_ORDER,
                limit=batch_size,
                cursor=cursor,
            )
            rows = page.rows
            blobs: list[StoredBlob] = []
            for row in rows:
                type_tag = row["type"] or "msgpack"
                blobs.append((type_tag, bytes(row["checkpoint"]), False))
                metadata_blob = bytes(row["metadata_"]) if row["metadata_"] is not None else b""
                if metadata_blob and metadata_blob != b"\x00":
                    blobs.append((type_tag, metadata_blob, False))
            outcomes, page_unclassified = await anonymize_in_workers(type(self.serde), classification, blobs)
            unclassified |= page_unclassified
            answered = iter(outcomes)
            for row in rows:
                type_tag = row["type"] or "msgpack"
                checkpoint_blob = bytes(row["checkpoint"])
                metadata_blob = bytes(row["metadata_"]) if row["metadata_"] is not None else b""
                where = UnreadableCheckpointBlob(
                    thread_id=thread_id,
                    table="checkpoints",
                    column="checkpoint",
                    checkpoint_ns=row["checkpoint_ns"],
                    checkpoint_id=row["checkpoint_id"],
                    task_id=None,
                    idx=None,
                    error_type="",
                )
                new_checkpoint = self._rewritten_or_reported(next(answered), type_tag, where, unreadable)
                has_metadata = bool(metadata_blob) and metadata_blob != b"\x00"
                new_metadata = (
                    self._rewritten_or_reported(
                        next(answered), type_tag, replace(where, column="metadata_"), unreadable
                    )
                    if has_metadata
                    else None
                )
                if new_checkpoint is not None or new_metadata is not None:
                    try:
                        await update_keyed(
                            self._exec,
                            "checkpoints",
                            values={
                                "checkpoint": new_checkpoint if new_checkpoint is not None else checkpoint_blob,
                                "metadata_": new_metadata if new_metadata is not None else row["metadata_"],
                            },
                            by={
                                "thread_id": storage_thread_id,
                                "checkpoint_ns": row["checkpoint_ns"],
                                "checkpoint_id": row["checkpoint_id"],
                            },
                        )
                    except (
                        Exception
                    ) as exc:  # prawduct:allow prawduct/broad-except -- names the row, then re-raises unchanged in type
                        exc.add_note(f"writing checkpoint ns={row['checkpoint_ns']!r} id={row['checkpoint_id']!r}")
                        raise
                    rewritten += 1
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        return rewritten

    async def _anonymize_write_rows(
        self,
        thread_id: str,
        storage_thread_id: str,
        batch_size: int,
        classification: MetadataKeyClassification,
        unreadable: list[UnreadableCheckpointBlob],
        unclassified: set[str],
    ) -> int:
        """rewrite one thread's pending-write rows, a page at a time, each page's blobs worked in the workers.

        :param thread_id: the thread as the caller named it, for the report
        :ptype thread_id: str
        :param storage_thread_id: the thread's stored id
        :ptype storage_thread_id: str
        :param batch_size: rows per page
        :ptype batch_size: int
        :param classification: the classification this process holds, applied in the workers
        :ptype classification: MetadataKeyClassification
        :param unreadable: the run's report of blobs the rule could not be applied to
        :ptype unreadable: list[UnreadableCheckpointBlob]
        :param unclassified: the run's report of metadata keys no rule classifies
        :ptype unclassified: set[str]
        :return: rows rewritten
        :rtype: int
        """
        rewritten = 0
        cursor: str | None = None
        while True:
            page = await keyset_page(
                self._exec,
                "checkpoint_writes",
                columns=("checkpoint_ns", "checkpoint_id", "task_id", "idx", "channel", "type", "blob"),
                by={"thread_id": storage_thread_id},
                order=_WRITE_KEY_ORDER,
                limit=batch_size,
                cursor=cursor,
            )
            rows = page.rows
            outcomes, page_unclassified = await anonymize_in_workers(
                type(self.serde),
                classification,
                [(row["type"] or "msgpack", bytes(row["blob"]), row["channel"] == METADATA_CHANNEL) for row in rows],
            )
            unclassified |= page_unclassified
            for row, outcome in zip(rows, outcomes, strict=True):
                where = UnreadableCheckpointBlob(
                    thread_id=thread_id,
                    table="checkpoint_writes",
                    column="blob",
                    checkpoint_ns=row["checkpoint_ns"],
                    checkpoint_id=row["checkpoint_id"],
                    task_id=row["task_id"],
                    idx=row["idx"],
                    error_type="",
                )
                new_blob = self._rewritten_or_reported(outcome, row["type"] or "msgpack", where, unreadable)
                if new_blob is not None:
                    try:
                        await update_keyed(
                            self._exec,
                            "checkpoint_writes",
                            values={"blob": new_blob},
                            by={
                                "thread_id": storage_thread_id,
                                "checkpoint_ns": row["checkpoint_ns"],
                                "checkpoint_id": row["checkpoint_id"],
                                "task_id": row["task_id"],
                                "idx": row["idx"],
                            },
                        )
                    except (
                        Exception
                    ) as exc:  # prawduct:allow prawduct/broad-except -- names the row, then re-raises unchanged in type
                        exc.add_note(
                            f"writing pending write ns={row['checkpoint_ns']!r} id={row['checkpoint_id']!r} "
                            f"task={row['task_id']!r} idx={row['idx']!r}"
                        )
                        raise
                    rewritten += 1
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        return rewritten

    async def _evict_anonymized(self, thread_id: str, storage_thread_id: str, *, customer: UUID | None) -> bool:
        """evict an anonymized thread's cached bundles, RAISING on failure.

        :param thread_id: the thread as the caller knows it
        :ptype thread_id: str
        :param storage_thread_id: its stored id
        :ptype storage_thread_id: str
        :param customer: the resolved customer
        :ptype customer: UUID | None
        :return: whether every namespaced L2 bundle was swept (True when there is no L2)
        :rtype: bool
        :raises Exception: whatever a cache raises
        """
        swept = True
        if self._l1 is not None:
            await self._l1.delete(storage_thread_id)
        if self._l2 is not None:
            await self._l2.delete(self._l2_bucket, self.l2_key(thread_id, "", customer=customer))
            if isinstance(self._l2, CheckpointL2PrefixCache):
                await self._l2.delete_prefix(self._l2_bucket, f"{storage_thread_id}.")
            else:
                swept = False
        return swept

    # ------------------------------------------------------------------
    # Sync methods -- not supported (async-only application)
    # ------------------------------------------------------------------

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        """not supported. use :meth:`aget_tuple`.

        :param config: runnable config (ignored)
        :ptype config: RunnableConfig
        :return: never returns
        :rtype: CheckpointTuple | None
        :raises NotImplementedError: always
        """
        raise NotImplementedError(
            "ThreeTierCheckpointSaver is async-only. Use aget_tuple().",
        )

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        """not supported. use :meth:`alist`.

        :param config: runnable config (ignored)
        :ptype config: RunnableConfig | None
        :param filter: ignored
        :ptype filter: dict[str, Any] | None
        :param before: ignored
        :ptype before: RunnableConfig | None
        :param limit: ignored
        :ptype limit: int | None
        :return: never returns
        :rtype: Iterator[CheckpointTuple]
        :raises NotImplementedError: always
        """
        raise NotImplementedError(
            "ThreeTierCheckpointSaver is async-only. Use alist().",
        )

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        """not supported. use :meth:`aput`.

        :param config: runnable config (ignored)
        :ptype config: RunnableConfig
        :param checkpoint: ignored
        :ptype checkpoint: Checkpoint
        :param metadata: ignored
        :ptype metadata: CheckpointMetadata
        :param new_versions: ignored
        :ptype new_versions: ChannelVersions
        :return: never returns
        :rtype: RunnableConfig
        :raises NotImplementedError: always
        """
        raise NotImplementedError(
            "ThreeTierCheckpointSaver is async-only. Use aput().",
        )

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        """not supported. use :meth:`aput_writes`.

        :param config: runnable config (ignored)
        :ptype config: RunnableConfig
        :param writes: ignored
        :ptype writes: Sequence[tuple[str, Any]]
        :param task_id: ignored
        :ptype task_id: str
        :param task_path: ignored
        :ptype task_path: str
        :return: never returns
        :rtype: None
        :raises NotImplementedError: always
        """
        raise NotImplementedError(
            "ThreeTierCheckpointSaver is async-only. Use aput_writes().",
        )

    def delete_thread(self, thread_id: str) -> None:
        """not supported. use :meth:`adelete_thread`.

        :param thread_id: conversation/thread identifier (ignored)
        :ptype thread_id: str
        :return: never returns
        :rtype: None
        :raises NotImplementedError: always
        """
        raise NotImplementedError(
            "ThreeTierCheckpointSaver is async-only. Use adelete_thread().",
        )

    def prune(self, thread_ids: Sequence[str], *, strategy: str = "keep_latest") -> None:
        """not supported. use :meth:`aprune`.

        :param thread_ids: ignored
        :ptype thread_ids: Sequence[str]
        :param strategy: ignored
        :ptype strategy: str
        :return: never returns
        :rtype: None
        :raises NotImplementedError: always
        """
        raise NotImplementedError(
            "ThreeTierCheckpointSaver is async-only. Use aprune().",
        )
