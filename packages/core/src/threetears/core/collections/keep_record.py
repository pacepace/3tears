"""the keep decisions record: which runs a table's keep rule keeps, so a rebuild reads only their rows.

**Why.** A rebuild of a feed table (a lost volume, a newly folded table, a reset) read every row the table holds in
L3 and let the keep rule (:class:`~threetears.core.collections.delta_keep.DeltaKeepRule`) drop most of them: run 19
read 48,247,186 rows in 1,344.9 s, about 16.0M of them kept (run 18 data). The record says, per (table, state, run,
rule), whether the rule keeps the run, so a rebuild reads the decisions by key and then only the kept runs' rows by
key: about 16.0M rows plus at most about 1.1M decisions.

**Two tables, declared by the product** (it names them in its table list; 3tears gives their schemas):

- the decisions (:func:`keep_decisions_schema`): one row a (state, table, group, model, rule, instant, run), versioned
  (``row_versions(scope="state")``): a write is a new version of its key, the newest wins, nothing is updated or
  deleted in place. Each LSF load writes its decisions under its own write version; a decision that turns a kept run
  to let go is a newer version of the same key. Sized at run 18: 538,566 decisions at rest for the six feeds, 45,231
  kept; a load writes 518 to 4,681 new ones plus 74 to 292 that turn kept to let go, under 1% of its rows;
- the cover (:func:`keep_cover_schema`): one row a (table, state) the fill has decided, with the rule version it
  decided by. The fill writes it last, so until it lands a rebuild trusts only the older cover (or refuses: the
  record is built beside and swapped whole, :class:`KeptRecordMissingError`).

**Why a decision is safe even when wrong in one direction.** The rule is monotone: a run let go is never kept again,
and a decision made over any subset of a group's runs that holds the run never drops a run the full set keeps. So a
decision made from part of the history can only keep too much, never drop too much. Keeping too much costs extra rows
read at a rebuild, and the publish step still applies the keep rule to what was read, so the full is exact either way.
Dropping too much would be missing data; no path here can do it, because every dropped decision comes from real runs.

**Instants are whole microseconds.** A run's time is ``instant``, BIGINT microseconds since the epoch, in L3 and in
every Arrow schema here (L3 declares no float column, and a whole number is an exact key that range-scans cleanly).
The keep rule's float-seconds index converts once at the edge (:func:`instant_micros`).

**A NULL group or instant is a stored sentinel** (lead ruling, 2026-12-08). Reports' feeds hold rows with no office
(``grp``) and runs with no data time (``instant``), and both are key columns, which hold no NULL. One place encodes
them: :func:`encode_run_keys` stores a NULL ``grp`` as the empty string and a NULL ``instant`` as 0, and refuses a real
empty ``grp`` or a real instant of 0 (it would read back as NULL); :func:`decode_run_keys` turns them back. Every
writer here (:func:`decision_rows`) and every reader (:func:`read_decisions`, :func:`read_heads`, :func:`read_spans`,
and the groups they are asked for) goes through them, so the sentinels never leave this module.

**Reads, each by key** (rows touched a change; never the table whole):

- :func:`read_cover`: the table's cover rows by the prefix ``(tbl)``: the states covered, plus ``*``; at most 52 a
  table;
- :func:`read_decisions`: one state's decisions of one table by the prefix ``(state, tbl)``, each key's newest version
  (every version of the prefix read once); 538,566 for all six feeds at once (run 18), read only at a rebuild;
- :func:`read_heads`: each group's last run by the prefix ``(state, tbl, grp, model, rule)``, a backward seek of the
  key a group (:func:`threetears.core.keyed.prefix_bounds.read_prefix_heads_arrow`): one row a group;
- :func:`read_spans`: each group's runs whose instant lies in a span given for it, a range of the key a span
  (:func:`threetears.core.keyed.prefix_bounds.read_prefix_ranges_arrow`): the runs inside the spans, set by the
  rule's ``young_seconds`` and never by the night's length. A group's spans are disjoint (the caller makes them so),
  so each run is read once and nothing is deduplicated after the read.

Writes are appends of new versions (3tears' versioned append: one COPY a page, no row read back), built here as Arrow
(:func:`decision_rows`, :func:`cover_rows`) and written by the caller under the write version it holds.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from threetears.core.arrow_keys import key_codes
from threetears.core.backends.protocol import L3_RAIL_ROW_CAP
from threetears.core.collections.schema_backed import (
    BIGINT_TYPE,
    BOOL_TYPE,
    INT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
)
from threetears.core.ddl.row_epoch import row_versions
from threetears.core.eviction import Declared, Policy
from threetears.core.keyed import KeyBatch, KeyColumns
from threetears.core.keyed.prefix_bounds import read_prefix_heads_arrow, read_prefix_ranges_arrow
from threetears.core.keyed.prefix_pages import read_prefix_pages_arrow
from threetears.core.tenancy import TENANT_BY_SCHEMA
from threetears.interfaces.errors import PicklesWhole

#: the exported surface: what a product or another module calls. COVER_SCHEMA, the cover reads' answer, is not
#: exported: no caller outside this module names it.
__all__ = [
    "DECISION_SCHEMA",
    "GROUP_SCHEMA",
    "RUN_SCHEMA",
    "SPAN_SCHEMA",
    "KeepRecord",
    "KeptRecordMissingError",
    "cover_rows",
    "decision_rows",
    "decode_run_keys",
    "encode_run_keys",
    "instant_micros",
    "keep_cover_schema",
    "keep_decisions_schema",
    "read_cover",
    "read_decisions",
    "read_heads",
    "read_spans",
]

#: one run of one rule of one group: the decisions' key without the epoch
RUN_SCHEMA: Final = pa.schema(
    [
        ("state", pa.string()),
        ("tbl", pa.string()),
        ("grp", pa.string()),
        ("model", pa.string()),
        ("rule", pa.int32()),
        ("instant", pa.int64()),
        ("run_id", pa.int64()),
    ]
)

#: a decision: a run, whether the rule keeps it, the rule's version that decided it, and who decided it
DECISION_SCHEMA: Final = pa.schema(
    [*RUN_SCHEMA, ("kept", pa.bool_()), ("rule_version", pa.int32()), ("decided_by", pa.string())]
)

#: a (table, state) the fill has covered, or ``*`` for every state with no rows when it ran
COVER_SCHEMA: Final = pa.schema(
    [
        ("tbl", pa.string()),
        ("state", pa.string()),
        ("rule_version", pa.int32()),
        ("fill_id", pa.string()),
        ("decisions", pa.int64()),
    ]
)

#: the cover row's state that covers every state with no rows when a fill of every state ran; the fill writes it and
#: the rebuild's cover check reads it, so both spell it from here
EVERY_STATE_COVER: Final = "*"

#: a rule's group in one state of one table: the decisions' key up to the run
GROUP_SCHEMA: Final = pa.schema([field for field in RUN_SCHEMA if field.name not in ("instant", "run_id")])

#: a span of a group's instants, ``[lo, hi]`` (whole microseconds), that :func:`read_spans` reads
SPAN_SCHEMA: Final = pa.schema([*GROUP_SCHEMA, ("lo", pa.int64()), ("hi", pa.int64())])

#: the decisions' key, in order (its HASH lead the state); the epoch follows it, newest first
_DECISIONS_KEY: Final = ("state", "tbl", "grp", "model", "rule", "instant", "run_id")

#: the cover's key, in order
_COVER_KEY: Final = ("tbl", "state")

#: how many of the decisions' key columns a group is (its prefix: state, tbl, grp, model, rule)
_GROUP_WIDTH: Final = len(GROUP_SCHEMA.names)

#: the group columns' SQL types, as a key batch of groups casts them
_GROUP_CASTS: Final = ("text", "text", "text", "text", "integer")

#: the key columns after a group, the order a group's head is its last in
_RUN_ORDER: Final = ("instant", "run_id")

#: the cover's scope prefix in the scope epochs table: its scope is the table, apart from the states' scopes
_COVER_SCOPE_PREFIX: Final = "keep:"

#: each record's columns read, onto their Arrow types (read-only)
_DECISION_TYPES: Final[Mapping[str, Any]] = MappingProxyType({field.name: field.type for field in DECISION_SCHEMA})
_COVER_TYPES: Final[Mapping[str, Any]] = MappingProxyType({field.name: field.type for field in COVER_SCHEMA})

#: the rows a keyset page of the record keeps: under the L3 rail's cap a statement (a page asks for one row more)
_PAGE: Final = L3_RAIL_ROW_CAP - 1

#: microseconds a second (:func:`instant_micros`)
_MICROS: Final = 1_000_000

#: what a NULL group is stored as in the record's key (:func:`encode_run_keys`)
_NO_GROUP: Final = ""

#: what a NULL instant is stored as in the record's key (:func:`encode_run_keys`)
_NO_INSTANT: Final = 0

#: neither record table is cached in a process's SQLite L1: only the writer reads them, by key from L3
_EVICTION: Final = Declared(Policy.EVICTABLE, "read only by the LSF writer, by key from L3; never cached in an L1")


def keep_decisions_schema(name: str, *, epochs: str, scope_prefix: str) -> TableSchema:
    """the decisions table, for the product to declare among its tables.

    Versioned by the state: every write a new version of its key, newest first, scoped as the product's feed tables
    are (``scope_prefix``), so a load's decisions raise the scope its rows raise. No index past the versioned table's
    own ``(state, epoch)`` restore index, and no trigger (a versioned table carries none). Not delta-files and not
    followed by any copy: only the writer reads it.

    :param name: the table's name (reports: ``lsf_keep_decisions``)
    :ptype name: str
    :param epochs: the scope epochs table naming its scopes
    :ptype epochs: str
    :param scope_prefix: what that table writes before a state (reports' LSF scope)
    :ptype scope_prefix: str
    :return: the schema, keyed ``(state, tbl, grp, model, rule, instant, run_id)``
    :rtype: TableSchema
    """
    return TableSchema(
        tenancy=TENANT_BY_SCHEMA,
        name=name,
        primary_key=_DECISIONS_KEY,
        columns=[
            Column("state", STRING_TYPE),
            Column("tbl", STRING_TYPE),
            Column("grp", STRING_TYPE),
            Column("model", STRING_TYPE),
            Column("rule", INT_TYPE),
            Column("instant", BIGINT_TYPE),
            Column("run_id", BIGINT_TYPE),
            Column("kept", BOOL_TYPE),
            Column("rule_version", INT_TYPE),
            Column("decided_by", STRING_TYPE),
        ],
        row_epoch=row_versions("state", epochs=epochs, scope_prefix=scope_prefix),
        l1_eviction=_EVICTION,
    )


def keep_cover_schema(name: str, *, epochs: str) -> TableSchema:
    """the cover table, for the product to declare among its tables.

    Versioned by the table (scope prefix ``keep:``): one row a (table, state) the fill decided, the fill's ``*`` row
    for every state that held no rows. No index past its restore index, no trigger.

    :param name: the table's name (reports: ``lsf_keep_cover``)
    :ptype name: str
    :param epochs: the scope epochs table naming its scopes
    :ptype epochs: str
    :return: the schema, keyed ``(tbl, state)``
    :rtype: TableSchema
    """
    return TableSchema(
        tenancy=TENANT_BY_SCHEMA,
        name=name,
        primary_key=_COVER_KEY,
        columns=[
            Column("tbl", STRING_TYPE),
            Column("state", STRING_TYPE),
            Column("rule_version", INT_TYPE),
            Column("fill_id", STRING_TYPE),
            Column("decisions", BIGINT_TYPE),
        ],
        row_epoch=row_versions("tbl", epochs=epochs, scope_prefix=_COVER_SCOPE_PREFIX),
        l1_eviction=_EVICTION,
    )


@dataclass(frozen=True, slots=True)
class KeepRecord:
    """where a product keeps its decisions record, and how its operator fills it.

    :ivar decisions: the decisions table (reports: ``"lsf_keep_decisions"``)
    :ivar cover: the cover table (reports: ``"lsf_keep_cover"``)
    :ivar fill_command: the command that fills the record for one table and state, text with ``{table}`` and
        ``{state}``, named in :class:`KeptRecordMissingError`
    """

    decisions: str
    cover: str
    fill_command: str


class KeptRecordMissingError(PicklesWhole, RuntimeError):
    """a state holds rows in L3 but its kept-rows record cannot be trusted, so the rebuild will not read it."""

    def __init__(self, table: str, state: str, why: str, command: str) -> None:
        """the refusal of one state's rebuild, its message naming the table, the state, why and the fill command.

        :param table: the table the rebuild reads
        :ptype table: str
        :param state: the state whose record cannot be trusted
        :ptype state: str
        :param why: why not (``no cover``, ``rule version N, rule is M``, ``no kept run``)
        :ptype why: str
        :param command: the fill command for that table and state
        :ptype command: str
        """
        super().__init__(
            f"{table}: state {state} has rows in L3 but its kept-rows record cannot be trusted ({why}). The rebuild "
            f"reads only kept rows and never reads a state whole. Run the fill; the rebuild then goes on by itself: "
            f"{command}"
        )
        self.table = table
        self.state = state
        self.why = why
        self.command = command


def instant_micros(seconds: Any) -> Any:
    """a keep index's instants (float seconds since the epoch, as ``KEEP_INDEX_SCHEMA`` holds them) as the record's
    whole microseconds, each rounded to the nearest. The one conversion between the two.

    :param seconds: the instants, float seconds
    :ptype seconds: pyarrow.Array | pyarrow.ChunkedArray
    :return: the instants, int64 microseconds
    :rtype: pyarrow.Array | pyarrow.ChunkedArray
    """
    return pc.round(pc.multiply(seconds.cast(pa.float64()), float(_MICROS))).cast(pa.int64())


def encode_run_keys(rows: pa.Table) -> pa.Table:
    """``rows`` as the record's key stores them: a NULL ``grp`` as the empty string, a NULL ``instant`` as 0 (each
    column only where ``rows`` holds it). The one encoder: every write and every key a read asks for goes through it.

    :param rows: rows holding ``grp``, ``instant`` or both (runs, decisions, groups)
    :ptype rows: pyarrow.Table
    :return: the rows, those columns encoded
    :rtype: pyarrow.Table
    :raises ValueError: when a real ``grp`` is the empty string or a real ``instant`` is 0: stored as they are, each
        would read back as NULL
    """
    for name, sentinel, kind in (("grp", _NO_GROUP, pa.string()), ("instant", _NO_INSTANT, pa.int64())):
        if name not in rows.column_names:
            continue
        column = rows.column(name)
        if pc.any(pc.equal(column, pa.scalar(sentinel, kind))).as_py():
            raise ValueError(
                f"the keep record stores a NULL {name} as {sentinel!r}, so a real {name} of {sentinel!r} would read "
                "back as NULL; it is refused"
            )
        rows = rows.set_column(rows.schema.get_field_index(name), name, pc.fill_null(column, pa.scalar(sentinel, kind)))
    return rows


def decode_run_keys(rows: pa.Table) -> pa.Table:
    """``rows`` as read from the record's key, its sentinels NULL again: an empty ``grp`` and an ``instant`` of 0
    (each column only where ``rows`` holds it). The one decoder: every read of the record goes through it.

    :param rows: rows read from the record
    :ptype rows: pyarrow.Table
    :return: the rows, those columns decoded
    :rtype: pyarrow.Table
    """
    for name, sentinel in (("grp", _NO_GROUP), ("instant", _NO_INSTANT)):
        if name not in rows.column_names:
            continue
        column = rows.column(name)
        stored = pc.equal(column, pa.scalar(sentinel, column.type))
        decoded = pc.if_else(stored, pa.scalar(None, column.type), column)
        rows = rows.set_column(rows.schema.get_field_index(name), name, decoded)
    return rows


async def read_cover(l3: Any, record: KeepRecord, table: str) -> pa.Table:
    """the cover rows of one table: each state the fill decided, and ``*``.

    By key: the prefix ``(tbl)``, each key's newest version. Rows touched: the table's cover rows, at most 52 (51
    states and ``*``), every version of them.

    :param l3: the L3 reader
    :ptype l3: Any
    :param record: the record
    :ptype record: KeepRecord
    :param table: the table whose cover is read
    :ptype table: str
    :return: the rows, ``COVER_SCHEMA``
    :rtype: pyarrow.Table
    """
    pages = read_prefix_pages_arrow(
        l3,
        record.cover,
        key=_keep_cover_key(),
        prefix=KeyBatch(_keep_cover_key()[:1], [[table]], ("text",)),
        types=_COVER_TYPES,
        page_size=_PAGE,
    )
    return await _joined(pages, COVER_SCHEMA)


async def read_decisions(l3: Any, record: KeepRecord, table: str, state: str) -> pa.Table:
    """one state's decisions of one table, each key's newest version.

    By key: the prefix ``(state, tbl)``, a keyset page at a time under the rail's cap. Rows touched: that state's
    decisions of the table, every version once (538,566 for all six feeds' states at once, run 18). Read only at a
    rebuild, never on a load's path.

    :param l3: the L3 reader
    :ptype l3: Any
    :param record: the record
    :ptype record: KeepRecord
    :param table: the table
    :ptype table: str
    :param state: the state
    :ptype state: str
    :return: the decisions, ``DECISION_SCHEMA``
    :rtype: pyarrow.Table
    """
    pages = read_prefix_pages_arrow(
        l3,
        record.decisions,
        key=_keep_decisions_key(),
        prefix=KeyBatch(_keep_decisions_key()[:2], [[state], [table]], ("text", "text")),
        types=_DECISION_TYPES,
        page_size=_PAGE,
    )
    read = await _joined(pages, DECISION_SCHEMA)
    # a state's every decision (hundreds of thousands at a night's size): decoded on a thread, never on the loop
    return await asyncio.to_thread(decode_run_keys, read)


async def read_heads(l3: Any, record: KeepRecord, groups: pa.Table) -> pa.Table:
    """each group's newest decided run (its last key by instant, then run), as its newest version.

    By key: the prefix ``(state, tbl, grp, model, rule)`` a group, a backward seek of the decisions' key that stops at
    its last entry (:func:`~threetears.core.keyed.prefix_bounds.read_prefix_heads_arrow`). Rows touched: one row a
    group (and that run's versions down to its newest). A group with no decision answers none.

    :param l3: the L3 reader
    :ptype l3: Any
    :param record: the record
    :ptype record: KeepRecord
    :param groups: the groups, ``GROUP_SCHEMA``
    :ptype groups: pyarrow.Table
    :return: one decision a group that holds any, ``DECISION_SCHEMA``
    :rtype: pyarrow.Table
    """
    if groups.num_rows == 0:
        return DECISION_SCHEMA.empty_table()
    heads = await read_prefix_heads_arrow(
        l3,
        record.decisions,
        prefixes=KeyBatch(_keep_decisions_key()[:_GROUP_WIDTH], _group_columns(encode_run_keys(groups)), _GROUP_CASTS),
        order_by=_RUN_ORDER,
        types=_DECISION_TYPES,
    )
    # a row a group, thousands of them: on a thread, as read_spans' rows
    return await asyncio.to_thread(_decisions, heads)


async def read_spans(l3: Any, record: KeepRecord, spans: pa.Table) -> pa.Table:
    """each group's decisions whose instant lies in a span given for it, each key's newest version, each once.

    **A group's spans are disjoint**: no instant lies in two spans of one group (spans that only touch, one's ``hi``
    just below the next's ``lo``, are disjoint). The caller makes them so where it makes them; a run then lies in at
    most one span, the read answers it once, and nothing is deduplicated here. Spans that overlap are refused before
    anything is read (:func:`_refuse_overlapping_spans`), never answered twice and never merged here.

    By key: the prefix ``(state, tbl, grp, model, rule)`` and ``instant BETWEEN lo AND hi`` on the key, one range of
    the decisions' key a span (:func:`~threetears.core.keyed.prefix_bounds.read_prefix_ranges_arrow`). Rows touched:
    the runs of those groups inside the spans (the load sets them from the rule's ``young_seconds``, never from the
    night's length), every version of them, each run's once.

    :param l3: the L3 reader
    :ptype l3: Any
    :param record: the record
    :ptype record: KeepRecord
    :param spans: the spans, ``SPAN_SCHEMA``, a group's disjoint
    :ptype spans: pyarrow.Table
    :return: the decisions, ``DECISION_SCHEMA``
    :rtype: pyarrow.Table
    :raises ValueError: when two spans of one group overlap
    """
    if spans.num_rows == 0:
        return DECISION_SCHEMA.empty_table()
    encoded = encode_run_keys(spans)
    _refuse_overlapping_spans(encoded)
    read = await read_prefix_ranges_arrow(
        l3,
        record.decisions,
        prefixes=KeyBatch(_keep_decisions_key()[:_GROUP_WIDTH], _group_columns(encoded), _GROUP_CASTS),
        column="instant",
        lo=spans.column("lo").combine_chunks(),
        hi=spans.column("hi").combine_chunks(),
        types=_DECISION_TYPES,
    )
    # Every row read is decoded, so on a thread: Arrow's kernels let the interpreter lock go, and the loop goes on. Of
    # 120,000 decisions it is ~1 ms of CPU on a quiet host, but it writes fresh pages for every column, and on a virtual
    # machine that must ask its host for each it held the loop 0.47 s (#1628, 2026-12-21)
    return await asyncio.to_thread(_decisions, read)


def _refuse_overlapping_spans(spans: pa.Table) -> None:
    """refuse spans of which two of one group overlap (:func:`read_spans`' contract).

    Why here and what it costs: it runs on the caller's thread (the serving loop, for a load's read) over the spans
    alone, never the rows read: the groups coded once (Arrow's hash kernels over the five group columns), the spans
    sorted by group then ``lo`` (NumPy), and each span's ``lo`` compared with the ``hi`` before it in its group. A
    load's spans number a few hundred to a few thousand (two at most a group): the check with the encode before it
    took 0.16 ms of CPU at 1,000 spans and 0.50 ms at 6,000 on a laptop (2026-12-09). Before, the rows read were deduplicated
    here instead, hashing every column of every row: 1.2 ms of CPU at 6,000 rows read, 6.1 ms at 36,000, 19.4 ms at
    120,000 on a laptop (2026-12-09), about 2.7 times that on the pods; prod's watchdog caught it holding the loop
    (``read_spans`` -> ``distinct_keys``, 3tears 0.96.7, 2026-12-09).

    :param spans: the spans, ``SPAN_SCHEMA``, their group columns encoded (:func:`encode_run_keys`)
    :ptype spans: pyarrow.Table
    :return: nothing
    :rtype: None
    :raises ValueError: naming the first group with two overlapping spans and both spans
    """
    if spans.num_rows < 2:
        return
    (groups,) = key_codes([spans], GROUP_SCHEMA.names)
    lo = spans.column("lo").to_numpy()
    hi = spans.column("hi").to_numpy()
    order = np.lexsort((lo, groups))
    same = groups[order][1:] == groups[order][:-1]
    overlapping = np.flatnonzero(same & (lo[order][1:] <= hi[order][:-1]))
    if overlapping.size == 0:
        return
    first, second = int(order[overlapping[0]]), int(order[overlapping[0] + 1])
    group = {name: decode_run_keys(spans.slice(first, 1)).column(name)[0].as_py() for name in GROUP_SCHEMA.names}
    raise ValueError(
        f"read_spans reads a group's spans disjoint, so each run is read once; group {group} has overlapping spans "
        f"[{lo[first]}, {hi[first]}] and [{lo[second]}, {hi[second]}]: merge them where the spans are made"
    )


def decision_rows(runs: pa.Table, *, rule_version: int, decided_by: str) -> pa.Table:
    """the decisions to write, from runs and their decisions: ``RUN_SCHEMA`` plus ``kept``, stamped with the rule's
    version and who decided.

    :param runs: the runs decided, ``RUN_SCHEMA`` plus ``kept`` (a rule's :meth:`~threetears.core.collections.
        delta_keep.DeltaKeepRule.decide` answer)
    :ptype runs: pyarrow.Table
    :param rule_version: the keep rule's version that decided them
    :ptype rule_version: int
    :param decided_by: ``load:<version>`` or ``fill:<fill_id>``
    :ptype decided_by: str
    :return: the rows, ``DECISION_SCHEMA``
    :rtype: pyarrow.Table
    :raises ValueError: when a column of ``RUN_SCHEMA`` or ``kept`` is missing
    """
    needed = [*RUN_SCHEMA.names, "kept"]
    missing = [name for name in needed if name not in runs.column_names]
    if missing:
        raise ValueError(f"a decision names its run and whether it is kept; the runs lack {missing}")
    count = runs.num_rows
    stamped = encode_run_keys(runs.select(needed)).append_column(
        "rule_version", pa.repeat(pa.scalar(rule_version, pa.int32()), count)
    )
    stamped = stamped.append_column("decided_by", pa.repeat(pa.scalar(decided_by, pa.string()), count))
    return stamped.cast(DECISION_SCHEMA)


def cover_rows(
    table: str, states: Sequence[str], *, rule_version: int, fill_id: str, decisions: Sequence[int]
) -> pa.Table:
    """the cover rows a fill writes last: one a state it decided (``*`` for every state with no rows), each with the
    decisions it wrote there.

    :param table: the table the fill decided
    :ptype table: str
    :param states: the states, ``*`` among them when the fill covered every state
    :ptype states: Sequence[str]
    :param rule_version: the rule version the fill decided by
    :ptype rule_version: int
    :param fill_id: the fill run (uuid7 hex)
    :ptype fill_id: str
    :param decisions: the decisions written for each state, in ``states``' order
    :ptype decisions: Sequence[int]
    :return: the rows, ``COVER_SCHEMA``
    :rtype: pyarrow.Table
    :raises ValueError: when ``decisions`` does not give one count a state
    """
    if len(decisions) != len(states):
        raise ValueError(f"a cover row a state: {len(states)} states, {len(decisions)} decision counts")
    count = len(states)
    return pa.table(
        {
            "tbl": pa.repeat(pa.scalar(table, pa.string()), count),
            "state": pa.array(states, pa.string()),
            "rule_version": pa.repeat(pa.scalar(rule_version, pa.int32()), count),
            "fill_id": pa.repeat(pa.scalar(fill_id, pa.string()), count),
            "decisions": pa.array(decisions, pa.int64()),
        },
        schema=COVER_SCHEMA,
    )


def _keep_decisions_key() -> KeyColumns:
    """the decisions' key, declared as one (``KeyColumns``): each read names a leading part of it as its prefix, which
    the no-whole-reads walk then judges a keyed read.

    :return: the key
    :rtype: KeyColumns
    """
    return _DECISIONS_KEY


def _keep_cover_key() -> KeyColumns:
    """the cover's key, declared as one (``KeyColumns``), as :func:`_keep_decisions_key`.

    :return: the key
    :rtype: KeyColumns
    """
    return _COVER_KEY


async def _joined(pages: AsyncIterator[pa.Table], schema: pa.Schema) -> pa.Table:
    """a prefix read's pages as one table of ``schema`` (zero-copy: the pages' batches side by side).

    :param pages: the pages
    :ptype pages: AsyncIterator[pyarrow.Table]
    :param schema: the record's Arrow schema
    :ptype schema: pyarrow.Schema
    :return: the rows
    :rtype: pyarrow.Table
    """
    read = [page.cast(schema) async for page in pages]
    return pa.concat_tables(read) if read else schema.empty_table()


def _group_columns(rows: pa.Table) -> list[pa.Array]:
    """the group columns of ``rows`` (``GROUP_SCHEMA``'s, the decisions' key up to the run), each one Arrow array.

    :param rows: rows holding the group columns (``GROUP_SCHEMA``, or ``SPAN_SCHEMA``)
    :ptype rows: pyarrow.Table
    :return: the columns, in key order
    :rtype: list[pyarrow.Array]
    """
    return [rows.column(column).combine_chunks() for column in GROUP_SCHEMA.names]


def _decisions(read: pa.Table) -> pa.Table:
    """a read's decisions in ``DECISION_SCHEMA``'s columns and types, their stored sentinels NULL again.

    :param read: the read's rows
    :ptype read: pyarrow.Table
    :return: the decisions
    :rtype: pyarrow.Table
    """
    return decode_run_keys(read.select(DECISION_SCHEMA.names).cast(DECISION_SCHEMA))
