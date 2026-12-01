"""the budget ledger's L3 tables, which never expire.

- ``coordination_ledger_accounts`` -- a budget ledger's accounts: spend, open reservations and
  orphaned ones (synchronous, never expiring);
- ``coordination_documents`` -- versioned JSON documents swapped by compare-and-set (synchronous,
  never expiring).

Coordination collections keyed ``(purpose, key)`` like the tables of
:mod:`threetears.core.coordination.tables`, declared apart from them because their rows are records kept
for good: neither declares an ``expires_at_column``, so the expiry sweep
(:meth:`~threetears.core.coordination.tables.CoordinationCollection.sweep_expired`) never reads them,
and they carry no expiry index for it. Created by coordination migration v008.
"""

from __future__ import annotations

from typing import ClassVar, Final, Literal

from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema, l2_order_columns
from threetears.core.coordination.tables import CoordinationCollection, coordination_columns
from threetears.core.eviction import Declared, Policy
from threetears.core.tenancy import TENANT_BY_SCHEMA

__all__ = [
    "LEDGER_TABLE_SCHEMAS",
    "CoordinationDocumentsCollection",
    "CoordinationLedgerAccountsCollection",
]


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
            *coordination_columns(),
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
        l1_eviction=Declared(
            Policy.EVICTABLE,
            "no L1 copy (caches_in_l1 = False): reads and swaps go to L2; synchronous writes, so none waits in L1",
        ),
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
            *coordination_columns(),
            # 1 on the first write, one more on each later one; an absent row is version 0.
            Column("version", BIGINT_TYPE),
            Column("document", STRING_TYPE),
            # mutated only through l2_cas_mutate, whose L3 persists are fenced on this order.
            *l2_order_columns(),
        ],
        cas_column="date_updated",
        l1_eviction=Declared(
            Policy.EVICTABLE,
            "no L1 copy (caches_in_l1 = False): reads and swaps go to L2; synchronous writes, so none waits in L1",
        ),
    )


#: the budget ledger's tables, which coordination migration v008 creates. A consumer that declares
#: the coordination tables in its data section instead of migrating declares these too.
LEDGER_TABLE_SCHEMAS: Final[tuple[TableSchema, ...]] = (
    CoordinationLedgerAccountsCollection.schema,
    CoordinationDocumentsCollection.schema,
)
