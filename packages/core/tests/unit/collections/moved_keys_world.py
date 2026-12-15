"""The world the moved-keys tests share with the moved-rows and cut-update tests: a fake epoch log folded into
3tears' durable delta list by its own list writer, a results commit, real delta files written by 3tears' own
writer, and the writer's side of a reader's named ask. A support module under plain names: the tests that build
on ``test_moved_keys``' night import it from here, never from another test module."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pyarrow as pa  # type: ignore[import-untyped]
from threetears.core.arrow_keys import PREFIX_WIDTH
from threetears.core.collections.delta_files import TableDelta, write_delta_file
from threetears.core.collections.delta_list import (
    DeltaListPosition,
    append_delta_list_job,
    delta_list_gap,
)
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk
from threetears.core.collections.moved_keys import CutRule, position_text
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types
from threetears.core.testing.delta_lists import delta_list_entry
from packages.core.tests.copy_workers_support import as_the_pool

INCARNATION: Final = "inc"
#: the cut a key of no scope, or of the scope ``US``, is filed under; a shared table's keys go to ``shared``
UNSCOPED: Final = "US"
SHARED: Final = "shared"
CUT_RULE: Final = CutRule(unscoped=UNSCOPED, shared=SHARED)
SCOPE_COLUMN: Final = "scope_code"
RESULTS_TABLE: Final = "results"

RESULT_COLUMNS: Final = (
    Column(name=SCOPE_COLUMN, column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="amount", column_type=BIGINT_TYPE),
)

#: night size: a table of about a million rows across 51 scopes
NIGHT_ROWS: Final = 1_000_000
SCOPES: Final = tuple(f"S{n:02d}" for n in range(50)) + ("VA",)


class MovedLog:
    """an epoch log keeping every table's records at one sequence, its oldest ``first`` held (as
    ``test_delta_file_reads._Log`` in 3tears), and the writer's fold of them into each table's durable delta list
    (:meth:`fold`, with 3tears' own list writer)."""

    def __init__(self) -> None:
        self.records: dict[int, EpochChange] = {}
        self.seq = 0
        self.first = 1
        self.walks: list[tuple[str, str, str]] = []
        #: per table: the last sequence folded into its list, and its last list position
        self.folded: dict[str, tuple[int, int]] = {}
        #: each folded record's list position, by its token
        self.places: dict[str, int] = {}
        #: the sequences whose record the log does not hold yet (written, not yet readable): a walk of its table over
        #: one is not complete (``record_missing``), and the fold lists nothing of its table from one on, as 3tears'
        #: fold waits on it
        self.missing: set[int] = set()

    def head(self) -> str:
        return f"{INCARNATION}:{self.seq}"

    def fold(
        self,
        root: Path,
        tables: Sequence[str] | None = None,
        *,
        upto: int | None = None,
        starts_after: int = 0,
        gap: int | None = None,
    ) -> None:
        """the writer's fold: each table's records not yet listed, up to ``upto``, added to its durable list as the
        fold adds them (``append_delta_list_job``); a list started after ``starts_after``; the record at ``gap`` written
        as a gap entry (its span not known), as a writer down past the log's retention writes one."""
        named = sorted({record.table for record in self.records.values()}) if tables is None else tables
        for table in named:
            last = self.seq if upto is None else upto
            held = [seq for seq in self.missing if self.records[seq].table == table]
            if held:
                # the fold's walk of the table is not complete past a record the log does not hold: it lists up to
                # the one before
                last = min(last, min(held) - 1)
            done, position = self.folded.get(table, (starts_after, 0))
            entries: list[Any] = []
            for seq in range(done + 1, last + 1):
                record = self.records.get(seq)
                if record is None or record.table != table:
                    continue
                position += 1
                if seq == gap:
                    entries.append(delta_list_gap(position, f"{INCARNATION}:{done}", record.token))
                else:
                    entries.append(delta_list_entry(position, record))
                    self.places[record.token] = position
                done = seq
            as_the_pool(append_delta_list_job, str(root), table, INCARNATION, f"{INCARNATION}:{starts_after}", entries)
            self.folded[table] = (last, position)

    def at(self, token: str) -> str:
        """a folded record's position as a cut records it: its token and list place (``cut_claims.position_text``)."""
        return position_text(DeltaListPosition(token=token, position=self.places[token]))

    def add(self, table: str, **fields: Any) -> str:
        self.seq += 1
        token = self.head()
        self.records[self.seq] = EpochChange(table=table, token=token, **fields)
        return token

    def commit(self, table: str, file: str) -> str:
        return self.add(table, rows=[ChangedRow(ids=["x"])], delta_file=file)

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        seq = int(token.rpartition(":")[2])
        record = None if seq in self.missing else self.records.get(seq)
        return record if record is not None and record.table == table_name else None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        self.walks.append((table_name, after, upto))
        low, high = int(after.rpartition(":")[2]), int(upto.rpartition(":")[2])
        if self.first > low + 1:
            return EpochWalk(changes=(), complete=False, first_missing=f"{INCARNATION}:{low + 1}", reason="aged_out")
        if any(low < seq <= high and self.records[seq].table == table_name for seq in self.missing):
            # as 3tears' log walk answers a record it does not find: not complete, the mark's next the first missing,
            # the walk's own reason (``record_missing``)
            return EpochWalk(changes=(), complete=False, first_missing=f"{INCARNATION}:{low + 1}")
        changes = tuple(
            record
            for seq in range(low + 1, high + 1)
            if (record := self.records.get(seq)) is not None and record.table == table_name
        )
        return EpochWalk(changes=changes, complete=True)


def results_commit(
    rows: Sequence[tuple[str, int]],
    *,
    deletes: Sequence[tuple[str, int]] = (),
    clears: Sequence[dict[str, str]] = (),
) -> TableDelta:
    delta = TableDelta(name=RESULTS_TABLE, types=rail_arrow_types(RESULT_COLUMNS), key=(SCOPE_COLUMN, "geo_id"))
    if clears:
        delta.clears(clears)
    if rows:
        delta.arrow(
            pa.table(
                {
                    SCOPE_COLUMN: pa.array([scope for scope, _ in rows], pa.string()),
                    "geo_id": pa.array([geo for _, geo in rows], pa.int64()),
                    "amount": pa.array([1] * len(rows), pa.int64()),
                }
            ),
            [SCOPE_COLUMN, "geo_id", "amount"],
        )
    if deletes:
        delta.deletes(list(deletes))
    return delta


def prefixes_said(prefixes: pa.Table | None) -> tuple[dict[str, str], ...]:
    """typed cleared prefixes (``arrow_keys.prefix_table_schema``) as the columns each names and their values' text,
    for an assertion to read: the key's first ``width`` columns of each row, in order; none for None."""
    if prefixes is None:
        return ()
    key = [column for column in prefixes.column_names if column != PREFIX_WIDTH]
    return tuple({column: str(row[column]) for column in key[: row[PREFIX_WIDTH]]} for row in prefixes.to_pylist())


def written_file(
    root: Path,
    delta: TableDelta,
    write: str,
    *,
    confirmed: bool = False,
    recreated: bool = False,
    partial: bool = False,
) -> str:
    at = datetime(2026, 12, 2, 3, 54, tzinfo=UTC) if recreated or partial else None
    return write_delta_file(root, delta, write, confirmed=confirmed, recreated_at=at, recreated_partial=partial)


class NamedAsks:
    """the writer's side of a reader's named ask (3tears ``DeltaRecreateRequester.named_file``): each ask recorded and
    answered ``answer``; ``rebuild`` run first, as the writer writes the file back under its name. With no answer, an
    ask fails the test: nothing was to be asked."""

    def __init__(self, answer: str | None = None, rebuild: Callable[[], object] | None = None) -> None:
        self.answer = answer
        self.rebuild = rebuild
        self.asked: list[tuple[str, str, str]] = []

    async def named_file(self, table: str, file: str, token: str) -> str:
        self.asked.append((table, file, token))
        assert self.answer is not None, f"no file was to be asked for, and {file} of {table} at {token} was"
        if self.rebuild is not None:
            self.rebuild()
        return self.answer
