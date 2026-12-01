"""the L3 tables the durable coordination primitives keep their state in.

One table per kind of state, each keyed ``(purpose, key)``:

- ``coordination_counters`` -- windowed attempt counts (write-behind);
- ``coordination_claims`` -- idempotency claims and their stored outcome (write-behind);
- ``coordination_revocations`` -- standing revocations, with the moment revoked from
  (synchronous, negative-cached: nearly every check is of a key nobody revoked);
- ``coordination_redemptions`` -- single-use redemptions, the durable ledger shape
  (synchronous);
- ``coordination_ledger_accounts`` -- a budget ledger's accounts: spend, open reservations and
  orphaned ones (synchronous, never expiring);
- ``coordination_documents`` -- versioned JSON documents swapped by compare-and-set (synchronous,
  never expiring).

**Why ``purpose`` is in the key rather than the table name.** Each primitive used to name a KV
bucket, and one process builds many of them: identity-core holds three attempt counters and
identity-edge seven route throttles, each formerly its own bucket. A collection is registered per
table, so a table per bucket would mean seven collections over seven tables for one process, and
seven migrations for a consumer to apply. ``purpose`` carries what the bucket name carried, the
rows stay separated by it, and one shared collection serves every instance
(:func:`coordination_collection`).

**Which tiers are optional depends on what the primitive promises.** identity-edge has no L3 by
design and no database credential; a counter there runs L1+L2 and still throttles across
replicas, because a counter's worst case without durability is a lost increment. A registry with
no L2 (scriob's control plane today) runs L1+L3, correct within one process but counting per
replica. Neither is refused for a counter -- refusing would take a degraded throttle offline
rather than leaving it weaker -- though a missing L3 is logged once per table, since the
deliberate case and a wiring gap look identical from outside and only the log tells them apart.

**A primitive whose contract is exactly-once refuses a registry with no L2**
(:meth:`CoordinationCollection.require_l2_fence`): the compare-and-swap IS that guarantee, and
without L2 two replicas can both be told they were first. That is ``RedemptionLedger``,
``IdempotencyKeyStore`` and ``BudgetLedger`` today.

**The compare-and-swap tables carry the swap's order** (``l2_epoch``, ``l2_revision``;
:func:`~threetears.core.collections.schema_backed.l2_order_columns`). Counters, claims,
redemptions, ledger accounts and documents are mutated only through ``l2_cas_mutate``, whose L3
persists are fenced on that order so a late persist of an earlier winner cannot overwrite a later
one; ``l2_cas_mutate`` refuses a table without them. Revocations are written through
``save_entity`` and carry none. Coordination migration v002 adds the columns to tables v001
created before them; the ledger tables are created with them by v004.
"""

from __future__ import annotations

from threetears.core.collections.generation import WRITE_GENERATION

import hashlib
import time
from datetime import UTC, datetime, timedelta
from collections.abc import Callable
from typing import Any, ClassVar, Final, Literal, TypeVar

from asyncpg import PostgresError
from sqlalchemy import MetaData

from threetears.core.collections.base import CasMutation
from threetears.core.collections.epoch_change import key_text
from threetears.core.collections.flush import WriteBuffer
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.schema_backed import (
    BIGINT_TYPE,
    BOOL_TYPE,
    BYTES_TYPE,
    DATETIMETZ_TYPE,
    INT_TYPE,
    STRING_TYPE,
    Column,
    Index as SchemaIndex,
    SchemaBackedCollection,
    TableSchema,
    l2_order_columns,
)
from threetears.core.config import CoreConfig, DefaultCoreConfig
from threetears.core.coordination.flusher import PeriodicFlusher
from threetears.core.data.schema import ColumnDef, IndexDef as DdlIndexDef, TableDef
from threetears.core.entities.base import BaseEntity
from threetears.core.exceptions import DataLayerUnavailableError, L2ScopeNotConfiguredError
from threetears.core.backends.protocol import GoneMarkingStore
from threetears.core.ddl.row_epoch import ROW_STAMPED, bucket_epoch_index_name
from threetears.core.keyed.deletes import delete_before
from threetears.core.keyed.page import keyset_page
from threetears.interfaces.keyed.filters import Fragment
from threetears.interfaces.keyed.page import Sort
from threetears.nats.errors import KvError
from threetears.observe import get_logger
from threetears.core.tenancy import TENANT_BY_SCHEMA
from threetears.core.eviction import Declared, Policy

__all__ = [
    "COORDINATION_TABLE_SCHEMAS",
    "LEDGER_TABLE_SCHEMAS",
    "STORAGE_FAILURES",
    "CoordinationClaimsCollection",
    "CoordinationCollection",
    "CoordinationCountersCollection",
    "CoordinationDocumentsCollection",
    "CoordinationLedgerAccountsCollection",
    "CoordinationRedemptionsCollection",
    "CoordinationRevocationsCollection",
    "CoordinationRow",
    "coordination_collection",
    "replay_anchor_metadata",
    "table_def_for",
]

log = get_logger(__name__)

#: what a coordination primitive means by "storage failed", and so what a ``fail_open`` primitive
#: may degrade on. Deliberately a named set rather than ``Exception``: an outage is a reason to
#: stop throttling for a moment, and a wiring or programming error is not, so the second kind
#: still propagates rather than silently admitting every caller.
#:
#: ``KvError`` is L2; ``DataLayerUnavailableError`` is the framework's L3-down signal;
#: ``PostgresError`` covers a direct asyncpg pool; the builtins cover a socket, a DNS failure and
#: a timeout wherever the backend does not wrap them.
STORAGE_FAILURES: Final[tuple[type[Exception], ...]] = (
    KvError,
    DataLayerUnavailableError,
    PostgresError,
    ConnectionError,
    TimeoutError,
    OSError,
)

#: how long a recorded absence may answer on the revocation table. The generation stamp is what makes an
#: absence correct, and it is event-driven: every check reads the table's current generation and drops an
#: absence stamped under an older one, so a revocation on any replica ends it at the next check whatever this
#: age. The age bounds only a revocation that committed and then never advanced the generation, which the
#: writer's backstop (:mod:`threetears.core.collections.lost_writes`) announces again from the change notes: a
#: failed advance within its retry, a dead writer's within its heartbeat's stale time. So it is sized to the checks it saves, not to that window: fifteen minutes, a
#: session's refresh cadence, where the 60 s it was let nearly every refresh's check find its absence gone and
#: ask L3. A consumer that runs no backstop shortens it on a subclass (``negative_cache_max_age``).
_REVOCATION_NEGATIVE_CACHE_SECONDS: Final = 15 * 60.0

#: how often one process sweeps a table's expired rows, and how many it removes per statement.
#: The sweep is table-size hygiene: every read already treats an expired row as absent.
_SWEEP_INTERVAL_SECONDS: Final = 300.0
_SWEEP_BATCH: Final = 1_000


#: so :func:`coordination_collection` returns the class it was asked for, and a consumer's
#: lifecycle calls on it stay checked.
_CollectionT = TypeVar("_CollectionT", bound="CoordinationCollection")


class CoordinationRow(BaseEntity):
    """one coordination row; addressed by its collection's ``(purpose, key)``."""

    primary_key_field: str = "key"


def _common_columns() -> list[Column]:
    """the columns every coordination table carries.

    :return: purpose, key, expiry and the two timestamps
    :rtype: list[Column]
    """
    return [
        Column("purpose", STRING_TYPE, immutable=True),
        Column("key", STRING_TYPE, immutable=True),
        Column("expires_at", DATETIMETZ_TYPE, nullable=True),
        Column("date_created", DATETIMETZ_TYPE, immutable=True),
        Column("date_updated", DATETIMETZ_TYPE, nullable=True),
    ]


class CoordinationCollection(SchemaBackedCollection[CoordinationRow]):
    """shared behaviour of the coordination tables: the composite key, the flusher, the sweep.

    Public because it is the type a consumer holds: the lifecycle a process must drive
    (:meth:`ensure_flushing`, :meth:`aclose`) and the hygiene it may drive (:meth:`sweep_expired`)
    live here, so a wave-2 consumer annotating the collection it got from
    :func:`coordination_collection` would otherwise have to import a private name across packages
    or fall back to ``Any`` and lose checking on exactly those calls.

    Each table lives among its owner's tables, in the owner's own schema, so each schema declares
    ``tenancy=TENANT_BY_SCHEMA``: the class reads it from there, and so does an owner that declares
    :data:`COORDINATION_TABLE_SCHEMAS` among its tables.
    """

    primary_key_column: str | tuple[str, ...] = ("purpose", "key")
    # save_to_store below only answers for a registry with no L3; every row it writes goes
    # through the generated statement, so a row is completed as that statement stores it.
    stores_through_generated_sql: ClassVar[bool | None] = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """build the collection and arm its first sweep.

        :param args: positional args forwarded to :class:`SchemaBackedCollection`
        :ptype args: Any
        :param kwargs: keyword args forwarded to :class:`SchemaBackedCollection`
        :ptype kwargs: Any
        :return: nothing
        :rtype: None
        """
        super().__init__(*args, **kwargs)
        self._next_expiry_sweep = 0.0
        self._flusher: PeriodicFlusher | None = None
        self._warned_no_durable_tier = False
        # a deployment with no L3 keeps coordination state on L2 alone: a write L2 refused is a
        # write that did not happen (save_to_store has nothing to write to), so it must raise.
        self.l2_is_the_store = self.l3_pool is None
        if self._l1 is not None:
            # These tables are the framework's, not the consumer's, so nothing else declares them
            # to L1. Initialising here is the same move the absent-marker table makes, and it is
            # what lets a consumer wire a coordination primitive without knowing our schema.
            self._l1.initialize(self.schema.to_sqlalchemy_table(MetaData()).metadata)

    @property
    def write_buffer(self) -> WriteBuffer | None:
        """the buffer this collection's deferred L3 writes wait in, when it defers them.

        :return: the write buffer, or ``None``
        :rtype: WriteBuffer | None
        """
        return self._write_buffer

    async def l2_cas_mutate(
        self,
        entity_id: Any,
        mutate: Callable[[dict[str, Any] | None], tuple[Literal["upsert", "delete", "noop"], dict[str, Any] | None]],
        *,
        max_retries: int = 8,
    ) -> CasMutation:
        """compare-and-swap, with this table's flusher armed and its sweep driven by the write.

        Both live here rather than in each primitive: they are the collection's own invariants,
        and a wave-2 primitive that forgot either would buffer rows nothing ever flushed -- the
        silent durability loss write-behind exists to bound -- or grow a table for a 400-day ttl
        with nothing saying so. The sweep is self-throttled and failure-contained
        (:meth:`sweep_expired_if_due`), so driving it from every write path costs a monotonic
        clock read per write outside its interval.

        :param entity_id: pk value or tuple of pk values in declared order
        :ptype entity_id: Any
        :param mutate: the mutation callback, as :meth:`BaseCollection.l2_cas_mutate` documents
        :ptype mutate: Callable[[dict[str, Any] | None], tuple[Literal["upsert", "delete", "noop"], dict[str, Any] | None]]
        :param max_retries: how many compare-and-swap rounds to allow
        :ptype max_retries: int
        :return: what the mutation did
        :rtype: CasMutation
        """
        outcome = await super().l2_cas_mutate(entity_id, mutate, max_retries=max_retries)
        self.ensure_flushing()
        await self.sweep_expired_if_due()
        return outcome

    async def save_entity(self, entity: BaseEntity, *, conn: Any = None) -> None:
        """save, with this table's flusher armed and its sweep driven by the write.

        :param entity: the entity to persist
        :ptype entity: BaseEntity
        :param conn: optional backend connection the L3 write joins
        :ptype conn: Any
        :return: nothing
        :rtype: None
        """
        await super().save_entity(entity, conn=conn)
        self.ensure_flushing()
        await self.sweep_expired_if_due()

    def ensure_flushing(self) -> None:
        """start this collection's periodic flusher, once, if it defers L3 writes.

        Armed by this collection's own write paths above, so a primitive cannot forget it.
        Public because a consumer wiring a collection outside those paths may still need it.

        :return: nothing
        :rtype: None
        """
        if self.write_buffer is None or self.l3_pool is None:
            return
        if self._flusher is None:
            self._flusher = PeriodicFlusher(self.write_buffer, self._registry)
        self._flusher.ensure_running()

    async def aclose(self) -> None:
        """stop the flusher and flush what is still buffered.

        :return: nothing
        :rtype: None
        """
        flusher = self._flusher
        self._flusher = None
        if flusher is not None:
            await flusher.aclose()

    async def save_to_store(
        self, data: dict[str, Any], original_timestamp: datetime | None = None, *, conn: Any = None
    ) -> int:
        """persist to L3, or report success when this deployment has no L3.

        A coordination collection with no L3 is a supported wiring, not a broken one:
        identity-edge holds no database by design and still throttles across its replicas on L2.
        The generated path returns 0 rows when there is no durable store, and ``save_entity``
        reads 0 as a failed insert -- so a row written by an edge replica raised rather than
        landing. Reporting the write as done is the truth here: there was nothing to write to.

        :param data: row payload keyed by column name
        :ptype data: dict[str, Any]
        :param original_timestamp: pre-mutation CAS fence value
        :ptype original_timestamp: datetime | None
        :param conn: optional backend connection the write joins
        :ptype conn: Any
        :return: rows affected, or 1 when this collection has no L3
        :rtype: int
        """
        if self.l3_pool is None:
            self._warn_no_durable_tier_once()
            return 1
        return await super().save_to_store(data, original_timestamp, conn=conn)

    def _warn_no_durable_tier_once(self) -> None:
        """say once per table that this process is keeping coordination state without L3.

        Running without L3 is deliberate in one deployment (identity-edge holds no database) and
        a wiring mistake everywhere else, and the two are indistinguishable from the outside: the
        writes succeed either way and the state simply does not survive a broker restart. One line
        per table per process is what tells an operator which one they are looking at. Once,
        because this sits on the write path of a throttle.

        :return: nothing
        :rtype: None
        """
        if self._warned_no_durable_tier:
            return
        self._warned_no_durable_tier = True
        log.warning(
            "coordination state has no durable tier on this registry; it lives in L1 and L2 only "
            "and a broker restart loses it. Deliberate for a process with no database "
            "(identity-edge); a wiring gap anywhere else",
            extra={"extra_data": {"table": self.table_name}},
        )

    def l2_key(self, entity_id: Any) -> str:
        """the L2 key for one ``(purpose, key)`` pair, digested so neither half can bleed.

        :meth:`BaseCollection.l2_key` joins pk values with ``"_"`` and keeps the result verbatim
        when it is grammar-safe, and its docstring names the precondition that makes that sound:
        a caller introducing underscore-bearing grammar-safe pk values must escape or override.
        These tables break it. ``purpose`` is caller-chosen and ``key`` is caller-supplied, and
        :class:`~threetears.core.coordination.idempotency.IdempotencyKeyStore` deliberately does
        not digest its key, so ``("jobs", "user_42")`` and ``("jobs_user", "42")`` would join to
        one L2 key while staying distinct rows in L1 and L3. Two stores whose purposes are
        prefix-related would then share an L2 entry and answer each other's callers.

        Digesting unconditionally, over the same ``\\x1f`` join
        :meth:`BaseCollection._absent_marker_key` uses, removes the ambiguity rather than
        documenting it: the separator cannot occur in either half.

        :param entity_id: pk value or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: grammar-safe nats KV key, scoped by principal and table name
        :rtype: str
        :raises L2ScopeNotConfiguredError: when the registry carries no ``kv_key_scope``
        """
        scope = self._registry.kv_key_scope
        if scope is None:
            raise L2ScopeNotConfiguredError(
                f"{self.table_name}: no kv_key_scope on this collection's registry, so its L2 "
                f"keys would carry no principal segment. wire it with "
                f"registry.configure(kv_key_scope=threetears.nats.kv_key_scope_for(...))"
            )
        body = "\x1f".join(key_text(v) for v in self.normalize_pk(entity_id))
        return f"{scope}.{self.table_name}.{hashlib.sha256(body.encode('utf-8')).hexdigest()}"

    @property
    def entity_class(self) -> type[CoordinationRow]:
        """the entity every coordination table holds.

        :return: the row type
        :rtype: type[CoordinationRow]
        """
        return CoordinationRow

    @property
    def table_name(self) -> str:
        """the table this collection reads and writes.

        :return: the declared schema's name
        :rtype: str
        """
        return self.schema.name

    def require_l2_fence(self, primitive: str) -> None:
        """refuse a primitive whose contract is exactly-once when nothing fences it.

        ``l2_cas_mutate`` is a compare-and-swap against L2, and with no L2 client it degrades to a
        plain read-modify-write through L1 and L3. That is fine for a counter, which loses at worst
        an increment -- and wrong for a claim or a redemption, whose whole contract is that exactly
        one caller across every replica is told it was first: two replicas that both read absent
        would both be told "created", because the L3 upsert resolves the conflict instead of
        refusing it.

        Refused at construction rather than logged, on the same reasoning
        ``BaseCollection._refuse_unsound_negative_cache`` uses: a guarantee that quietly does not
        hold is worse than a process that will not start.

        :param primitive: the primitive's name, for the message
        :ptype primitive: str
        :return: nothing
        :rtype: None
        :raises ValueError: when this collection has no L2 client
        """
        if self._nats_client is None:
            raise ValueError(
                f"{primitive} needs an L2 client: its exactly-once guarantee is a compare-and-swap "
                f"against L2, and without one two replicas can both be told they were first. Pass a "
                f"registry configured with l2_client= (and a kv_key_scope), or use a primitive whose "
                f"contract survives a single-process fence"
            )

    async def sweep_expired(self, *, now: datetime | None = None, batch: int = _SWEEP_BATCH) -> int:
        """delete rows whose expiry has passed from L3, in one bounded statement.

        Hygiene only, and deliberately not a scheduled job: identity runs no scheduler and survey
        pods take none by design, so a scheduled sweep would have no home in half the consumers.
        Correctness never waits on it -- an expired row is already absent to every read at every
        tier -- so concurrent sweepers just delete rows the other already deleted, and no
        singleton is needed.

        **L1 and L2 reclaim themselves, by different means.** L1 drops an expired row when it is
        read. L2 carries the row's own expiry as a server-side lifetime on every write
        (:meth:`BaseCollection._l2_entry_lifetime`), so the broker removes the entry without
        being asked. This statement is the third tier only.

        **The rows it deletes are settled in every cache, like any other write.** Each page is
        :func:`~threetears.core.keyed.delete_before` inside this collection's
        :meth:`~threetears.core.collections.base.BaseCollection.bypassing_write`: the keys the
        ``DELETE`` returns are evicted from L1 and L2 and the eviction broadcast (a switched-on
        collection's write generation advances). An expired row already reads as absent, but no
        cache may hold a row the store deleted (the trust-epoch rule), so the sweep does not argue
        its way out of settling them.

        Raises on a storage failure, so a caller sweeping deliberately sees it;
        :meth:`sweep_expired_if_due`, which this collection's write paths drive, contains it.

        :param now: the moment to compare against, for tests; defaults to now
        :ptype now: datetime | None
        :param batch: the most rows to delete in one statement
        :ptype batch: int
        :return: rows deleted, or 0 when this collection has no L3 or its rows never expire
        :rtype: int
        :raises threetears.core.exceptions.DataLayerUnavailableError: on an L3 failure, and
            whatever else the backend raises
        """
        if self.l3_pool is None or self.expires_at_column is None:
            # a table whose rows never expire has nothing for this statement to find.
            return 0
        cutoff = now or datetime.now(UTC)
        table = self.table_name
        if self.schema.stamps_epoch:
            rows = await self._mark_expired_gone(cutoff, int(batch))
            log.info(
                "coordination expiry sweep",
                extra={"extra_data": {"table": table, "rows_deleted": rows, "cutoff": cutoff.isoformat()}},
            )
            return rows
        # the expired rows, oldest first, found through the table's expiry index (each names this sweep its purpose);
        # one page a sweep: the throttle (sweep_expired_if_due) runs it again after the interval
        swept = await delete_before(
            self.schema.name,
            collection=self,
            key=("purpose", "key"),
            column="expires_at",
            before=cutoff,
            page=int(batch),
            most_pages=1,
        )
        rows = swept.deleted
        # Logged even at zero: an operator looking at a growing table needs to tell "sweeping,
        # nothing expired" from "never sweeping" and from "sweeping and failing".
        log.info(
            "coordination expiry sweep",
            extra={"extra_data": {"table": table, "rows_deleted": rows, "cutoff": cutoff.isoformat()}},
        )
        return rows

    async def _mark_expired_gone(self, cutoff: datetime, batch: int) -> int:
        """one page of a stamped table's expired rows marked gone in place, never deleted (append-only L3, decision
        2: a real delete leaves nothing for a restore to find): the oldest ``batch`` live rows whose expiry has passed,
        read through the table's expiry index (a keyed page, its live rows alone), each marked gone by the store's
        ``mark_gone`` (one keyed ``UPDATE``, its epoch risen past a fresh stamp) inside :meth:`bypassing_write`, so
        every cache of them is settled as a deleted row's is. Quiet-time cleanup removes a gone row once it is below
        the restore window (``stamped_cleanup.clear_stamped_gone``).

        :param cutoff: the moment to compare expiries against
        :ptype cutoff: datetime
        :param batch: the most rows to mark in one statement
        :ptype batch: int
        :return: the rows marked gone
        :rtype: int
        :raises ValueError: when the store cannot mark a key gone
        """
        page = await keyset_page(
            self.required_l3_pool,
            self.schema.name,
            columns=("purpose", "key", "expires_at"),
            by={},
            where=[Fragment('"expires_at" < $1', (cutoff,))],
            order=[Sort("expires_at"), Sort("purpose"), Sort("key")],
            limit=batch,
            records=True,
        )
        keys = [(row["purpose"], row["key"]) for row in page.rows]
        if not keys:
            return 0
        store = self._durable_store()
        if not isinstance(store, GoneMarkingStore):
            raise ValueError(f"{self.table_name}: a stamped table's sweep marks keys gone, and its store cannot")
        async with self.bypassing_write(*keys):
            await store.mark_gone(
                self.schema.name,
                keys,
                epoch=CallerTransaction.stamp_for(None, self.table_name),
                scope=None,
                max_rows=batch,
                conn=None,
            )
        return len(keys)

    async def sweep_expired_if_due(self) -> int:
        """run :meth:`sweep_expired` at most once per interval in this process, failures contained.

        Driven by this collection's own write paths (:meth:`l2_cas_mutate`, :meth:`save_entity`),
        so a failed sweep must not fail the throttle or claim that triggered it: table-size
        hygiene the docstring above says correctness never waits on cannot be what denies a
        login. The interval stamp is advanced before the statement runs, so a failing sweep
        self-throttles to one attempt per interval.

        :return: rows deleted, 0 when the interval has not elapsed or the sweep failed
        :rtype: int
        """
        now = time.monotonic()
        if now < self._next_expiry_sweep:
            return 0
        self._next_expiry_sweep = now + _SWEEP_INTERVAL_SECONDS
        try:
            return await self.sweep_expired()
        except STORAGE_FAILURES as exc:
            log.warning(
                "coordination expiry sweep failed; retrying after the interval",
                extra={
                    "extra_data": {
                        "table": self.table_name,
                        "error": f"{type(exc).__name__}: {exc}",
                        "interval_seconds": _SWEEP_INTERVAL_SECONDS,
                    }
                },
            )
            return 0


class CoordinationCountersCollection(CoordinationCollection):
    """windowed attempt counts: many increments, each cheap, none worth an L3 write on its own."""

    l3_write_policy: ClassVar[Literal["synchronous", "write_behind"] | None] = "write_behind"
    expires_at_column: ClassVar[str | None] = "expires_at"
    schema = TableSchema(
        name="coordination_counters",
        tenancy=TENANT_BY_SCHEMA,
        primary_key=("purpose", "key"),
        columns=[
            *_common_columns(),
            # the count within the live window, and when that window opened. The window is
            # anchored at its first attempt, not refreshed per write, so a steady stream of
            # attempts cannot extend it.
            Column("count", INT_TYPE),
            Column("window_start", DATETIMETZ_TYPE),
            # mutated only through l2_cas_mutate, whose L3 persists are fenced on this order.
            *l2_order_columns(),
        ],
        cas_column="date_updated",
        indexes=(
            SchemaIndex(
                "idx_coordination_counters_expiry_range",
                "expires_at",
                asc=("expires_at",),
                # the sweep's delete, and a stamped table's page of expired rows it marks gone (_mark_expired_gone,
                # reached for whichever coordination table is ROW_STAMPED)
                purpose=(
                    "packages/core/src/threetears/core/coordination/tables.py::CoordinationCollection.sweep_expired",
                    "packages/core/src/threetears/core/coordination/tables.py::CoordinationCollection._mark_expired_gone",
                ),
                plan_test="packages/core/tests/integration/test_coordination_expiry_plans.py"
                "::test_each_expiry_sweep_finds_its_rows_through_its_expiry_index",
            ),
        ),
        l1_eviction=Declared(Policy.KEEP, "written behind: an L1 row may hold an increment L3 has not got yet"),
    )


class CoordinationClaimsCollection(CoordinationCollection):
    """idempotency claims: the claim itself, and the outcome a retry must be given back."""

    l3_write_policy: ClassVar[Literal["synchronous", "write_behind"] | None] = "write_behind"
    expires_at_column: ClassVar[str | None] = "expires_at"
    schema = TableSchema(
        name="coordination_claims",
        tenancy=TENANT_BY_SCHEMA,
        primary_key=("purpose", "key"),
        columns=[
            *_common_columns(),
            Column("status", STRING_TYPE),
            Column("result", BYTES_TYPE, nullable=True),
            Column("error", STRING_TYPE, nullable=True),
            # opaque caller bytes attached at claim time (a request-body hash, typically), kept
            # for the record's whole life so a caller told "exists" can tell the same request
            # from a different one reusing the key.
            Column("claim_metadata", BYTES_TYPE, nullable=True),
            Column("date_claimed", DATETIMETZ_TYPE, immutable=True),
            Column("date_completed", DATETIMETZ_TYPE, nullable=True),
            # mutated only through l2_cas_mutate, whose L3 persists are fenced on this order.
            *l2_order_columns(),
        ],
        cas_column="date_updated",
        indexes=(
            SchemaIndex(
                "idx_coordination_claims_expiry_range",
                "expires_at",
                asc=("expires_at",),
                # the sweep's delete, and a stamped table's page of expired rows it marks gone (_mark_expired_gone,
                # reached for whichever coordination table is ROW_STAMPED)
                purpose=(
                    "packages/core/src/threetears/core/coordination/tables.py::CoordinationCollection.sweep_expired",
                    "packages/core/src/threetears/core/coordination/tables.py::CoordinationCollection._mark_expired_gone",
                ),
                plan_test="packages/core/tests/integration/test_coordination_expiry_plans.py"
                "::test_each_expiry_sweep_finds_its_rows_through_its_expiry_index",
            ),
        ),
        l1_eviction=Declared(Policy.KEEP, "written behind: an L1 row may hold a claim L3 has not got yet"),
    )


class CoordinationRevocationsCollection(CoordinationCollection):
    """standing revocations: read on nearly every request, written rarely, and absence is the
    common answer -- which is what negative caching is for."""

    l3_write_policy: ClassVar[Literal["synchronous", "write_behind"] | None] = "synchronous"
    expires_at_column: ClassVar[str | None] = "expires_at"
    negative_cache_max_age: ClassVar[timedelta | None] = timedelta(seconds=_REVOCATION_NEGATIVE_CACHE_SECONDS)
    schema = TableSchema(
        name="coordination_revocations",
        tenancy=TENANT_BY_SCHEMA,
        write_generation=WRITE_GENERATION,
        # one row a key, carrying its last write's epoch (append-only L3, decision 3): a restore of a lost change log
        # reads its rows stamped since X a bucket at a time, and an expiry sweep marks a row gone in place
        # (sweep_expired), so the restore hears it. Stamped, not versioned: a revocation is written in place (its
        # moment moved on), a key at a time, by no writer that takes a scope's turn. Coordination v007 stamps it
        row_epoch=ROW_STAMPED,
        primary_key=("purpose", "key"),
        columns=[
            *_common_columns(),
            # the moment the key is revoked FROM: a session that started before it is denied, one
            # that starts after it is a legitimate new session. So the check is a comparison, not
            # a membership test.
            Column("revoked_at", DATETIMETZ_TYPE),
        ],
        cas_column="date_updated",
        indexes=(
            SchemaIndex(
                "idx_coordination_revocations_expiry_range",
                "expires_at",
                asc=("expires_at",),
                # the sweep's delete, and a stamped table's page of expired rows it marks gone (_mark_expired_gone,
                # reached for whichever coordination table is ROW_STAMPED)
                purpose=(
                    "packages/core/src/threetears/core/coordination/tables.py::CoordinationCollection.sweep_expired",
                    "packages/core/src/threetears/core/coordination/tables.py::CoordinationCollection._mark_expired_gone",
                ),
                plan_test="packages/core/tests/integration/test_coordination_expiry_plans.py"
                "::test_each_expiry_sweep_finds_its_rows_through_its_expiry_index",
            ),
        ),
        l1_eviction=Declared(
            Policy.EVICTABLE, "synchronous writes; rows cached on a read by key; a miss reads L2/L3 and refills"
        ),
    )


class CoordinationRedemptionsCollection(CoordinationCollection):
    """single-use redemptions: the durable ledger shape, where a second sighting is the answer.

    No L1 copy: a redemption is decided by L2's compare-and-swap and recorded in L3, and a row is
    almost never read again where it was written (a reuse reaches whichever replica it reaches). Held
    in L1, every row written stayed until its expiry, so a process's memory grew by one row per
    redemption (identity-core: one per token refresh, held 400 days). The replay anchor's read of its
    one row per purpose goes to L2, once per guard.
    """

    caches_in_l1: ClassVar[bool] = False

    l3_write_policy: ClassVar[Literal["synchronous", "write_behind"] | None] = "synchronous"
    expires_at_column: ClassVar[str | None] = "expires_at"
    schema = TableSchema(
        name="coordination_redemptions",
        tenancy=TENANT_BY_SCHEMA,
        primary_key=("purpose", "key"),
        # mutated only through l2_cas_mutate, whose L3 persists are fenced on this order.
        columns=[*_common_columns(), *l2_order_columns()],
        cas_column="date_updated",
        indexes=(
            SchemaIndex(
                "idx_coordination_redemptions_expiry_range",
                "expires_at",
                asc=("expires_at",),
                # the sweep's delete, and a stamped table's page of expired rows it marks gone (_mark_expired_gone,
                # reached for whichever coordination table is ROW_STAMPED)
                purpose=(
                    "packages/core/src/threetears/core/coordination/tables.py::CoordinationCollection.sweep_expired",
                    "packages/core/src/threetears/core/coordination/tables.py::CoordinationCollection._mark_expired_gone",
                ),
                plan_test="packages/core/tests/integration/test_coordination_expiry_plans.py"
                "::test_each_expiry_sweep_finds_its_rows_through_its_expiry_index",
            ),
        ),
        l1_eviction=Declared(
            Policy.EVICTABLE, "synchronous CAS writes; rows cached on a read by key; a miss reads L2/L3 and refills"
        ),
    )


class CoordinationLedgerAccountsCollection(CoordinationCollection):
    """a budget ledger's accounts: one row per ``(purpose, account)``.

    The row is the whole account -- what was spent, the reservations open on it and the ones the
    expiry sweep orphaned -- so "does this reservation fit under the budget" is decided by one
    compare-and-swap of one row, with no second table to keep in step. Open reservations are
    bounded by the calls in flight on one account, so the row stays small.

    **Synchronous, because the row is money.** A won swap is in L3 before the call returns, so a
    broker wipe loses no spend; the next swap on the key seeds from L3.

    **Never expiring.** An account is a period's record (the caller puts the period in the account
    string), kept as the history of what was spent.

    **No L1 copy.** Every mutation compare-and-swaps L2 and never reads L1; a read that answered
    from a stale L1 copy would report spend another replica had already moved past. So reads go to
    L2, which is the fence every replica writes through, as redemptions' do.

    **Money is text.** Each amount is a ``decimal.Decimal`` written as its string, and the two maps
    are JSON text with Decimal strings inside. Not ``NUMERIC``: a float anywhere between the row
    and the comparison would let a reservation through at the budget line. Not ``JSONB``: it
    reorders an object's keys, and the open map's order is the order the reservations were made,
    which the sweep reports in.
    """

    caches_in_l1: ClassVar[bool] = False

    l3_write_policy: ClassVar[Literal["synchronous", "write_behind"] | None] = "synchronous"
    schema = TableSchema(
        name="coordination_ledger_accounts",
        tenancy=TENANT_BY_SCHEMA,
        primary_key=("purpose", "key"),
        columns=[
            *_common_columns(),
            # money settled into the account, orphaned reservations included; a Decimal string.
            Column("spent", STRING_TYPE),
            # the sum of the open reservations' amounts, kept beside the map for an operator's query;
            # the map is the truth it is computed from on every write.
            Column("reserved", STRING_TYPE),
            # JSON: {reservation id: {"amount": Decimal string, "expires_at": ISO 8601}}, in the
            # order the reservations were made.
            Column("open_reservations", STRING_TYPE),
            # JSON: {reservation id: Decimal string}, the amount the sweep settled each one at.
            Column("orphaned", STRING_TYPE),
            # mutated only through l2_cas_mutate, whose L3 persists are fenced on this order.
            *l2_order_columns(),
        ],
        cas_column="date_updated",
    )


class CoordinationDocumentsCollection(CoordinationCollection):
    """versioned JSON documents: one row per ``(purpose, name)``, swapped by compare-and-set.

    A writer names the version it read and wins only if the row is still at it, so two processes
    moving one piece of shared state at once agree on one result. Synchronous and never expiring,
    for the reasons :class:`CoordinationLedgerAccountsCollection` gives, and with no L1 copy, so a
    version read here is the one L2 last swapped in. The document is JSON text: the caller's
    document comes back exactly as written, key order included.
    """

    caches_in_l1: ClassVar[bool] = False

    l3_write_policy: ClassVar[Literal["synchronous", "write_behind"] | None] = "synchronous"
    schema = TableSchema(
        name="coordination_documents",
        tenancy=TENANT_BY_SCHEMA,
        primary_key=("purpose", "key"),
        columns=[
            *_common_columns(),
            # 1 on the first write, one more on each later one; an absent row is version 0.
            Column("version", BIGINT_TYPE),
            Column("document", STRING_TYPE),
            # mutated only through l2_cas_mutate, whose L3 persists are fenced on this order.
            *l2_order_columns(),
        ],
        cas_column="date_updated",
    )


#: the tables coordination migration v001 creates and v002 gives the order columns, in that order.
#: Closed: v002 alters every table here that declares the order, so a table added here would be
#: altered by an install still running v002 before anything had created it. A later table goes in
#: a tuple of its own, created by a migration of its own.
COORDINATION_TABLE_SCHEMAS: Final[tuple[TableSchema, ...]] = (
    CoordinationCountersCollection.schema,
    CoordinationClaimsCollection.schema,
    CoordinationRevocationsCollection.schema,
    CoordinationRedemptionsCollection.schema,
)

#: the budget ledger's tables, which coordination migration v008 creates. A consumer that declares
#: the coordination tables in its data section instead of migrating declares these too.
LEDGER_TABLE_SCHEMAS: Final[tuple[TableSchema, ...]] = (
    CoordinationLedgerAccountsCollection.schema,
    CoordinationDocumentsCollection.schema,
)


#: collection column-type tag -> the DDL type the SQL builder names. Only the tags these tables
#: use; an unmapped tag raises rather than guessing a column type into a security table.
_DDL_TYPES: Final[dict[str, str]] = {
    BOOL_TYPE: "boolean",
    STRING_TYPE: "text",
    INT_TYPE: "integer",
    BIGINT_TYPE: "bigint",
    BYTES_TYPE: "bytea",
    DATETIMETZ_TYPE: "timestamptz",
}


def replay_anchor_metadata() -> "MetaData":
    """the coordination tables a tool pod needs for its replay anchor, as SQLAlchemy metadata.

    **Only a registry with an L3 tier needs this declared.** ``ToolServerBootstrap`` builds a
    :class:`~threetears.core.coordination.replay_anchor.CollectionReplayAnchor` for every
    tool-pod principal (a pod whose id is a ``tool_pods.id`` uuid, not an in-process pod riding
    its agent's connection), over the pod's L1 + L2 stack; that stack has no L3 tier, and the
    collection creates its own L1 table, so a tool pod declares nothing. A consumer whose
    registry DOES carry L3 must have ``coordination_redemptions`` in that schema: without it
    every anchor read raises ``relation "coordination_redemptions" does not exist``, which the
    guard treats as "cannot tell" and answers conservatively -- silently keeping the very
    cold-start refusal the anchor exists to remove.

    **Only the table the anchor uses**, rather than every coordination table. The other three
    back primitives a tool pod does not run, and a declaration is what the Hub CREATES from --
    so declaring them would put three unused tables in every pod's schema forever. It would
    also drag `coordination_claims`'s ``BYTEA`` columns through each pod's own
    SQLAlchemy-to-Hub type mapping, which several pods do not have and should not need.

    :return: metadata carrying ``coordination_redemptions`` alone
    :rtype: sqlalchemy.MetaData
    """
    metadata = MetaData()
    CoordinationRedemptionsCollection.schema.to_sqlalchemy_table(metadata)
    return metadata


def table_def_for(schema: TableSchema) -> TableDef:
    """render one collection's declared schema as the DDL definition that creates it.

    One declaration, two readers: the collection reads the :class:`TableSchema` and the migration
    creates what this returns, so the table a consumer migrates cannot drift from the table the
    collection reads.

    :param schema: the collection's declared schema
    :ptype schema: TableSchema
    :return: the DDL definition
    :rtype: TableDef
    :raises KeyError: when a column carries a type tag this renderer does not map
    :raises ValueError: when an index declares what the DDL definition cannot carry (``desc``,
        ``collate``, ``where``, ``using``, ``ops``, ``pg_with`` or ``nulls_not_distinct``), so the migration would create a different index
    """
    for index in schema.indexes:
        unrendered = [
            field
            for field, value in (
                ("desc", index.desc),
                ("collate", index.collate),
                ("where", index.where),
                ("using", index.using),
                ("ops", index.ops),
                ("pg_with", index.pg_with),
                ("nulls_not_distinct", index.nulls_not_distinct),
            )
            if value
        ]
        if unrendered:
            raise ValueError(
                f"table_def_for({schema.name!r}): index {index.name!r} declares {unrendered!r}, "
                "which the DDL definition cannot carry",
            )
    pk = schema.primary_key
    pk_columns = {pk} if isinstance(pk, str) else set(pk)
    # a stamped table's restore index is on its stored bucket, a generated column the DDL definition cannot carry:
    # coordination v007 adds the bucket, the index and its declaration (stamp_tables), to a table v001 just created as
    # to one an older run did
    restore_index = bucket_epoch_index_name(schema.name)
    return TableDef(
        name=schema.name,
        columns=[
            ColumnDef(
                name=column.name,
                column_type=_DDL_TYPES[column.column_type],
                nullable=column.nullable and column.name not in pk_columns,
                default=column.server_default,
                primary_key=column.name in pk_columns,
            )
            for column in schema.columns
        ],
        indexes=[
            DdlIndexDef(
                name=index.name,
                columns=list(index.columns),
                unique=index.unique,
                include=list(index.include),
                asc=list(index.asc),
            )
            for index in schema.indexes
            if index.name != restore_index
        ],
    )


def coordination_collection(
    registry: CollectionRegistry,
    collection_class: type[_CollectionT],
    config: CoreConfig | None = None,
    **kwargs: Any,
) -> _CollectionT:
    """return the one collection of its table on this registry, building it the first time.

    Every primitive over a table shares it. A process builds many primitives over one table (seven
    route throttles, seven revocation denylists), and the registry keys collections by table name,
    so building one per primitive would leave the registry holding only the last -- and the
    invalidation listener would then evict through a collection nobody else uses.

    :param registry: the registry to look in and register with
    :ptype registry: CollectionRegistry
    :param collection_class: which coordination collection is wanted; the return is typed as it
    :ptype collection_class: type[CoordinationCollection]
    :param config: core config forwarded on first construction; ``None`` uses the framework
        defaults, which each table's declared ``l3_write_policy`` overrides anyway
    :ptype config: CoreConfig | None
    :param kwargs: further keyword args forwarded on first construction (e.g. ``write_buffer``)
    :ptype kwargs: Any
    :return: the shared collection
    :rtype: CoordinationCollection
    :raises TypeError: when the registry already holds a different collection for that table
    """
    table = collection_class.schema.name
    existing = registry.get_collection(table)
    if existing is not None:
        if not isinstance(existing, collection_class):
            raise TypeError(
                f"table {table!r} is already registered on this registry as "
                f"{type(existing).__name__}, not {collection_class.__name__}"
            )
        return existing
    if (
        collection_class.l3_write_policy == "write_behind"
        and registry.get_l3_pool(table) is not None
        and "write_buffer" not in kwargs
    ):
        # a declared write-behind policy needs somewhere to wait, and the caller of a coordination
        # primitive has no reason to know that. The flusher that drains it is started by the
        # primitive's first write (see ``ensure_flushing``).
        kwargs["write_buffer"] = WriteBuffer()
    # the framework defaults are the right fallback: each coordination table declares its own
    # l3_write_policy, which overrides whatever flush strategy a consumer's config carries.
    # BaseCollection registers itself on construction, so nothing registers it here.
    return collection_class(registry, config or DefaultCoreConfig(), **kwargs)
