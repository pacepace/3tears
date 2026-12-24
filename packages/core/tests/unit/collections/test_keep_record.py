"""the keep decisions record (:mod:`threetears.core.collections.keep_record`): its tables' declarations, the rows a
load and a fill write, the refusal a rebuild raises, and each read by its key.

The prefix reads (``read_cover``, ``read_decisions``) run on an in-process DuckDB behind a reader that names no
dialect, so the keyed helpers take it for L3 and read each key's newest live version, as
``tests/unit/test_keyed_newest_versions.py`` does. The group reads (``read_heads``, ``read_spans``) are checked at
their call boundary: the shared prefix reads they call (:mod:`threetears.core.keyed.prefix_bounds`) are stood in, so
each test proves what the record asks of them and what it makes of their answer. Their statements and plans are that
module's tests.
"""

from __future__ import annotations

import pickle
import threading
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
duckdb = pytest.importorskip("duckdb")

from threetears.core.collections import keep_record  # noqa: E402
from threetears.core.collections.keep_record import (  # noqa: E402
    COVER_SCHEMA,
    DECISION_SCHEMA,
    GROUP_SCHEMA,
    RUN_SCHEMA,
    SPAN_SCHEMA,
    KeepRecord,
    KeptRecordMissingError,
    cover_rows,
    decision_rows,
    decode_run_keys,
    encode_run_keys,
    instant_micros,
    keep_cover_schema,
    keep_decisions_schema,
    read_cover,
    read_decisions,
    read_heads,
    read_spans,
)
from threetears.core.ddl.row_epoch import scope_epoch_index_name  # noqa: E402
from threetears.core.keyed import KeyBatch, ThreadedDuckDB  # noqa: E402

_DECISIONS = "kr_keep_decisions"
_COVER = "kr_keep_cover"
_EPOCHS = "kr_scope_epochs"

#: the two tables as a product declares them (declaring registers each as versioned, so every read is a newest read)
_DECISIONS_SCHEMA = keep_decisions_schema(_DECISIONS, epochs=_EPOCHS, scope_prefix="lsf:")
_COVER_SCHEMA = keep_cover_schema(_COVER, epochs=_EPOCHS)

_RECORD = KeepRecord(
    decisions=_DECISIONS,
    cover=_COVER,
    fill_command="scripts/keep-fill.sh --env local --table {table} --state {state} --yes --wait",
)

_DECISIONS_DDL = (
    "(state VARCHAR, tbl VARCHAR, grp VARCHAR, model VARCHAR, rule INTEGER, instant BIGINT, run_id BIGINT, "
    "kept BOOLEAN, rule_version INTEGER, decided_by VARCHAR, epoch BIGINT, gone BOOLEAN NOT NULL DEFAULT false, "
    "PRIMARY KEY (state, tbl, grp, model, rule, instant, run_id, epoch))"
)
_COVER_DDL = (
    "(tbl VARCHAR, state VARCHAR, rule_version INTEGER, fill_id VARCHAR, decisions BIGINT, epoch BIGINT, "
    "gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (tbl, state, epoch))"
)

#: one run's time, whole microseconds since the epoch
_T0 = 1_762_300_800_000_000


@pytest.fixture
def db() -> Iterator[Any]:
    """the two record tables and the run markers every newest read consults, empty."""
    conn = duckdb.connect()
    conn.execute(f"CREATE TABLE {_DECISIONS} {_DECISIONS_DDL}")
    conn.execute(f"CREATE TABLE {_COVER} {_COVER_DDL}")
    conn.execute(
        "CREATE TABLE threetears_run_markers (table_name VARCHAR, scope VARCHAR, prefix VARCHAR, epoch BIGINT)"
    )
    yield conn
    conn.close()


class _L3:
    """an L3 reader answering from DuckDB: it names no dialect, so every helper takes it for L3; it keeps every
    statement it was sent and its parameters."""

    def __init__(self, conn: Any) -> None:
        self._inner = ThreadedDuckDB(conn)
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.sent.append((query, params))
        return await self._inner.fetch(query, *params)


def _decision(state: str, tbl: str, run_id: int, *, kept: bool, epoch: int, grp: str = "pres", rule: int = 1) -> str:
    """one stored version of a decision, as an INSERT's values."""
    return (
        f"('{state}', '{tbl}', '{grp}', 'm1', {rule}, {_T0 + run_id * 60_000_000}, {run_id}, {str(kept).lower()}, 1, "
        f"'load:{epoch}', {epoch}, false)"
    )


def _seed(conn: Any, *values: str) -> None:
    conn.execute(f"INSERT INTO {_DECISIONS} VALUES {', '.join(values)}")


def _runs(count: int, *, state: str = "PA", grp: str = "pres") -> Any:
    """``count`` runs of one group, ``RUN_SCHEMA``."""
    return pa.table(
        {
            "state": [state] * count,
            "tbl": ["lsf_feed_race"] * count,
            "grp": [grp] * count,
            "model": ["m1"] * count,
            "rule": pa.array([1] * count, pa.int32()),
            "instant": pa.array([_T0 + run * 60_000_000 for run in range(count)], pa.int64()),
            "run_id": pa.array(list(range(count)), pa.int64()),
        },
        schema=RUN_SCHEMA,
    )


def _groups(*grps: str) -> Any:
    """one group a name, in PA's ``lsf_feed_race``, ``GROUP_SCHEMA``."""
    count = len(grps)
    return pa.table(
        {
            "state": ["PA"] * count,
            "tbl": ["lsf_feed_race"] * count,
            "grp": list(grps),
            "model": ["m1"] * count,
            "rule": pa.array([1] * count, pa.int32()),
        },
        schema=GROUP_SCHEMA,
    )


# -- the declarations --------------------------------------------------------------------------------------------------


def test_the_record_tables_are_versioned_and_keyed_as_the_contract_says() -> None:
    """Flips if either table's key, epoch or scope drifts from the contract the product declares them by."""
    assert _DECISIONS_SCHEMA.pk_columns == ("state", "tbl", "grp", "model", "rule", "instant", "run_id")
    assert _DECISIONS_SCHEMA.stored_key[-1] == "epoch"
    assert _DECISIONS_SCHEMA.row_epoch is not None and _DECISIONS_SCHEMA.row_epoch.scope == "state"
    assert _DECISIONS_SCHEMA.row_epoch.scope_prefix == "lsf:"
    assert _COVER_SCHEMA.pk_columns == ("tbl", "state")
    assert _COVER_SCHEMA.row_epoch is not None and _COVER_SCHEMA.row_epoch.scope == "tbl"
    assert _COVER_SCHEMA.row_epoch.scope_prefix == "keep:"
    assert not _DECISIONS_SCHEMA.delta_files and not _COVER_SCHEMA.delta_files


@pytest.mark.parametrize("schema", [_DECISIONS_SCHEMA, _COVER_SCHEMA], ids=["decisions", "cover"])
def test_no_trigger_on_the_record_tables(schema: Any) -> None:
    """Flips if a record table's DDL creates a trigger: a per-row trigger switches off YugabyteDB's write batching."""
    statements = [str(each) for each in schema.create_statements(yugabyte=True)]
    assert statements
    assert not [each for each in statements if "CREATE TRIGGER" in each.upper()]


@pytest.mark.parametrize("schema", [_DECISIONS_SCHEMA, _COVER_SCHEMA], ids=["decisions", "cover"])
def test_schema_declares_no_other_index(schema: Any) -> None:
    """Flips if a record table declares an index past its versioned restore index (each one more write a decision)."""
    assert [index.name for index in schema.indexes] == [scope_epoch_index_name(schema.name)]
    statements = [str(each) for each in schema.create_statements(yugabyte=True)]
    indexes = [each for each in statements if "CREATE INDEX" in each.upper() or "CREATE UNIQUE INDEX" in each.upper()]
    assert len(indexes) == 1, indexes
    assert scope_epoch_index_name(schema.name) in indexes[0]


# -- the rows written --------------------------------------------------------------------------------------------------


def test_cover_rows_and_decision_rows_have_the_declared_schemas() -> None:
    """Flips if a load's or a fill's rows drift from the record's Arrow schemas, or lose a run, a count or a stamp."""
    runs = _runs(3).append_column("kept", pa.array([True, False, True]))
    decided = decision_rows(runs, rule_version=1, decided_by="load:42")
    assert decided.schema == DECISION_SCHEMA
    assert decided.column("run_id").to_pylist() == [0, 1, 2]
    assert decided.column("kept").to_pylist() == [True, False, True]
    assert set(decided.column("rule_version").to_pylist()) == {1}
    assert set(decided.column("decided_by").to_pylist()) == {"load:42"}
    covered = cover_rows("lsf_feed_race", ["PA", "*"], rule_version=1, fill_id="0193ab", decisions=[3, 0])
    assert covered.schema == COVER_SCHEMA
    assert covered.column("state").to_pylist() == ["PA", "*"]
    assert covered.column("decisions").to_pylist() == [3, 0]
    assert set(covered.column("tbl").to_pylist()) == {"lsf_feed_race"}


def test_decision_rows_refuse_runs_without_a_decision() -> None:
    """Flips if runs with no ``kept`` column are written as decisions."""
    with pytest.raises(ValueError, match="kept"):
        decision_rows(_runs(1), rule_version=1, decided_by="load:1")


def test_cover_rows_refuse_a_count_short() -> None:
    """Flips if a cover row could be written with no decisions count for its state."""
    with pytest.raises(ValueError, match="2 states, 1 decision counts"):
        cover_rows("lsf_feed_race", ["PA", "*"], rule_version=1, fill_id="0193ab", decisions=[3])


def test_instants_convert_to_whole_microseconds_rounded() -> None:
    """Flips if the keep index's float seconds lose or shift a run's instant on the way into the record's key."""
    seconds = pa.array([1_762_300_800.0, 1_762_300_800.0000004, 1_762_300_860.9999996, 0.0000005], pa.float64())
    assert instant_micros(seconds).to_pylist() == [
        1_762_300_800_000_000,
        1_762_300_800_000_000,
        1_762_300_861_000_000,
        0,
    ]
    assert instant_micros(seconds).type == pa.int64()


def test_a_null_group_and_a_null_instant_round_trip_through_the_record(db: Any) -> None:
    """Flips if a run with no office or no data time cannot be written (both are key columns), or reads back as
    anything but NULL."""
    runs = _runs(2).set_column(2, "grp", pa.array([None, "pres"], pa.string()))
    runs = runs.set_column(5, "instant", pa.array([_T0, None], pa.int64()))
    decided = decision_rows(runs.append_column("kept", pa.array([True, False])), rule_version=1, decided_by="load:3")
    assert decided.column("grp").to_pylist() == ["", "pres"]
    assert decided.column("instant").to_pylist() == [_T0, 0]
    assert decided.column("grp").null_count == 0 and decided.column("instant").null_count == 0
    back = decode_run_keys(decided)
    assert back.column("grp").to_pylist() == [None, "pres"]
    assert back.column("instant").to_pylist() == [_T0, None]
    assert encode_run_keys(back).equals(decided)


@pytest.mark.parametrize(
    ("column", "value", "kind"), [("grp", "", pa.string()), ("instant", 0, pa.int64())], ids=["grp", "instant"]
)
def test_a_real_empty_group_or_zero_instant_is_refused_on_the_way_in(column: str, value: Any, kind: Any) -> None:
    """Flips if a real empty office or a real instant of 0 is stored: it would read back as NULL."""
    runs = _runs(1)
    runs = runs.set_column(runs.schema.get_field_index(column), column, pa.array([value], kind))
    with pytest.raises(ValueError, match=f"real {column}"):
        decision_rows(runs.append_column("kept", pa.array([True])), rule_version=1, decided_by="load:1")


async def test_reads_decode_the_stored_null_group_and_instant(db: Any) -> None:
    """Flips if a decision stored with the sentinels reads back with them rather than NULL."""
    db.execute(
        f"INSERT INTO {_DECISIONS} VALUES ('PA', 'lsf_feed_race', '', 'm1', 1, 0, 5, true, 1, 'load:1', 10, false)"
    )
    read = await read_decisions(_L3(db), _RECORD, "lsf_feed_race", "PA")
    assert read.column("grp").to_pylist() == [None]
    assert read.column("instant").to_pylist() == [None]


async def test_a_null_group_is_asked_for_as_its_stored_sentinel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the heads read asks for a NULL group as NULL (no key matches it) rather than as its stored ''."""
    asked = _Asked(DECISION_SCHEMA.empty_table())
    monkeypatch.setattr(keep_record, "read_prefix_heads_arrow", asked)
    groups = _groups("pres").set_column(2, "grp", pa.array([None], pa.string()))
    await read_heads(object(), _RECORD, groups)
    ((_, _, call),) = asked.calls
    assert [column.to_pylist() for column in call["prefixes"].keys][2] == [""]


# -- the refusal -------------------------------------------------------------------------------------------------------


def test_refusal_message_names_table_state_why_and_command() -> None:
    """Flips if the refusal's text changes: operators and the runbook find the fill by it."""
    command = _RECORD.fill_command.format(table="lsf_feed_race", state="PA")
    refused = KeptRecordMissingError("lsf_feed_race", "PA", "no cover", command)
    assert str(refused) == (
        "lsf_feed_race: state PA has rows in L3 but its kept-rows record cannot be trusted (no cover). The rebuild "
        "reads only kept rows and never reads a state whole. Run the fill; the rebuild then goes on by itself: "
        "scripts/keep-fill.sh --env local --table lsf_feed_race --state PA --yes --wait"
    )
    assert (refused.table, refused.state, refused.why, refused.command) == ("lsf_feed_race", "PA", "no cover", command)
    assert isinstance(refused, RuntimeError)


# -- the reads by prefix -----------------------------------------------------------------------------------------------


async def test_decisions_newest_wins_by_key(db: Any) -> None:
    """Flips if a read answers an older version of a decision: a run kept at one load and let go at the next reads as
    let go."""
    _seed(
        db,
        _decision("PA", "lsf_feed_race", 7, kept=True, epoch=10),
        _decision("PA", "lsf_feed_race", 7, kept=False, epoch=20),
        _decision("PA", "lsf_feed_race", 8, kept=True, epoch=20),
    )
    read = await read_decisions(_L3(db), _RECORD, "lsf_feed_race", "PA")
    assert read.schema == DECISION_SCHEMA
    answered = dict(zip(read.column("run_id").to_pylist(), read.column("kept").to_pylist(), strict=True))
    assert answered == {7: False, 8: True}
    assert sorted(read.column("decided_by").to_pylist()) == ["load:20", "load:20"]


async def test_read_decisions_touches_only_its_state_and_table(db: Any) -> None:
    """Flips if a state's read answers another state's or another table's decisions, or sends a statement that does
    not pin its ``(state, tbl)`` prefix (rows touched = that prefix's versions, never the table)."""
    _seed(
        db,
        _decision("PA", "lsf_feed_race", 1, kept=True, epoch=10),
        _decision("PA", "lsf_feed_county", 2, kept=True, epoch=10),
        _decision("OH", "lsf_feed_race", 3, kept=True, epoch=10),
        _decision("PA", "lsf_feed_race", 4, kept=False, epoch=11, grp="sen"),
    )
    l3 = _L3(db)
    read = await read_decisions(l3, _RECORD, "lsf_feed_race", "PA")
    assert sorted(read.column("run_id").to_pylist()) == [1, 4]
    reads = [(sql, params) for sql, params in l3.sent if _DECISIONS in sql]
    assert reads
    for sql, params in reads:
        assert '"state"' in sql and '"tbl"' in sql, sql
        assert "PA" in params and "lsf_feed_race" in params, (sql, params)


async def test_read_cover_reads_one_table_s_cover_by_its_prefix(db: Any) -> None:
    """Flips if a table's cover read answers another table's rows or an older cover version."""
    db.execute(
        f"INSERT INTO {_COVER} VALUES ('lsf_feed_race', 'PA', 1, 'f1', 3, 10, false), "
        "('lsf_feed_race', 'PA', 2, 'f2', 4, 20, false), ('lsf_feed_race', '*', 2, 'f2', 0, 20, false), "
        "('lsf_feed_county', 'PA', 2, 'f2', 9, 20, false)"
    )
    l3 = _L3(db)
    read = await read_cover(l3, _RECORD, "lsf_feed_race")
    assert read.schema == COVER_SCHEMA
    answered = dict(zip(read.column("state").to_pylist(), read.column("rule_version").to_pylist(), strict=True))
    assert answered == {"PA": 2, "*": 2}
    reads = [(sql, params) for sql, params in l3.sent if _COVER in sql]
    assert reads
    for sql, params in reads:
        assert '"tbl"' in sql and "lsf_feed_race" in params, (sql, params)


# -- the reads by group (the shared prefix reads stood in at the call boundary) ----------------------------------------


class _Asked:
    """what a stand-in for a shared prefix read was asked, and the rows it answers."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[tuple[Any, str, dict[str, Any]]] = []

    async def __call__(self, conn: Any, table: str, **asked: Any) -> Any:
        self.calls.append((conn, table, asked))
        return self.answer


def _stored(runs: Any, *, kept: list[bool]) -> Any:
    """runs as the shared read answers them: their decisions plus the versioned columns."""
    decided = decision_rows(runs.append_column("kept", pa.array(kept)), rule_version=1, decided_by="load:1")
    count = decided.num_rows
    return decided.append_column("epoch", pa.array([5] * count, pa.int64())).append_column(
        "gone", pa.array([False] * count)
    )


async def test_read_heads_answers_one_row_a_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the heads read is asked anything but each group's prefix in the decisions' key order, its last key by
    ``(instant, run_id)``, or answers other than one decision a group in ``DECISION_SCHEMA``."""
    groups = _groups("pres", "sen", "gov")
    heads = pa.concat_tables([_runs(1, grp="pres"), _runs(1, grp="sen")])
    asked = _Asked(_stored(heads, kept=[True, True]).select(list(reversed(DECISION_SCHEMA.names))))
    monkeypatch.setattr(keep_record, "read_prefix_heads_arrow", asked)
    l3 = object()
    read = await read_heads(l3, _RECORD, groups)
    assert read.schema == DECISION_SCHEMA
    assert read.column("grp").to_pylist() == ["pres", "sen"]
    ((conn, table, call),) = asked.calls
    assert conn is l3 and table == _DECISIONS
    assert call["order_by"] == ("instant", "run_id")
    prefixes = call["prefixes"]
    assert isinstance(prefixes, KeyBatch)
    assert prefixes.columns == ("state", "tbl", "grp", "model", "rule")
    assert [column.to_pylist() for column in prefixes.keys][2] == ["pres", "sen", "gov"]
    assert prefixes.casts == ("text", "text", "text", "text", "integer")
    assert dict(call["types"]) == {field.name: field.type for field in DECISION_SCHEMA}


async def test_read_heads_of_no_group_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if no group still sends a read."""
    asked = _Asked(None)
    monkeypatch.setattr(keep_record, "read_prefix_heads_arrow", asked)
    read = await read_heads(object(), _RECORD, GROUP_SCHEMA.empty_table())
    assert read.num_rows == 0 and read.schema == DECISION_SCHEMA
    assert not asked.calls


async def test_read_spans_reads_only_inside_the_span(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the spans read is asked anything but each span's group prefix and its own ``[lo, hi]`` on the key's
    ``instant`` (the read then touches only runs inside the spans), as given, or if it answers other than the rows the
    read answered, each run once. A group's two spans are disjoint (they touch: one's ``hi`` just below the next's
    ``lo``), so the read answers each run once and nothing is deduplicated."""
    spans = pa.table(
        {
            **{name: _groups("pres", "pres", "sen").column(name) for name in GROUP_SCHEMA.names},
            "lo": pa.array([_T0, _T0 + 60_000_000, _T0], pa.int64()),
            "hi": pa.array([_T0 + 60_000_000 - 1, _T0 + 180_000_000, _T0], pa.int64()),
        },
        schema=SPAN_SCHEMA,
    )
    runs = _runs(3)
    # run 0 of "pres" is inside its first span, runs 1 and 2 inside its second: each answered once
    asked = _Asked(_stored(runs, kept=[True, True, False]))
    monkeypatch.setattr(keep_record, "read_prefix_ranges_arrow", asked)
    read = await read_spans(object(), _RECORD, spans)
    assert read.schema == DECISION_SCHEMA
    assert read.column("run_id").to_pylist() == [0, 1, 2]
    ((_, table, call),) = asked.calls
    assert table == _DECISIONS
    assert call["column"] == "instant"
    assert call["lo"].to_pylist() == spans.column("lo").to_pylist()
    assert call["hi"].to_pylist() == spans.column("hi").to_pylist()
    assert call["prefixes"].columns == ("state", "tbl", "grp", "model", "rule")
    assert [column.to_pylist() for column in call["prefixes"].keys][2] == ["pres", "pres", "sen"]


@pytest.mark.parametrize(
    ("lo", "hi"),
    [
        ([_T0, _T0 + 60_000_000], [_T0 + 120_000_000, _T0 + 180_000_000]),
        ([_T0 + 60_000_000, _T0], [_T0 + 60_000_000, _T0 + 60_000_000]),
        ([_T0, _T0], [_T0 + 60_000_000, _T0 + 60_000_000]),
    ],
    ids=["overlapping", "one_inside_at_its_edge", "the_same_span_twice"],
)
async def test_read_spans_refuses_overlapping_spans_of_one_group(
    monkeypatch: pytest.MonkeyPatch, lo: list[int], hi: list[int]
) -> None:
    """Flips if two spans of one group that share an instant are read (a run inside both would be answered twice, or
    deduplicated on the loop) rather than refused before any read, naming the group; or if the same spans of two
    different groups (the NULL group among them, stored as its sentinel) are refused."""
    asked = _Asked(DECISION_SCHEMA.empty_table())
    monkeypatch.setattr(keep_record, "read_prefix_ranges_arrow", asked)
    one_group = pa.table(
        {
            **{name: _groups("pres", "pres").column(name) for name in GROUP_SCHEMA.names},
            "lo": pa.array(lo, pa.int64()),
            "hi": pa.array(hi, pa.int64()),
        },
        schema=SPAN_SCHEMA,
    )
    with pytest.raises(ValueError, match="'grp': 'pres'.*overlapping spans"):
        await read_spans(object(), _RECORD, one_group)
    assert not asked.calls
    two_groups = one_group.set_column(2, "grp", pa.array(["pres", None], pa.string()))
    await read_spans(object(), _RECORD, two_groups)
    assert len(asked.calls) == 1


#: the largest load measured for the dedupe this read no longer does (6,000 spans, 120,000 decisions read)
_NIGHT_GROUPS = 3_000
_NIGHT_RUNS_A_SPAN = 20


@pytest.fixture
def night_spans() -> tuple[Any, Any]:
    """the night-size spans and the decisions read for them: 3,000 groups, two disjoint spans each, 20 runs a span.

    A sync fixture, so its ~20 ms of Python building 120,000 rows runs before the test's event loop turns, never in a
    turn of it: in the test's body the whole build was one turn with the read (its stand-in never yields), and on a
    loaded pool runner that turn passed the loop-stall guard's limit (0.343 s, brooks-14th-mbp, 2026-12-15), the
    read's own share of it ~1 ms (threetears.core.testing.loop_stall).

    :return: the spans (``SPAN_SCHEMA``) and the decisions read for them, as the shared read answers them
    :rtype: tuple[Any, Any]
    """
    spans_count = 2 * _NIGHT_GROUPS
    grp = [f"g{group}" for group in range(_NIGHT_GROUPS)] * 2
    gap = 1_000 * 60_000_000
    spans = pa.table(
        {
            "state": ["PA"] * spans_count,
            "tbl": ["lsf_feed_race"] * spans_count,
            "grp": grp,
            "model": ["m1"] * spans_count,
            "rule": pa.array([1] * spans_count, pa.int32()),
            "lo": pa.array([_T0] * _NIGHT_GROUPS + [_T0 + gap] * _NIGHT_GROUPS, pa.int64()),
            "hi": pa.array([_T0 + gap - 1] * _NIGHT_GROUPS + [_T0 + 2 * gap] * _NIGHT_GROUPS, pa.int64()),
        },
        schema=SPAN_SCHEMA,
    )
    rows = spans_count * _NIGHT_RUNS_A_SPAN
    span_of = [span for span in range(spans_count) for _ in range(_NIGHT_RUNS_A_SPAN)]
    runs = pa.table(
        {
            "state": ["PA"] * rows,
            "tbl": ["lsf_feed_race"] * rows,
            "grp": [grp[span] for span in span_of],
            "model": ["m1"] * rows,
            "rule": pa.array([1] * rows, pa.int32()),
            "instant": pa.array(
                [
                    (_T0 if span < _NIGHT_GROUPS else _T0 + gap) + run % _NIGHT_RUNS_A_SPAN
                    for run, span in enumerate(span_of)
                ],
                pa.int64(),
            ),
            "run_id": pa.array(list(range(rows)), pa.int64()),
        },
        schema=RUN_SCHEMA,
    )
    return spans, _stored(runs, kept=[True] * rows)


async def test_read_spans_hashes_the_spans_not_the_rows_read_at_night_size(
    monkeypatch: pytest.MonkeyPatch, night_spans: tuple[Any, Any]
) -> None:
    """Flips if the spans read hashes the rows it read (the old dedupe, ``distinct_keys`` over every column of every
    decision, on the loop: 19.4 ms of a laptop's CPU at this size) rather than only the spans, or answers other than
    each run the read answered, once. 3,000 groups, two disjoint spans each, 20 runs a span: 120,000 decisions."""
    spans, stored = night_spans
    spans_count, rows = spans.num_rows, stored.num_rows
    asked = _Asked(stored)
    monkeypatch.setattr(keep_record, "read_prefix_ranges_arrow", asked)
    # every hash a key's codes take (threetears.core.arrow_keys.key_codes, under distinct_keys too) is one
    # dictionary_encode of a column: its length is the values hashed
    hashed: list[int] = []
    encode = pc.dictionary_encode

    def counted(values: Any, *args: Any, **kwargs: Any) -> Any:
        hashed.append(len(values))
        return encode(values, *args, **kwargs)

    monkeypatch.setattr(pc, "dictionary_encode", counted)
    read = await read_spans(object(), _RECORD, spans)
    monkeypatch.undo()

    assert read.num_rows == rows, "each run the read answered, once: rows read are the rows answered"
    assert max(hashed, default=0) <= spans_count, (
        f"the read hashed {max(hashed)} values of one column: the rows read ({rows}), not the spans ({spans_count})"
    )


async def test_no_read_decodes_its_rows_on_the_loop(monkeypatch: pytest.MonkeyPatch, db: Any) -> None:
    """Flips if a read of decisions turns its rows' sentinels back to NULL on the event loop: work that grows with the
    rows read (:func:`decode_run_keys`, two kernels a column), which held a pool runner's loop 0.47 s (#1628)."""
    decoding: list[int] = []
    if_else = pc.if_else

    def recorded(*args: Any, **kwargs: Any) -> Any:
        decoding.append(threading.get_ident())
        return if_else(*args, **kwargs)

    stored = _stored(_runs(3), kept=[True] * 3)
    monkeypatch.setattr(keep_record, "read_prefix_ranges_arrow", _Asked(stored))
    monkeypatch.setattr(keep_record, "read_prefix_heads_arrow", _Asked(stored))
    _seed(db, _decision("PA", "lsf_feed_race", 1, kept=True, epoch=5))
    group = _groups("pres")
    span = group.append_column("lo", pa.array([_T0], pa.int64())).append_column("hi", pa.array([_T0 + 1], pa.int64()))
    reads: dict[str, Callable[[], Awaitable[Any]]] = {
        "read_spans": lambda: read_spans(object(), _RECORD, span.cast(SPAN_SCHEMA)),
        "read_heads": lambda: read_heads(object(), _RECORD, group),
        "read_decisions": lambda: read_decisions(_L3(db), _RECORD, "lsf_feed_race", "PA"),
    }
    for name, read in reads.items():
        decoding.clear()
        with monkeypatch.context() as watched:
            watched.setattr(pc, "if_else", recorded)
            assert (await read()).num_rows
        assert decoding and threading.get_ident() not in decoding, f"{name} decoded its rows on the loop"


async def test_read_spans_of_no_span_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if no span still sends a read."""
    asked = _Asked(None)
    monkeypatch.setattr(keep_record, "read_prefix_ranges_arrow", asked)
    read = await read_spans(object(), _RECORD, SPAN_SCHEMA.empty_table())
    assert read.num_rows == 0 and read.schema == DECISION_SCHEMA
    assert not asked.calls


def test_a_missing_kept_record_crosses_a_process_whole() -> None:
    """the refused rebuild comes back pickled as itself: its type, text, table, state, why and command."""
    refused = KeptRecordMissingError("races", "VT", "no cover", "fill races VT")
    back = pickle.loads(pickle.dumps(refused))
    assert type(back) is KeptRecordMissingError
    assert str(back) == str(refused)
    assert (back.table, back.state, back.why, back.command) == ("races", "VT", "no cover", "fill races VT")
