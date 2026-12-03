"""Rows dropped from the copy only (``CallerTransaction.record_copy_only_prefixes``; the owner's ruling of 2026-12-03 on
the rows the copy's settle lets go): a writer names, inside its commit, key prefixes whose rows every copy drops while L3
keeps them.

The contract this pins:

- the prefix is in the commit's delta file as a clear, with the scope its writer named, applied AFTER the commit's
  rows (the owner's decision of 2026-12-03): a commit writing two runs of one group drops the older, its own rows under
  it included, whether it names the prefix before or after them; no statement is sent for it, and L3 is never read
  for it;
- the table's epoch record names it apart from what L3 changed (``EpochChange.copy_prefixes``), whole-table by the
  prefixes the commit's own writes of the table reach, beside the commit's file: the record a direct pool's settle
  writes, and on the hub's broker the ``l3.tx.commit`` field the broker records it from (``COPY_PREFIXES_FIELD``);
- the registry applies such a record from its file, so every copy is told the clear and then the file's keys;
- refused: a table that does not opt in to delta files, a prefix off the key's lead, a commit naming one of a table it
  wrote nothing of, and a record carrying one where no reader could apply it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from threetears.core.backends.broker_generation import (
    COPY_PREFIXES_FIELD,
    CopyPrefixesEntry,
    named_copy_prefixes,
    naming_copy_prefixes,
    read_copy_prefixes,
)
from threetears.core.collections import WRITE_GENERATION, CollectionRegistry
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.delta_files import (
    DeltaFileRefusedError,
    TableDelta,
    fold_delta_tables,
    read_delta_file_keys,
    read_delta_key_rows,
    read_delta_table,
    write_delta_file,
)
from threetears.core.collections.epoch_change import (
    ChangedRow,
    EpochChange,
    epoch_change_body,
    read_epoch_change_body,
)
from threetears.core.collections.schema_backed import (
    INT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    collection_for_schema,
    rail_arrow_types,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.entities.base import BaseEntity
from threetears.core.testing.l1_tables import TEST_L1_TABLE

from packages.core.tests.durable_support import ConnOnlyPool

pa = pytest.importorskip("pyarrow")

_TABLE = "ap_results"
_FILE = "ap_results/0123456789abcdef0123456789abcdef.arrow"


def _schema(*, opted_in: bool = True) -> TableSchema:
    """AP results as reports keeps them: keyed by the race, its state in a row column outside the key."""
    return TableSchema(
        name=_TABLE,
        primary_key=("office_key", "candidate"),
        columns=[
            Column("office_key", STRING_TYPE),
            Column("candidate", STRING_TYPE),
            Column("join_state_code", STRING_TYPE),
            Column("votes", INT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=opted_in,
        delta_scope="join_state_code" if opted_in else None,
    )


class _Row(BaseEntity):
    primary_key_field = "candidate"


class _Source:
    """a direct pool's generation source: records each advance's change as the record it writes."""

    def __init__(self) -> None:
        self.changes: list[EpochChange] = []

    async def current(self, table_name: str) -> str:
        return f"inc:{len(self.changes)}"

    async def advance(self, table_name: str) -> str:
        return f"inc:{len(self.changes) + 1}"

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
        partition: Mapping[str, str] | None = None,
        noted_between: tuple[datetime, datetime] | None = None,
        prefixes: Sequence[Mapping[str, str]] | None = None,
        reason: str | None = None,
        delta_file: str | None = None,
        copy_prefixes: Sequence[Mapping[str, str]] | None = None,
    ) -> str:
        token = f"inc:{len(self.changes) + 1}"
        self.changes.append(
            EpochChange(
                table=table_name,
                token=token,
                whole_table=rows is None and not keys_unknown,
                keys_unknown=keys_unknown,
                rows=list(rows) if rows is not None else [],
                partition=dict(partition) if partition else None,
                prefixes=[dict(prefix) for prefix in prefixes] if prefixes else None,
                reason=reason,
                delta_file=delta_file,
                copy_prefixes=[dict(prefix) for prefix in copy_prefixes] if copy_prefixes else None,
            )
        )
        return token


class _Conn:
    """a caller's connection that keeps every statement it is sent, and what the commit named of copy prefixes (what
    its ``l3.tx.commit`` would carry on the hub's broker)."""

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.committed_with: list[dict[str, CopyPrefixesEntry]] = []

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        yield
        self.committed_with.append(named_copy_prefixes())

    def transaction(self, **options: Any) -> Any:
        return self._transaction()

    async def execute(self, sql: str, *params: Any) -> str:
        self.statements.append(sql)
        return "INSERT 0 1"


def _results(*, opted_in: bool = True) -> tuple[Any, _Source]:
    source, registry = _Source(), CollectionRegistry()
    registry.set_generation_source(source)
    base = collection_for_schema(_schema(opted_in=opted_in), entity_class=_Row)
    results = type("_ApResults", (base,), {"write_generation": WRITE_GENERATION})(registry, DefaultCoreConfig(), None)
    results.l3_pool = ConnOnlyPool()
    return results, source


_WRITTEN = [{"office_key": "VA-G", "candidate": "c9", "join_state_code": "VA", "votes": 3}]


async def test_a_copy_only_prefix_is_in_the_file_and_the_record_with_its_scope_and_sends_no_statement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a prefix dropped from the copy only reaches L3 (any statement but the commit's own row), leaves its
    file or its scope out of the commit's delta file, or the table's record does not name it apart from what L3 changed
    (``copy_prefixes``), whole-table by the prefix the commit's own row reaches, beside the commit's file: every copy
    would keep the rows the commit let go, and a rebuild from L3 could not tell the two kinds apart."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    results, source = _results()
    conn = _Conn()
    async with CallerTransaction(conn) as transaction:
        transaction.record_copy_only_prefixes(results, [{"office_key": "VA-S"}], scope="VA")
        await results.save_rows(_WRITTEN, conn=conn)
    assert len(conn.statements) == 1 and not any(word in conn.statements[0].upper() for word in ("DELETE", "SELECT")), (
        "the commit's own row is its one statement: nothing is deleted or read for the copy's drop"
    )
    file = transaction.delta_files[_TABLE]
    read = read_delta_key_rows(tmp_path / file, state_column="join_state_code", table=_TABLE)
    assert read.prefixes.to_pylist() == [
        {"office_key": "VA-S", "candidate": None, "_3tears_prefix_width": 1, "_3tears_prefix_scope": "VA"}
    ]
    assert [(row["office_key"], row["candidate"]) for row in read.rows.to_pylist()] == [("VA-G", "c9")]
    (record,) = source.changes
    assert record.whole_table and record.rows == []
    assert record.prefixes == [{"office_key": "VA-G"}], "the reach of the commit's own row, in the copy prefix's shape"
    assert record.copy_prefixes == [{"office_key": "VA-S"}]
    assert record.delta_file == file


async def test_the_commit_names_the_broker_its_copy_prefixes_and_their_reach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a commit naming copy prefixes does not hand the hub's broker (its ``l3.tx.commit``, which carries what
    the commit names) the prefixes and the reach of its own writes of the table: the broker could not write the record
    every copy hears the clear from. A commit naming none names nothing."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    results, _ = _results()
    conn = _Conn()
    rows = [*_WRITTEN, {"office_key": "VA-H", "candidate": "c1", "join_state_code": "VA", "votes": 1}]
    async with CallerTransaction(conn) as transaction:
        transaction.record_copy_only_prefixes(results, [{"office_key": "VA-S"}, {"office_key": "VA-T"}], scope="VA")
        await results.save_rows(rows, conn=conn)
    assert conn.committed_with == [
        {
            _TABLE: {
                "copy": [{"office_key": "VA-S"}, {"office_key": "VA-T"}],
                "reach": [{"office_key": "VA-G"}, {"office_key": "VA-H"}],
            }
        }
    ]
    assert read_copy_prefixes(conn.committed_with[0]) == conn.committed_with[0], "the broker's reader takes it as sent"
    plain = _Conn()
    async with CallerTransaction(plain):
        await results.save_rows(_WRITTEN, conn=plain)
    assert plain.committed_with == [{}]


async def test_a_copy_only_prefix_is_refused_where_no_file_or_record_could_carry_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a prefix dropped from the copy only is taken for a table that does not opt in to delta files (no file
    would clear it), off the key's lead, or in a commit that writes nothing of the table (its record would name no
    reach, which every older reader takes as the whole table). Each refusal sends no statement."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    plain, _ = _results(opted_in=False)
    conn = _Conn()
    async with CallerTransaction(conn) as transaction:
        with pytest.raises(ValueError, match="does not opt in to delta files"):
            transaction.record_copy_only_prefixes(plain, [{"office_key": "VA-S"}])
    results, source = _results()
    conn = _Conn()
    with pytest.raises(ValueError, match="not a key prefix"):
        async with CallerTransaction(conn) as transaction:
            transaction.record_copy_only_prefixes(results, [{"candidate": "c9"}])
    conn = _Conn()
    with pytest.raises(DeltaFileRefusedError, match="wrote nothing of"):
        async with CallerTransaction(conn) as transaction:
            transaction.record_copy_only_prefixes(results, [{"office_key": "VA-S"}], scope="VA")
    assert conn.statements == [] and conn.committed_with == []
    assert all(record.copy_prefixes is None for record in source.changes)


def test_the_record_stores_its_copy_prefixes_apart_and_refuses_them_where_no_reader_could_apply_them() -> None:
    """Flips if a record's copy prefixes are not stored and read back apart from its key prefixes (a rebuild from L3
    would read the rows the commit let go), or are taken on a record no copy hears a file's clears from: one naming no
    key prefix (every older reader takes it as the whole table), no file of its own, or a keyed record."""
    body = epoch_change_body(
        _TABLE, None, prefixes=[{"office_key": "VA-G"}], delta_file=_FILE, copy_prefixes=[{"office_key": "VA-S"}]
    )
    record = read_epoch_change_body(body, _TABLE, "inc:4")
    assert record.prefixes == [{"office_key": "VA-G"}] and record.copy_prefixes == [{"office_key": "VA-S"}]
    plain = epoch_change_body(_TABLE, None, prefixes=[{"office_key": "VA-G"}], delta_file=_FILE)
    assert b"copy_prefixes" not in plain, "a record naming none is stored as before"
    for fields, match in (
        ({"prefixes": None}, "beside the key prefixes"),
        ({"delta_file": None}, "beside its own delta file"),
        ({"copy_prefixes": [{}]}, "each naming at least one column"),
    ):
        named: dict[str, Any] = {
            "prefixes": [{"office_key": "VA-G"}],
            "delta_file": _FILE,
            "copy_prefixes": [{"office_key": "VA-S"}],
            **fields,
        }
        with pytest.raises(ValueError, match=match):
            epoch_change_body(_TABLE, None, **named)
    with pytest.raises(ValueError, match="beside the key prefixes"):
        EpochChange(
            table=_TABLE,
            token="inc:5",
            rows=[ChangedRow(ids=["VA-G", "c9"])],
            delta_file=_FILE,
            copy_prefixes=[{"office_key": "VA-S"}],
        )
    with pytest.raises(ValueError, match="beside its own delta file"):
        EpochChange(
            table=_TABLE,
            token="inc:6",
            whole_table=True,
            prefixes=[{"office_key": "VA-G"}],
            delta_file=_FILE,
            delta_file_unconfirmed=True,
            copy_prefixes=[{"office_key": "VA-S"}],
        )


@pytest.mark.parametrize(
    ("value", "match"),
    [
        ([], "not a map"),
        ({_TABLE: {"copy": [{"office_key": "VA-S"}]}}, "exactly copy and reach"),
        ({_TABLE: {"copy": [], "reach": [{"office_key": "VA-G"}]}}, "no copy prefix"),
        ({_TABLE: {"copy": [{"office_key": "VA-S"}], "reach": []}}, "no reach prefix"),
        ({_TABLE: {"copy": [{"office_key": 7}], "reach": [{"office_key": "VA-G"}]}}, "columns as text"),
        ({_TABLE: {"copy": [{}], "reach": [{"office_key": "VA-G"}]}}, "columns as text"),
    ],
)
def test_the_broker_s_reader_refuses_a_field_it_could_not_record(value: Any, match: str) -> None:
    """Flips if the broker's reader of ``COPY_PREFIXES_FIELD`` takes a shape it could not record exactly: a table named
    with no copy prefix or no reach, or a prefix that is not columns as text."""
    with pytest.raises(ValueError, match=match):
        read_copy_prefixes(value)


class _Counted(dict[str, str]):
    """a prefix that counts each time it is compared to another."""

    compared = 0

    def __eq__(self, other: object) -> bool:
        _Counted.compared += 1
        return super().__eq__(other)


def test_the_broker_s_reader_names_a_repeated_prefix_once_without_comparing_it_to_every_other() -> None:
    """Flips if the reader finds a repeat by searching the prefixes already named: the hub checks the field on its
    event loop, and that search held the loop 0.7 s at 5,000 prefixes. A repeat is one lookup, whatever the count."""
    _Counted.compared = 0
    copy = [_Counted(office_key=f"VA-{n}", run_id="7") for n in range(2_000)]
    again = [_Counted(run_id="7", office_key=f"VA-{n}") for n in range(2_000)]  # the same prefixes, columns reordered
    read = read_copy_prefixes({_TABLE: {"copy": copy + again, "reach": [{"office_key": "VA-G"}]}})
    assert read[_TABLE]["copy"] == [{"office_key": f"VA-{n}", "run_id": "7"} for n in range(2_000)]
    assert _Counted.compared == 0


def test_the_field_is_named_on_the_wire_as_the_hub_reads_it() -> None:
    """Flips if the request field's name changes under the hub, which imports it."""
    assert COPY_PREFIXES_FIELD == "copy_prefixes"
    with naming_copy_prefixes({_TABLE: CopyPrefixesEntry(copy=[{"a": "1"}], reach=[{"a": "2"}])}):
        assert named_copy_prefixes() == {_TABLE: {"copy": [{"a": "1"}], "reach": [{"a": "2"}]}}
    assert named_copy_prefixes() == {}


class _Told:
    """a derived cache taking files (a copy), recording what the registry told it."""

    def __init__(self, registry: CollectionRegistry) -> None:
        self.said: list[tuple[str, Any]] = []
        registry.register_derived_cache(
            _TABLE,
            on_row=lambda message: self.said.append(("row", message.ids)),
            on_table_dropped=lambda: self.said.append(("dropped", None)),
            on_partition=lambda partition: self.said.append(("partition", dict(partition))),
            on_file_prefixes=lambda prefixes, epoch: self.said.append(
                ("cleared", ([dict(p) for p in prefixes], epoch))
            ),
            on_keys=lambda keys, epoch: self.said.append(("keys", (keys.num_rows, epoch))),
        )


async def test_every_copy_hears_the_clear_then_the_rows_the_same_commit_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a copy following the record of a commit that dropped a prefix from the copy only and appended rows of
    the table (the loader's shape: the prefixes named first, then the rows) is not told the clear and then the
    commit's keys at the commit's epoch, from the file, or is told a partition to read again from L3 (which would put
    the dropped rows back)."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    results, source = _results()
    conn = _Conn()
    async with CallerTransaction(conn) as transaction:
        transaction.record_copy_only_prefixes(results, [{"office_key": "VA-S"}], scope="VA")
        await results.save_rows(_WRITTEN, conn=conn)
    (record,) = source.changes
    follower = CollectionRegistry()
    copy = _Told(follower)
    await follower.apply_epoch_change(record)
    assert copy.said == [("cleared", ([{"office_key": "VA-S"}], record.token)), ("keys", (1, record.token))]
    assert transaction.delta_files[_TABLE] == record.delta_file


# --- a copy-only clear applies after the commit's rows (the owner's decision of 2026-12-03) ------------------------

#: one group's two runs, written in one commit: the older run (VA-S) and the newer (VA-G)
_TWO_RUNS = [
    {"office_key": "VA-S", "candidate": "c1", "join_state_code": "VA", "votes": 1},
    {"office_key": "VA-G", "candidate": "c9", "join_state_code": "VA", "votes": 3},
]


def _held(rows: list[dict[str, Any]]) -> Any:
    """a part's rows, typed as the fold holds them."""
    types = rail_arrow_types(_schema().columns)
    return pa.Table.from_pylist(rows, schema=pa.schema(list(types.items())))


def _keys_of(rows: Any) -> list[tuple[str, str]]:
    return sorted(zip(rows.column("office_key").to_pylist(), rows.column("candidate").to_pylist(), strict=True))


@pytest.mark.parametrize("named", ["before", "after"])
async def test_a_commit_writing_two_runs_drops_the_older_after_its_rows_wherever_it_names_it(
    named: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a commit that writes two runs of one group and drops the older from the copy only (a backfill, a model
    rebuild: the owner's decision of 2026-12-03) leaves any row of the older run in a copy's or the fold's rows, its own
    included, or loses a row of the newer; if naming the drop after the rows is refused; if any statement is sent for
    it; or if the keys reader leaves out the keys under the drop (a failed load's file is confirmed from L3 by them).
    The file is never staged as it is (its bytes hold the dropped row)."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    results, source = _results()
    conn = _Conn()
    async with CallerTransaction(conn) as transaction:
        if named == "before":
            transaction.record_copy_only_prefixes(results, [{"office_key": "VA-S"}], scope="VA")
        await results.save_rows(_TWO_RUNS, conn=conn)
        if named == "after":
            transaction.record_copy_only_prefixes(results, [{"office_key": "VA-S"}], scope="VA")
    assert conn.statements and not any(
        word in statement.upper() for statement in conn.statements for word in ("DELETE", "SELECT")
    ), "only the rows are sent: nothing is deleted or read for the drop"
    file = tmp_path / transaction.delta_files[_TABLE]
    moved = read_delta_key_rows(file, state_column="join_state_code", table=_TABLE)
    assert _keys_of(moved.rows) == [("VA-G", "c9")], "the older run's row is no moved key: the clear takes it out"
    assert [row["office_key"] for row in moved.prefixes.to_pylist()] == ["VA-S"]
    keys = read_delta_file_keys(file, table=_TABLE).keys
    assert _keys_of(keys) == [("VA-G", "c9"), ("VA-S", "c1")], "every key the file holds, for a confirm from L3"
    applied = read_delta_table(file, table=_TABLE)
    assert _keys_of(applied.rows) == [("VA-G", "c9")] and applied.copy_only_rows == 1
    assert not applied.whole_rows(["office_key", "candidate", "join_state_code", "votes"])
    # the fold's part: an older row of the dropped run, and another group's, before the commit
    part = _held(
        [
            {"office_key": "VA-S", "candidate": "c0", "join_state_code": "VA", "votes": 7},
            {"office_key": "VA-T", "candidate": "c2", "join_state_code": "VA", "votes": 2},
        ]
    )
    types = dict(zip(part.schema.names, part.schema.types, strict=True))
    folded = fold_delta_tables(("office_key", "candidate"), part, [applied], types)
    assert _keys_of(folded) == [("VA-G", "c9"), ("VA-T", "c2")], "the older run gone, its own row too; the newer in"
    (record,) = source.changes
    assert record.copy_prefixes == [{"office_key": "VA-S"}]
    assert sorted(prefix["office_key"] for prefix in record.prefixes or ()) == ["VA-G", "VA-S"], "the writes' reach"


def test_a_clear_that_deleted_from_l3_still_applies_before_the_rows_and_a_copy_only_one_after(tmp_path: Path) -> None:
    """Flips if the order of a file's two kinds of clear is lost: a clear that deleted from L3 (a key-prefix delete, a
    load's replace) keeps the rows the same commit wrote after it under the prefix, as L3 does; a copy-only clear takes
    them out, as every copy must, while L3 keeps them."""
    types = rail_arrow_types(_schema().columns)
    rows = [{"office_key": "VA-S", "candidate": "c1", "join_state_code": "VA", "votes": 1}]
    deleted = TableDelta(name=_TABLE, types=types, key=("office_key", "candidate"), scope_column="join_state_code")
    deleted.clears([{"office_key": "VA-S"}], scope="VA")
    deleted.rows(rows, list(types))
    dropped = TableDelta(name=_TABLE, types=types, key=("office_key", "candidate"), scope_column="join_state_code")
    dropped.rows(rows, list(types))
    dropped.copy_clears([{"office_key": "VA-S"}], scope="VA")
    part = _held([{"office_key": "VA-S", "candidate": "c0", "join_state_code": "VA", "votes": 7}])
    for delta, write, kept in ((deleted, "w-deleted", [("VA-S", "c1")]), (dropped, "w-dropped", [])):
        read = read_delta_table(tmp_path / write_delta_file(tmp_path, delta, write), table=_TABLE)
        assert read.prefixes.num_rows == 1, "both name the one prefix among the file's clears"
        folded = fold_delta_tables(("office_key", "candidate"), part, [read], types)
        assert _keys_of(folded) == kept, write
