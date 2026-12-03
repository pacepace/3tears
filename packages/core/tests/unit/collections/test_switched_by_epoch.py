"""a table switched on by the epoch it carries alone: no class here declares it.

A tool pod's own tables are declared by the pod's classes, which the hub never imports. The hub's broker and a lost
write's recovery read the switch off the database instead (the epoch the table carries, ``epoch BIGINT NOT NULL``;
the change-note row trigger until the ring retired, append-only L3 chunk 7, the write-mark trigger before it), and
key such a table's records by the schema it lives in, where its pods read them. What these hold:

- the catalogue read answers the tables of the schema that carry an epoch, and nothing for a trigger alone;
- ``advance_for_write`` given ``TENANT_BY_SCHEMA`` puts an undeclared table's records, rowless ones too, under the
  write's schema; without it they go on ``_all`` as before;

A recovery's records of such a table go under the one key its owner's reader reads (``_all``), asking no registry:
``test_lost_writes.py`` (``test_an_undeclared_pod_tables_bracket_is_one_record_under_the_owner_s_key_and_read_from_its_file``
and the tests beside it).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


from threetears.core.collections.epoch_change import ChangedRow
from threetears.core.collections.generation import advance_for_write
from threetears.core.collections.lost_writes import tables_switched_by_epoch
from threetears.core.ddl.row_epoch import EPOCH_COLUMN
from threetears.core.tenancy import TENANT_BY_SCHEMA, schema_tenant

_TABLE = "switched_by_trigger_only_rows"


class _Catalogue:
    """the catalogue as the lookup reads it: which tables of which schema carry the trigger."""

    def __init__(self, triggered: set[tuple[str, str]], epoch: set[tuple[str, str]] | None = None) -> None:
        self.triggered = triggered
        self.epoch = epoch or set()
        self.asked: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        self.asked.append((query, args))
        if "pg_attribute" in query:
            # the tables carrying the epoch column (threetears.core.ddl.epoch_catalog)
            schema, names, column = args
            assert column == EPOCH_COLUMN
            return [{"table_name": table} for s, table in sorted(self.epoch) if s == schema and table in names]
        raise AssertionError(f"only the epoch column is read: {query}")

    async def execute(self, query: str, *args: Any) -> str:
        return ""


class _Recorder:
    """a generation source that records each advance's change and its tenant."""

    def __init__(self) -> None:
        self.records: list[tuple[str, Sequence[ChangedRow] | None, bool, str | None]] = []

    async def current(self, table_name: str) -> str:
        return "inc:0"

    async def advance(self, table_name: str) -> str:
        return "inc:1"

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
    ) -> str:
        self.records.append((table_name, rows, keys_unknown, tenant))
        return f"inc:{len(self.records)}"


async def test_a_table_is_switched_on_by_its_epoch_alone_never_by_a_trigger() -> None:
    """Flips if "switched on" still means "carries the change-note trigger": the ring is retired (append-only L3
    chunk 7), so a table with a trigger and no epoch is no longer switched on, and one carrying an epoch is."""
    catalogue = _Catalogue({("agent_reports", _TABLE)}, epoch={("agent_reports", "versioned_rows")})
    switched = await tables_switched_by_epoch(catalogue, "agent_reports", [_TABLE, "versioned_rows", "plain_rows"])
    assert switched == frozenset({"versioned_rows"})
    assert ["pg_attribute" in query for query, _ in catalogue.asked] == [True], "one catalogue read, of the epoch"


async def test_no_tables_reads_nothing() -> None:
    catalogue = _Catalogue(set())
    assert await tables_switched_by_epoch(catalogue, "agent_reports", []) == frozenset()
    assert catalogue.asked == []


async def test_an_undeclared_tables_records_go_under_the_writes_schema_when_its_tenancy_is_given() -> None:
    source = _Recorder()
    await advance_for_write(source, _TABLE, [ChangedRow(ids=["1"])], schema="agent_reports", tenancy=TENANT_BY_SCHEMA)
    await advance_for_write(source, _TABLE, None, schema="agent_reports", tenancy=TENANT_BY_SCHEMA)
    await advance_for_write(source, _TABLE, None, schema="agent_reports", tenancy=TENANT_BY_SCHEMA, keys_unknown=True)
    assert [tenant for *_, tenant in source.records] == [schema_tenant("agent_reports")] * 3


async def test_without_its_tenancy_an_undeclared_tables_records_stay_on_all() -> None:
    source = _Recorder()
    await advance_for_write(source, _TABLE, None, schema="agent_reports")
    assert [tenant for *_, tenant in source.records] == [None]
