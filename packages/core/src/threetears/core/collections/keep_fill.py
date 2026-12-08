"""the fill of the kept-rows record: a table's decisions for the runs already in L3, then its cover rows, last.

**Why.** A rebuild of a feed table reads only the rows its keep rule keeps, by the decisions record
(:mod:`~threetears.core.collections.keep_record`): about 16.0M rows plus at most about 1.1M decisions where run 19 read
48,247,186 rows whole in 1,344.9 s (run 18 data). Each LSF load writes the decisions of its own runs; the runs already
in L3 before the record existed (and any an older build loaded) have none, and a state with rows and no trusted record
makes the rebuild refuse, naming this fill. The fill decides every run a state holds and covers the state.

**Hand-run only.** A recovery command the operator runs (the product's tool asks a load, which runs it as its LSF side,
under that lane's write version): never on a start or a load path. It is kept and re-runnable: the decisions depend
only on the rows, so a second run writes the same ``kept`` for every key, each a newer version (newest wins).

**Built beside, swapped whole.** Every state's decisions are written first (:func:`fill_decisions`' ``writer``), its
cover rows last, all under the one write version the caller holds. Until the cover rows land a rebuild trusts only the
old cover, or refuses. Each decision written before them is safe alone: the rule is monotone, so a decision made over
a group's runs can only keep too much, never drop too much (``keep_record``'s module docstring). The cover rows are the
swap; a fill that fails writes none, so readers go on trusting the old ones. Insert-only: nothing is deleted.

**Reads, each by key** (hand-run, so rows touched are a state's rows, once):

- the table's states (:func:`~threetears.core.keyset.keyset_scope_values`, only when every state is filled): the
  distinct values of its declared state column, a row a state, never the table;
- each state's rows (:func:`~threetears.core.keyset.keyset_scope_pages`): one state at a time, led by the state column
  (the key's index range of that state), selecting only the table's key columns (the pages' cursor needs them all) and
  the rule's :attr:`~threetears.core.collections.delta_keep.DeltaKeepRule.run_columns`. Rows touched: every row of the
  state, once.

**CPU in a worker, one page held.** Each page is handed to a worker process (:class:`~threetears.core.process_workers.
ProcessWorkers`) as Arrow IPC stream bytes (plain data: one buffer, never a Python object a row) and reduced there to
its distinct runs (:meth:`~threetears.core.collections.delta_keep.DeltaKeepRule.runs_of`), before the next page is read,
so the fill never holds more than one page of rows. The state's runs (a few hundred to a few thousand) are decided in a
worker (:meth:`~threetears.core.collections.delta_keep.DeltaKeepRule.decide`) and come back as the decisions to write.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Final

import pyarrow as pa
import pyarrow.compute as pc

from threetears.core.collections.copy_key_work import from_ipc, ipc_bytes
from threetears.core.collections.delta_fold import FoldedTable
from threetears.core.collections.delta_keep import DeltaKeepRule, has_records
from threetears.core.collections.keep_record import RUN_SCHEMA, KeepRecord, cover_rows, decision_rows
from threetears.core.collections.schema_backed import STRING_TYPE, Column, rail_arrow_types, sql_cast
from threetears.core.keyset import keyset_scope_pages, keyset_scope_values
from threetears.core.process_workers import ProcessWorkers
from threetears.observe import get_logger

#: the exported surface: what a product calls. EVERY_STATE_COVER and the two worker jobs stay importable (the workers
#: pickle the jobs by name) but are not exported: no caller outside this module uses them.
__all__ = ["FillReport", "fill_decisions"]

log = get_logger(__name__)

#: the cover row of every state that held no rows when a fill of every state ran (``keep_record.COVER_SCHEMA``)
EVERY_STATE_COVER: Final = "*"

#: what a decision the fill writes says decided it, before its fill run's id
_DECIDED_BY: Final = "fill:"


@dataclass(frozen=True, slots=True)
class FillReport:
    """what one fill of one table did.

    :ivar table: the table filled
    :ivar states: the states decided and covered, in the order filled (the ``*`` cover row not among them)
    :ivar rows_read: the table's rows read, every state's (each row once)
    :ivar runs: the distinct runs found, every state's (one decision a run)
    :ivar decisions: the decisions written
    :ivar kept: of them, those that keep their run
    :ivar seconds: how long the fill took, its reads, decisions and writes
    """

    table: str
    states: tuple[str, ...]
    rows_read: int
    runs: int
    decisions: int
    kept: int
    seconds: float


async def fill_decisions(
    l3: Any,
    writer: Callable[[pa.Table, str], Awaitable[None]],
    record: KeepRecord,
    table: FoldedTable,
    *,
    states: Sequence[str] | None,
    fill_id: str,
    page_size: int,
    workers: ProcessWorkers,
) -> FillReport:
    """decide every run the states hold of ``table`` and write the decisions, then the cover rows, last.

    Hand-run only (the module docstring). Writes go through ``writer``, under the one write version the caller holds:
    each state's decisions as soon as that state is decided (``writer(rows, record.decisions)``), then every cover row
    at once (``writer(rows, record.cover)``). A failure anywhere raises before the cover rows are written.

    :param l3: the L3 reader
    :ptype l3: Any
    :param writer: appends Arrow rows to the named record table under the caller's write version
    :ptype writer: Callable[[pyarrow.Table, str], Awaitable[None]]
    :param record: where the product keeps its record
    :ptype record: KeepRecord
    :param table: the table, as the writer folds it: scoped by a text state column in its key, its keep rule of a
        version above 0, its column types named (:meth:`FoldedTable.of`)
    :ptype table: FoldedTable
    :param states: the states to fill, as the table's state column holds them; None fills every state it holds and
        writes the ``*`` cover row too
    :ptype states: Sequence[str] | None
    :param fill_id: this fill run (uuid7 hex): its decisions say ``fill:<fill_id>``, its cover rows name it
    :ptype fill_id: str
    :param page_size: rows a page of the table's read keeps (and states a statement of its states' read asks for)
    :ptype page_size: int
    :param workers: the worker processes the pages are reduced and the runs decided in
    :ptype workers: ProcessWorkers
    :return: what the fill did
    :rtype: FillReport
    :raises ValueError: when the table keeps no record, is not scoped by a text state column in its key, names no
        column types, or ``fill_id`` is empty
    """
    started = time.monotonic()
    rule = _recorded_rule(table)
    if not fill_id:
        raise ValueError("a fill names its run: fill_id is empty")
    assert table.scope is not None  # noqa: S101 -- _recorded_rule refused an unscoped table
    column = table.scope[0]
    types = _read_types(table, rule)
    every = states is None
    if states is None:
        # by key: the distinct values of the declared state column (a row a state, never the table's rows)
        found = await keyset_scope_values(
            l3, table.name, scope_column=column, scope_type=types[column], page_size=page_size
        )
        states = [str(state) for state in found]
    filled = tuple(dict.fromkeys(states))
    decided_by = f"{_DECIDED_BY}{fill_id}"
    rows_read = runs = kept = 0
    counts: list[int] = []
    for state in filled:
        state_rows, state_runs, state_kept = await _fill_state(
            l3, writer, record, table, rule, types, state, decided_by=decided_by, page_size=page_size, workers=workers
        )
        rows_read += state_rows
        runs += state_runs
        kept += state_kept
        counts.append(state_runs)
    covered, written = ([*filled, EVERY_STATE_COVER], [*counts, 0]) if every else (list(filled), counts)
    # the swap: written only now, after every decision of every state above has been written
    await writer(
        cover_rows(table.name, covered, rule_version=rule.version, fill_id=fill_id, decisions=written), record.cover
    )
    report = FillReport(
        table=table.name,
        states=filled,
        rows_read=rows_read,
        runs=runs,
        decisions=runs,
        kept=kept,
        seconds=time.monotonic() - started,
    )
    log.info(
        "the kept-rows record filled for a table: every run its states hold decided, then their cover rows written",
        extra={
            "extra_data": {
                "table": report.table,
                "states": len(report.states),
                "every_state": every,
                "rows_read": report.rows_read,
                "decisions": report.decisions,
                "kept": report.kept,
                "seconds": round(report.seconds, 3),
                "rows_per_second": round(report.rows_read / report.seconds) if report.seconds > 0 else None,
                "fill_id": fill_id,
            }
        },
    )
    return report


async def _fill_state(
    l3: Any,
    writer: Callable[[pa.Table, str], Awaitable[None]],
    record: KeepRecord,
    table: FoldedTable,
    rule: type[DeltaKeepRule],
    types: dict[str, Any],
    state: str,
    *,
    decided_by: str,
    page_size: int,
    workers: ProcessWorkers,
) -> tuple[int, int, int]:
    """one state's runs read, decided and written.

    :param l3: the L3 reader
    :ptype l3: Any
    :param writer: the caller's writer
    :ptype writer: Callable[[pyarrow.Table, str], Awaitable[None]]
    :param record: where the record is kept
    :ptype record: KeepRecord
    :param table: the table
    :ptype table: FoldedTable
    :param rule: its keep rule
    :ptype rule: type[DeltaKeepRule]
    :param types: the columns read, onto their Arrow types (read-only)
    :ptype types: dict[str, Any]
    :param state: the state
    :ptype state: str
    :param decided_by: what the decisions say decided them
    :ptype decided_by: str
    :param page_size: rows a page keeps
    :ptype page_size: int
    :param workers: the worker processes
    :ptype workers: ProcessWorkers
    :return: the rows read, the runs decided (the decisions written) and those kept
    :rtype: tuple[int, int, int]
    """
    assert table.scope is not None  # noqa: S101 -- checked by the caller
    column = table.scope[0]
    rows_read = 0
    pieces: list[bytes] = []
    # by key: one state's rows, the state column pinned (the key's index range of the state, never another state's
    # rows), the key and the rule's run columns selected. Rows touched: every row of the state, once
    async for page in keyset_scope_pages(
        l3,
        table.name,
        table.key,
        types=types,
        scope_column=column,
        scope_values=[state],
        scope_array=f"{sql_cast(STRING_TYPE)}[]",
        page_size=page_size,
    ):
        rows_read += page.num_rows
        # the page to bytes on a thread (pyarrow writes with the lock let go), reduced to its runs in a worker before
        # the next page is read: one page of rows held at a time
        sent = await asyncio.to_thread(ipc_bytes, page)
        pieces.append(await workers.run(runs_job, rule, table.name, sent))
    if not pieces:
        return 0, 0, 0
    answer, decided, kept = await workers.run(decide_job, rule, tuple(pieces), decided_by)
    await writer(from_ipc(answer), record.decisions)
    return rows_read, decided, kept


def runs_job(rule: type[DeltaKeepRule], table: str, page: bytes) -> bytes:
    """a worker's reduction of one page of a table's rows to its distinct runs.

    :param rule: the table's keep rule (a class: it crosses as its name)
    :ptype rule: type[DeltaKeepRule]
    :param table: the table's name (a run's ``tbl``)
    :ptype table: str
    :param page: the page, Arrow IPC stream bytes
    :ptype page: bytes
    :return: its runs, ``RUN_SCHEMA``, Arrow IPC stream bytes
    :rtype: bytes
    """
    return ipc_bytes(rule.runs_of(table, from_ipc(page)).select(RUN_SCHEMA.names).cast(RUN_SCHEMA))


def decide_job(rule: type[DeltaKeepRule], pieces: tuple[bytes, ...], decided_by: str) -> tuple[bytes, int, int]:
    """a worker's decision of one state's runs: its pages' runs joined and made distinct, decided by the rule, stamped.

    :param rule: the table's keep rule
    :ptype rule: type[DeltaKeepRule]
    :param pieces: the state's pages' runs, each ``RUN_SCHEMA`` as Arrow IPC stream bytes
    :ptype pieces: tuple[bytes, ...]
    :param decided_by: what decided them (``fill:<fill_id>``)
    :ptype decided_by: str
    :return: the decisions (``DECISION_SCHEMA``, Arrow IPC stream bytes), how many, and how many keep their run
    :rtype: tuple[bytes, int, int]
    """
    joined = pa.concat_tables([from_ipc(piece) for piece in pieces])
    # a run spans many rows, so many pages name it: one row a run
    runs = joined.group_by(RUN_SCHEMA.names, use_threads=False).aggregate([]).select(RUN_SCHEMA.names).cast(RUN_SCHEMA)
    decisions = decision_rows(rule.decide(runs), rule_version=rule.version, decided_by=decided_by)
    kept = pc.sum(decisions.column("kept").cast(pa.int64())).as_py() or 0
    return ipc_bytes(decisions), decisions.num_rows, int(kept)


def _recorded_rule(table: FoldedTable) -> type[DeltaKeepRule]:
    """the table's keep rule, refused unless the table keeps a record and is read by a text state column in its key.

    :param table: the table
    :ptype table: FoldedTable
    :return: its rule
    :rtype: type[DeltaKeepRule]
    :raises ValueError: as :func:`fill_decisions` says
    """
    rule = table.keep
    if rule is None or not has_records(rule):
        raise ValueError(f"{table.name}: its keep rule keeps no decisions record (version 0); there is nothing to fill")
    if table.scope is None or table.scope[0] not in table.key:
        raise ValueError(f"{table.name}: a fill reads a state at a time, by a state column in the key; it has none")
    if not table.kinds:
        raise ValueError(f"{table.name}: a fill reads the table by its column types; make it FoldedTable.of")
    if dict(table.kinds)[table.scope[0]] != STRING_TYPE:
        raise ValueError(f"{table.name}: the record names a state as text; its state column {table.scope[0]!r} is not")
    return rule


def _read_types(table: FoldedTable, rule: type[DeltaKeepRule]) -> dict[str, Any]:
    """the columns a fill selects, onto their Arrow types as the rail answers them: the key, then the rule's run
    columns the key does not hold. Nothing else of the row is read.

    :param table: the table
    :ptype table: FoldedTable
    :param rule: its keep rule
    :ptype rule: type[DeltaKeepRule]
    :return: column -> Arrow type, in the order selected
    :rtype: dict[str, Any]
    :raises ValueError: when a run column is not one of the table's
    """
    kinds = dict(table.kinds)
    unknown = [name for name in rule.run_columns if name not in kinds]
    if unknown:
        raise ValueError(f"{table.name}: its keep rule's run columns {unknown} are not among its columns")
    selected = [*table.key, *(name for name in rule.run_columns if name not in table.key)]
    return rail_arrow_types([Column(name, kinds[name]) for name in selected])
