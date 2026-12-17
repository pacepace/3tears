"""the two reads a maker of changes sized to the change needs from the pipeline's delta files: each commit's file of a
table between two positions, from the epoch log (never a directory listing); and a file's moved keys, states, delete
flags and cleared prefixes, decoding no other column.

Why: the reports' browser delta is made from the pipeline's delta files, sized to the change
(``design-frontend-full-and-delta-loads.md``, "Rework: how the browser files are made"). The contract this pins:

- the range read answers each record of the table in the range, oldest first, from-exclusive and to-inclusive, with
  its file, whether it is confirmed, superseded, whole-table and a reset; a range past the log's retention says
  ``aged_out`` and holds no records, a range with a gap says ``incomplete`` and holds none; it walks the log once,
  over the range alone, and lists no directory;
- the keys read answers only the key columns, the state column and the delete flag, typed, and the prefixes; a payload
  column is never decoded (a payload made invalid under a good checksum still reads); a bad trailer is refused;
- one rule says, from a range and its files' keys reads, whether the table's changed keys are known: a file the
  writer recreated, a reset naming no file (or whose file does not say the clear), a gap, a file that could not be
  read or a whole-table record naming no prefix make them unknown; a reset naming its file is known from it; an unconfirmed file not yet confirmed means wait; a keys-unknown commit's original file, a superseded intent
  and quiet-time cleanup's record do not.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import os
import pickle
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from datetime import UTC, datetime

import pytest

pa = pytest.importorskip("pyarrow")
pa_ipc = pytest.importorskip("pyarrow.ipc")

from threetears.core.arrow_keys import PREFIX_SCOPE, PREFIX_WIDTH, prefix_table_schema, prefix_widths  # noqa: E402
from threetears.core.collections.delta_save import save_in_worker  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    DeltaFileUnreadableError,
    DeltaKeyRows,
    TableDelta,
    read_delta_key_rows,
    read_delta_table,
    write_delta_file,
)
import threetears.core.collections.epoch_change as epoch_change  # noqa: E402
from threetears.core.collections.epoch_change import (  # noqa: E402
    RESET_REASON,
    UNCONFIRMED_WAIT,
    ChangedRow,
    DeltaFileRange,
    EpochChange,
    EpochWalk,
    delta_file_ranges,
    delta_range_keys,
)
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types  # noqa: E402

_T, _OTHER = "results", "tallies"
_INC = "inc"

# --- the range read ------------------------------------------------------------------------------------------------


class _Log:
    """an epoch log keeping every table's records at one sequence, as the broker's does (a table's epochs have other
    tables' between them), its oldest ``first`` held (retention took the ones before). Counts each read and every
    record a walk touched."""

    def __init__(self) -> None:
        self.records: dict[int, EpochChange] = {}
        self.seq = 0
        self.first = 1
        self.lost: set[int] = set()
        self.walks: list[tuple[str, str, str]] = []
        self.single_reads = 0
        self.touched: list[int] = []

    def token(self, seq: int) -> str:
        return f"{_INC}:{seq}"

    def add(self, table: str, **fields: Any) -> str:
        self.seq += 1
        token = self.token(self.seq)
        self.records[self.seq] = EpochChange(table=table, token=token, **fields)
        return token

    def commit(self, table: str, file: str | None, keys: Sequence[str] = ("VA", "1")) -> str:
        return self.add(table, rows=[ChangedRow(ids=list(keys))], delta_file=file)

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        self.single_reads += 1
        record = self.records.get(int(token.rpartition(":")[2]))
        return record if record is not None and record.table == table_name else None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        self.walks.append((table_name, after, upto))
        low, high = int(after.rpartition(":")[2]), int(upto.rpartition(":")[2])
        complete = self.first <= low + 1
        changes = []
        for seq in range(max(low + 1, self.first), high + 1):
            self.touched.append(seq)
            if seq in self.lost:
                complete = False
                continue
            record = self.records.get(seq)
            if record is not None and record.table == table_name:
                changes.append(record)
        if not complete:
            reason = "aged_out" if self.first > low + 1 else "record_missing"
            return EpochWalk(changes=tuple(changes), complete=False, first_missing=self.token(low + 1), reason=reason)
        return EpochWalk(changes=tuple(changes), complete=True)


async def _range(log: _Log, after: str, upto: str) -> DeltaFileRange:
    """``_T``'s range, through the range read's front door (``delta_file_ranges``, one table)."""
    (answer,) = await delta_file_ranges(log, {_T: (after, upto)})
    return answer


async def test_the_range_read_answers_the_tables_records_in_order_after_one_position_and_up_to_another() -> None:
    """Flips if the range includes the record at ``after`` or leaves out the one at ``upto``, answers another table's
    record, or answers them out of commit order: a browser delta would repeat a commit, miss one, or apply two in the
    wrong order."""
    log = _Log()
    files = [f"{_T}/v{n}-a.arrow" for n in range(1, 6)]
    tokens = []
    for file in files:
        tokens.append(log.commit(_T, file))
        log.commit(_OTHER, f"{_OTHER}/x{len(tokens)}.arrow")
    answer = await _range(log, tokens[0], tokens[3])
    assert answer.outcome == "complete" and answer.reason is None
    assert [record.token for record in answer.records] == tokens[1:4]
    assert [record.file for record in answer.records] == files[1:4]
    assert all(record.confirmed and not record.whole_table and not record.reset for record in answer.records)
    empty = await _range(log, tokens[2], tokens[2])
    assert empty.outcome == "complete" and empty.records == ()


async def test_a_reset_a_load_and_a_commit_too_big_to_list_are_each_named_for_what_they_are() -> None:
    """Flips if a reset reads as an ordinary commit (a reader would extend a chain over a table whose old files no
    longer describe it), a load's key prefixes read as a reset (a full where a delta does), or a commit too big to list
    is not marked (its keys are only in its file)."""
    log = _Log()
    start = log.commit(_T, f"{_T}/a.arrow")
    reset = log.add(_T, whole_table=True, reason=RESET_REASON)
    older = log.add(_T, whole_table=True)
    load = log.add(_T, whole_table=True, prefixes=[{"state": "IL"}], delta_file=f"{_T}/load.arrow")
    big = log.add(_T, keys_unknown=True, delta_file=f"{_T}/big.arrow")
    records = {record.token: record for record in (await _range(log, start, big)).records}
    assert records[reset].reset and records[reset].whole_table and records[reset].file is None
    assert records[older].reset, "an older writer's whole table naming no reach is a reset"
    assert records[load].whole_table and not records[load].reset and records[load].file == f"{_T}/load.arrow"
    assert records[big].keys_unknown and not records[big].whole_table and records[big].file == f"{_T}/big.arrow"


async def test_an_unconfirmed_file_is_named_unconfirmed_and_an_intent_superseded_in_the_range_is_marked() -> None:
    """Flips if a load's unconfirmed file reads as confirmed (a browser delta made from rows L3 may never have taken),
    or an intent that a later record in the range names the file of is not marked superseded (a reader would stop
    before it for ever, as the copies once waited on 1,627 such intents)."""
    log = _Log()
    start = log.commit(_T, f"{_T}/a.arrow")
    prefixes = [{"state": "IL"}]
    intent = log.add(
        _T,
        whole_table=True,
        prefixes=prefixes,
        delta_file=f"{_T}/load.arrow",
        delta_file_unconfirmed=True,
        unconfirmed_writer="write-ledger.hub.1",
    )
    landed = log.add(_T, whole_table=True, prefixes=prefixes, delta_file=f"{_T}/load.arrow")
    failed = log.add(
        _T, whole_table=True, prefixes=prefixes, delta_file=f"{_T}/failed.arrow", delta_file_unconfirmed=True
    )
    records = {record.token: record for record in (await _range(log, start, failed)).records}
    assert not records[intent].confirmed and records[intent].superseded
    assert records[landed].confirmed and not records[landed].superseded
    assert not records[failed].confirmed and not records[failed].superseded, "a reader stops before it"


async def test_a_range_past_the_logs_retention_says_aged_out_and_one_with_a_gap_says_incomplete_holding_nothing() -> (
    None
):
    """Flips if a range whose start the log's retention passed answers the records it still holds (a browser delta
    made from part of the change), or raises a bare error rather than saying ``aged_out``; or a range with a lost
    record answers around the gap."""
    log = _Log()
    tokens = [log.commit(_T, f"{_T}/f{n}.arrow") for n in range(6)]
    log.first = 4
    aged = await _range(log, tokens[1], tokens[5])
    assert aged.outcome == "aged_out" and aged.records == () and aged.reason == "aged_out"
    assert aged.first_missing == tokens[2]
    log.first = 1
    log.lost = {4}
    gap = await _range(log, tokens[1], tokens[5])
    assert gap.outcome == "incomplete" and gap.records == () and gap.reason == "record_missing"


async def test_the_range_read_walks_the_log_once_over_the_range_alone_and_lists_no_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Flips if the range read lists a directory (the volume's, or any), reads a record one at a time, or touches a
    record outside the range asked: the work would be the log's or the volume's size, not the change's."""
    log = _Log()
    tokens = [log.commit(_T, f"{_T}/f{n}.arrow") for n in range(10)]

    def listed(*_: Any, **__: Any) -> Any:
        raise AssertionError("a directory was listed")

    for name in ("listdir", "scandir", "walk"):
        monkeypatch.setattr(os, name, listed)
    for name in ("iterdir", "glob", "rglob"):
        monkeypatch.setattr(Path, name, listed)
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    answer = await _range(log, tokens[2], tokens[5])
    assert [record.token for record in answer.records] == tokens[3:6]
    assert log.walks == [(_T, tokens[2], tokens[5])], "one walk of the range"
    assert log.single_reads == 0
    assert log.touched == [4, 5, 6], "no record outside the range read"


async def test_several_tables_are_read_each_over_its_own_positions() -> None:
    """Flips if the tables' ranges are mixed up or answered out of the order given."""
    log = _Log()
    ours = [log.commit(_T, f"{_T}/f{n}.arrow") for n in range(3)]
    theirs = [log.commit(_OTHER, f"{_OTHER}/f{n}.arrow") for n in range(3)]
    answers = await delta_file_ranges(log, {_OTHER: (theirs[0], theirs[2]), _T: (ours[1], ours[2])})
    assert [answer.table for answer in answers] == [_OTHER, _T]
    assert [record.file for record in answers[0].records] == [f"{_OTHER}/f1.arrow", f"{_OTHER}/f2.arrow"]
    assert [record.file for record in answers[1].records] == [f"{_T}/f2.arrow"]


# --- the keys-only read --------------------------------------------------------------------------------------------

_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
    Column(name="payload", column_type=STRING_TYPE),
)
_TYPES = rail_arrow_types(_COLUMNS)
_PAYLOAD = "Z" * 200_000


def _row(state: str, geo_id: int, votes: int, payload: str = "small") -> dict[str, Any]:
    return {"state": state, "geo_id": geo_id, "votes": votes, "payload": payload}


def _poisoned(path: Path) -> None:
    """make the payload's text invalid UTF-8 under a good checksum: a reader that decodes and validates the payload
    column fails; one that never decodes it does not."""
    body = path.read_bytes()[: -(32 + len(b"3tsha256"))]
    at = body.index(_PAYLOAD[:1000].encode())
    poisoned = body[:at] + b"\xff\xfe" + body[at + 2 :]
    path.write_bytes(poisoned + hashlib.sha256(poisoned).digest() + b"3tsha256")


def test_the_keys_read_decodes_only_the_key_state_and_delete_columns_never_the_payload(tmp_path: Path) -> None:
    """Flips if the keys read decodes a column it does not answer: a file whose payload column is made invalid under a
    good checksum still reads (the full read refuses it), and the answer holds the three columns asked alone, a small
    share of the file's bytes."""
    delta = TableDelta(name=_T, types=_TYPES, key=("state", "geo_id"))
    delta.rows([_row("VA", n, n, _PAYLOAD) for n in range(20)], ["state", "geo_id", "votes", "payload"])
    name = write_delta_file(tmp_path, delta, "big")
    _poisoned(tmp_path / name)
    with pytest.raises(DeltaFileUnreadableError):
        read_delta_table(tmp_path / name, table=_T)
    read = read_delta_key_rows(tmp_path / name, state_column="state", table=_T)
    assert read.rows.column_names == ["state", "geo_id", "_3tears_deleted"]
    assert read.rows.num_rows == 20
    assert read.rows.nbytes < (tmp_path / name).stat().st_size / 1000


def test_the_keys_read_answers_each_rows_key_state_and_delete_flag_typed_in_the_files_order(tmp_path: Path) -> None:
    """Flips if a delete reads as a write (the browser would keep a deleted row), a key's rows are reordered (its last
    word is lost), or the keys come back as text rather than typed as the copy holds them (no read by key would match)."""
    delta = TableDelta(name=_T, types=_TYPES, key=("state", "geo_id"))
    delta.rows([_row("VA", 2, 20), _row("IL", 1, 10)], ["state", "geo_id", "votes"])
    delta.deletes([("VA", 2), ("VA", 9)])
    name = write_delta_file(tmp_path, delta, "mixed")
    read = read_delta_key_rows(tmp_path / name, state_column="state", table=_T)
    assert read.table == _T and read.write == "mixed" and read.key == ("state", "geo_id") and not read.confirmed
    assert read.rows.schema.field("geo_id").type == pa.int64()
    assert read.rows.to_pylist() == [
        {"state": "IL", "geo_id": 1, "_3tears_deleted": False},
        {"state": "VA", "geo_id": 2, "_3tears_deleted": False},
        {"state": "VA", "geo_id": 2, "_3tears_deleted": True},
        {"state": "VA", "geo_id": 9, "_3tears_deleted": True},
    ]
    assert read.prefixes.num_rows == 0
    assert read.prefixes.schema == prefix_table_schema(
        [read.rows.schema.field("state"), read.rows.schema.field("geo_id")]
    )


def test_a_table_keyed_without_its_state_has_its_deletes_state_from_the_scope_column(tmp_path: Path) -> None:
    """Flips if, for a table whose key does not name the state (decision 27's ``delta_scope``), the keys read leaves the
    state column out or a delete marker comes back stateless: the maker could not tell which state's cut a delete
    belongs to."""
    delta = TableDelta(name=_T, types=_TYPES, key=("geo_id",), scope_column="state")
    delta.rows([_row("VA", 1, 10)], ["state", "geo_id", "votes"])
    delta.deletes([(7,)], scope="IL")
    name = write_delta_file(tmp_path, delta, "scoped")
    read = read_delta_key_rows(tmp_path / name, state_column="state", table=_T)
    assert read.rows.column_names == ["geo_id", "state", "_3tears_deleted"]
    assert read.rows.to_pylist() == [
        {"geo_id": 1, "state": "VA", "_3tears_deleted": False},
        {"geo_id": 7, "state": "IL", "_3tears_deleted": True},
    ]
    keys_only = read_delta_key_rows(tmp_path / name, state_column=None, table=_T)
    assert keys_only.rows.column_names == ["geo_id", "_3tears_deleted"]
    assert read.state_unknown.to_pylist() == [False, False], "every original marker carries its state"
    assert keys_only.state_unknown is None, "no state column asked, none answered"


def test_a_delete_marker_without_its_state_reads_as_state_unknown_never_as_a_null_state(tmp_path: Path) -> None:
    """Flips if a delete marker of a table keyed without its state whose state the file does not hold (a recreated
    delete: no record names a delete's state) is not flagged per row as state unknown, or a written row with no state,
    or a marker of a table keyed with its state, is: a maker filing deletes by state would drop the delete from every
    cut, or send every write to every cut."""
    stateless = TableDelta(name=_T, types=_TYPES, key=("geo_id",))
    stateless.rows([{"geo_id": 1, "votes": 10}], ["geo_id", "votes"])
    stateless.deletes([(7,)])
    name = write_delta_file(tmp_path, stateless, "stateless", recreated_at=datetime(2026, 12, 2, 3, 54, tzinfo=UTC))
    read = read_delta_key_rows(tmp_path / name, state_column="state", table=_T)
    assert read.rows.to_pylist() == [
        {"geo_id": 1, "state": None, "_3tears_deleted": False},
        {"geo_id": 7, "state": None, "_3tears_deleted": True},
    ]
    assert read.state_unknown.type == pa.bool_()
    assert read.state_unknown.to_pylist() == [False, True]

    keyed = TableDelta(name=_T, types=_TYPES, key=("state", "geo_id"))
    keyed.deletes([("VA", 9)])
    keyed_name = write_delta_file(tmp_path, keyed, "keyed")
    assert read_delta_key_rows(tmp_path / keyed_name, state_column="state", table=_T).state_unknown.to_pylist() == [
        False
    ]


def test_the_keys_read_answers_the_files_prefix_clears_and_pickles_for_a_worker(tmp_path: Path) -> None:
    """Flips if a load's or a clear's prefixes are not answered (the maker would keep every row the load replaced), or
    the answer cannot cross a process boundary (the read runs in a worker process)."""
    delta = TableDelta(name=_T, types=_TYPES, key=("state", "geo_id"))
    delta.clears([{"state": "IL"}])
    delta.rows([_row("IL", 100, 1)], ["state", "geo_id", "votes"])
    name = write_delta_file(tmp_path, delta, "load")
    read = read_delta_key_rows(tmp_path / name, state_column="state", table=_T)
    assert read.prefixes.to_pylist() == [{"state": "IL", "geo_id": None, PREFIX_WIDTH: 1}]
    assert pickle.loads(pickle.dumps(read)) == read  # noqa: S301 - the test's own bytes


def test_the_keys_read_answers_cleared_prefixes_as_typed_arrow_of_their_widths(tmp_path: Path) -> None:
    """Flips if the cleared prefixes come back as text dicts (every reader converted them itself, and a dict a prefix
    crossed a function boundary), a key column's value is not typed as the file holds the column (``7`` the integer,
    never ``"7"``), a prefix's width is lost (a null past it read as a value), or the bytes on disk change (the
    metadata still names each prefix as its texts, so no reader or writer of either side must upgrade first)."""
    delta = TableDelta(name=_T, types=_TYPES, key=("state", "geo_id"))
    delta.clears([{"state": "IL"}, {"state": "VA", "geo_id": 7}])
    delta.rows([_row("IL", 100, 1)], ["state", "geo_id", "votes"])
    name = write_delta_file(tmp_path, delta, "two-widths")
    read = read_delta_key_rows(tmp_path / name, state_column="state", table=_T)
    assert read.prefixes.schema == pa.schema(
        [
            pa.field("state", pa.string()),
            pa.field("geo_id", pa.int64()),
            pa.field(PREFIX_WIDTH, pa.int32(), nullable=False),
        ]
    )
    assert read.prefixes.to_pylist() == [
        {"state": "IL", "geo_id": None, PREFIX_WIDTH: 1},
        {"state": "VA", "geo_id": 7, PREFIX_WIDTH: 2},
    ]
    one, two = prefix_widths(read.prefixes)
    assert one.to_pylist() == [{"state": "IL"}] and two.to_pylist() == [{"state": "VA", "geo_id": 7}]
    # the format on disk is the one every released reader reads: each prefix its key columns' texts, unchanged
    schema = pa_ipc.open_file(pa.BufferReader((tmp_path / name).read_bytes()[: -(32 + len(b"3tsha256"))])).schema
    assert schema.metadata[b"threetears.delta.prefixes"] == b'[{"state": "IL"}, {"state": "VA", "geo_id": "7"}]'
    assert schema.metadata[b"threetears.delta.format"] == b"4"
    whole = read_delta_table(tmp_path / name, table=_T)
    assert whole.prefixes.equals(read.prefixes)


def test_a_cleared_prefix_of_an_instant_and_a_boolean_reads_typed(tmp_path: Path) -> None:
    """Flips if a prefix's text is not cast to its column's type: an instant (a ``date_`` key column, typed as a UTC
    timestamp in the file) read as its ISO text, a boolean as ``"True"``."""
    at = datetime(2026, 11, 3, 21, 45, 0, 125_000, tzinfo=UTC)
    types = {"open": pa.bool_(), "date_at": pa.timestamp("us", tz="UTC"), "votes": pa.int64()}
    delta = TableDelta(name=_T, types=types, key=("open", "date_at"))
    delta.clears([{"open": True, "date_at": at}])
    name = write_delta_file(tmp_path, delta, "instant")
    read = read_delta_key_rows(tmp_path / name, state_column=None, table=_T)
    assert read.prefixes.schema.field("date_at").type == pa.timestamp("us", tz="UTC")
    assert read.prefixes.to_pylist() == [{"open": True, "date_at": at, PREFIX_WIDTH: 2}]


def _race_clear(scopes: Sequence[str | None]) -> TableDelta:
    """a table keyed without its state (by ``geo_id``, its state in ``state``): race 7 cleared in each of ``scopes``,
    race 8 cleared naming none, nothing written back."""
    delta = TableDelta(name=_T, types=_TYPES, key=("geo_id",), scope_column="state")
    for scope in scopes:
        delta.clears([{"geo_id": 7}], scope=scope)
    delta.clears([{"geo_id": 8}])
    return delta


def test_a_cleared_prefix_carries_the_scope_its_writer_named_typed_beside_it(tmp_path: Path) -> None:
    """Flips if the scope a writer cleared a prefix in (a table keyed without its scope, ``delete_prefixes
    (delta_scope=)``) is lost between the writer and the keys read (a reader filing clears by scope would send a race
    cleared with nothing written back into every cut), is not typed as the file holds the scope column, is told from
    "named none" by anything but a null, or one prefix cleared in two scopes is read as one: it is a row a (prefix,
    scope). The bytes the scope costs the writer are its metadata entry alone: the same clear naming no scope writes
    the file without it, every older reader reads either, and the format's version stays."""
    delta = _race_clear(["VA", "IL", "VA"])
    assert delta.prefixes == ({"geo_id": "7"}, {"geo_id": "7"}, {"geo_id": "8"}), "a (prefix, scope) once"
    assert delta.prefix_scopes == ("VA", "IL", None)
    name = write_delta_file(tmp_path, delta, "scoped")
    read = read_delta_key_rows(tmp_path / name, state_column="state", table=_T)
    assert read.prefixes.schema == prefix_table_schema([pa.field("geo_id", pa.int64())], pa.string())
    assert read.prefixes.schema.field(PREFIX_SCOPE).nullable
    assert read.prefixes.to_pylist() == [
        {"geo_id": 7, PREFIX_WIDTH: 1, PREFIX_SCOPE: "VA"},
        {"geo_id": 7, PREFIX_WIDTH: 1, PREFIX_SCOPE: "IL"},
        {"geo_id": 8, PREFIX_WIDTH: 1, PREFIX_SCOPE: None},
    ]
    assert read.rows.num_rows == 0, "nothing written back: no key row"
    # split by width for a range read or a file set's clear, the scope is no key column
    (one,) = prefix_widths(read.prefixes)
    assert one.column_names == ["geo_id"]
    # a reader asking no scope column, or whose state is a key column, gets the prefixes as before
    plain = read_delta_key_rows(tmp_path / name, state_column=None, table=_T)
    assert PREFIX_SCOPE not in plain.prefixes.column_names
    assert read_delta_table(tmp_path / name, table=_T).prefixes.equals(plain.prefixes)
    # a reader whose scope column is not the writer's is a definition that does not match: raised, never guessed
    with pytest.raises(ValueError, match="scope column"):
        read_delta_key_rows(tmp_path / name, state_column="votes", table=_T)
    # on disk: the prefixes as before, the scopes beside them; the format's version unchanged
    trailer = 32 + len(b"3tsha256")
    schema = pa_ipc.open_file(pa.BufferReader((tmp_path / name).read_bytes()[:-trailer])).schema
    assert schema.metadata[b"threetears.delta.prefixes"] == b'[{"geo_id": "7"}, {"geo_id": "7"}, {"geo_id": "8"}]'
    assert schema.metadata[b"threetears.delta.prefix_scopes"] == (b'{"column": "state", "values": ["VA", "IL", null]}')
    assert schema.metadata[b"threetears.delta.format"] == b"4"
    # what the scope costs the writer: the same clears naming no scope, and the bytes between them
    unscoped = TableDelta(name=_T, types=_TYPES, key=("geo_id",), scope_column="state")
    unscoped.clears([{"geo_id": 7}])
    unscoped.clears([{"geo_id": 8}])
    named = TableDelta(name=_T, types=_TYPES, key=("geo_id",), scope_column="state")
    named.clears([{"geo_id": 7}], scope="VA")
    named.clears([{"geo_id": 8}])
    bare = (tmp_path / write_delta_file(tmp_path, unscoped, "bare")).stat().st_size
    scoped = (tmp_path / write_delta_file(tmp_path, named, "one-scope")).stat().st_size
    assert b"prefix_scopes" not in (tmp_path / write_delta_file(tmp_path, unscoped, "bare-2")).read_bytes()
    # measured 2026-12-03: 208 bytes (the entry's key and JSON, in the IPC schema at the file's head and again in its
    # footer, padded to 8): no row, no column, no read
    assert 0 < scoped - bare <= 256, f"one scope named costs its metadata entry alone, {scoped - bare} bytes"


def test_a_scope_is_refused_where_no_prefix_could_carry_it_and_a_reset_names_none(tmp_path: Path) -> None:
    """Flips if a scope named for a table whose key names the scope (or that declares no scope column) is taken (no
    prefix of its file would carry it), if a clear after rows is taken, or a reset's empty prefix carries a scope (it
    clears every scope's rows)."""
    keyed = TableDelta(name=_T, types=_TYPES, key=("state", "geo_id"))
    with pytest.raises(ValueError, match="declares no delta_scope"):
        keyed.clears([{"state": "VA"}], scope="VA")
    assert keyed.prefixes == () and keyed.prefix_scopes == ()
    reset = TableDelta(name=_T, types=_TYPES, key=("geo_id",), scope_column="state")
    reset.clears_table()
    reset.clears([{"geo_id": 7}], scope="VA")  # within the whole table's clear
    assert reset.prefixes == ({},) and reset.prefix_scopes == (None,)
    read = read_delta_key_rows(tmp_path / write_delta_file(tmp_path, reset, "reset"), state_column="state", table=_T)
    assert read.clears_table and read.prefixes.to_pylist() == [{"geo_id": None, PREFIX_WIDTH: 0, PREFIX_SCOPE: None}]


async def test_the_worker_save_writes_the_scopes_as_the_thread_save_does(tmp_path: Path) -> None:
    """Flips if the save a write runs in a worker process (``delta_save``: the plan crosses as plain data) drops the
    scopes a write's clears named, so a file saved there reads every prefix as of every scope."""
    saved = await save_in_worker(tmp_path, {_T: _race_clear(["VA"])}, "worker")
    read = read_delta_key_rows(tmp_path / saved[_T], state_column="state", table=_T)
    assert read.prefixes.column(PREFIX_SCOPE).to_pylist() == ["VA", None]


def test_the_keys_read_refuses_a_bad_trailer_another_tables_file_and_a_missing_state_column(tmp_path: Path) -> None:
    """Flips if a damaged file (one byte flipped), another table's file, or a state column the file lacks reads as a
    change rather than :class:`DeltaFileUnreadableError`."""
    delta = TableDelta(name=_T, types=_TYPES, key=("state", "geo_id"))
    delta.rows([_row("VA", 1, 10)], ["state", "geo_id", "votes"])
    name = write_delta_file(tmp_path, delta, "flipped")
    path = tmp_path / name
    damaged = bytearray(path.read_bytes())
    damaged[len(damaged) // 2] ^= 0xFF
    path.write_bytes(bytes(damaged))
    with pytest.raises(DeltaFileUnreadableError, match="checksum"):
        read_delta_key_rows(path, state_column="state", table=_T)
    good = tmp_path / write_delta_file(tmp_path, delta, "good")
    with pytest.raises(DeltaFileUnreadableError):
        read_delta_key_rows(good, state_column="state", table=_OTHER)
    with pytest.raises(DeltaFileUnreadableError):
        read_delta_key_rows(good, state_column="join_state_code", table=_T)


# --- whether a range's changed keys are known ----------------------------------------------------------------------


def _file(root: Path, write: str, *, recreated: bool = False, prefixes: bool = False, partial: bool = False) -> str:
    delta = TableDelta(name=_T, types=_TYPES, key=("state", "geo_id"))
    if prefixes:
        delta.clears([{"state": "IL"}])
    delta.rows([_row("IL" if prefixes else "VA", 1, 10)], ["state", "geo_id", "votes"])
    at = datetime(2026, 12, 2, 3, 54, tzinfo=UTC) if recreated or partial else None
    return write_delta_file(root, delta, write, recreated_at=at, recreated_partial=partial)


def _reads(root: Path, *files: str) -> dict[str, DeltaKeyRows]:
    return {file: read_delta_key_rows(root / file, state_column="state", table=_T) for file in files}


async def test_a_ranges_keys_are_known_from_original_and_recreated_files_and_unknown_from_a_partial_recreate(
    tmp_path: Path,
) -> None:
    """Flips if a range whose files are originals (a keyed commit, a load's prefixes, a commit too big to list, whose
    keys are all in its file) or a recreated file reads as keys unknown (a full for every change, and for every lost
    file), or if a recreate marked partial reads as known: the log could not show its commit's every record, so a
    browser delta made from it could miss a key.

    Corrected (plan T8, 2026-12-02): this pinned a recreated file as ``unknown, recreated``. That was right while a
    recreate rebuilt only the asked record of a commit split over several. A recreate now rebuilds every record of the
    commit naming the file (``test_delta_recreate``), so its key set is the commit's; its delete flags are L3's at the
    recreate, which a reader deciding upsert or delete from its own copy never reads. The mark stays readable."""
    log = _Log()
    start = log.commit(_T, None)
    keyed, load, big = _file(tmp_path, "keyed"), _file(tmp_path, "load", prefixes=True), _file(tmp_path, "big")
    log.commit(_T, keyed)
    log.add(_T, whole_table=True, prefixes=[{"state": "IL"}], delta_file=load)
    end = log.add(_T, keys_unknown=True, delta_file=big)
    span = await _range(log, start, end)
    reads = _reads(tmp_path, keyed, load, big)
    assert delta_range_keys(span, reads).outcome == "known"
    assert delta_range_keys(span, reads).why is None

    recreated = _file(tmp_path, "again", recreated=True)
    later = log.commit(_T, recreated)
    span = await _range(log, start, later)
    with_recreated = {**reads, **_reads(tmp_path, recreated)}
    assert with_recreated[recreated].recreated, "the mark is still read, as information"
    answer = delta_range_keys(span, with_recreated)
    assert (answer.outcome, answer.why, answer.token) == ("known", None, None)

    partial = _file(tmp_path, "partial", partial=True)
    last = log.commit(_T, partial)
    span = await _range(log, start, last)
    read = _reads(tmp_path, partial)
    assert read[partial].recreated and read[partial].recreated_partial
    answer = delta_range_keys(span, {**with_recreated, **read})
    assert (answer.outcome, answer.why, answer.token) == ("unknown", "recreated_partial", last)
    with pytest.raises(ValueError, match="only a recreated file"):
        write_delta_file(tmp_path, TableDelta(name=_T, types=_TYPES, key=("state",)), "x", recreated_partial=True)


async def test_a_reset_a_gap_and_a_file_not_read_make_the_keys_unknown() -> None:
    """Flips if any record whose keys are nowhere a reader can take them reads as known: a reset (the old files no
    longer describe the table), a range the log aged out of or lost a record in, or a record naming no file or one
    that could not be read (lost, damaged, deleted once a full covered it)."""
    log = _Log()
    start = log.commit(_T, None)
    reset = log.add(_T, whole_table=True, reason=RESET_REASON)
    answer = delta_range_keys(await _range(log, start, reset), {})
    assert (answer.outcome, answer.why, answer.token) == ("unknown", "reset", reset)

    log = _Log()
    start = log.commit(_T, None)
    bare = log.commit(_T, None)
    assert delta_range_keys(await _range(log, start, bare), {}).why == "no_file"
    lost = log.commit(_T, f"{_T}/lost.arrow")
    answer = delta_range_keys(await _range(log, bare, lost), {})
    assert (answer.outcome, answer.why, answer.token) == ("unknown", "file_unread", lost)

    log.lost = {2}
    assert delta_range_keys(await _range(log, start, lost), {}).why == "incomplete"
    log.lost, log.first = set(), 3
    assert delta_range_keys(await _range(log, start, lost), {}).why == "aged_out"


async def test_an_unnamed_reach_is_unknown_an_unconfirmed_file_waits_and_cleanup_and_superseded_intents_are_skipped(
    tmp_path: Path,
) -> None:
    """Flips if a whole-table record whose file names no prefix reads as known (its reach is not in the file), an
    unconfirmed file not yet confirmed reads as anything but wait (a change made from rows L3 may never have taken, or
    a full for a load still running), a file confirmed from L3 still waits, or a superseded intent or quiet-time
    cleanup's record decides anything (cleanup moves no key a reader sees; the later record carries the intent)."""
    log = _Log()
    start = log.commit(_T, None)
    plain = _file(tmp_path, "plain")
    partition = log.add(_T, whole_table=True, partition={"state": "IL"}, delta_file=plain)
    answer = delta_range_keys(await _range(log, start, partition), _reads(tmp_path, plain))
    assert (answer.outcome, answer.why) == ("unknown", "unnamed_reach")

    log = _Log()
    start = log.commit(_T, None)
    load = _file(tmp_path, "load", prefixes=True)
    prefixes = [{"state": "IL"}]
    log.add(
        _T, whole_table=True, prefixes=prefixes, delta_file=load, delta_file_unconfirmed=True, unconfirmed_writer="w"
    )
    landed = log.add(_T, whole_table=True, prefixes=prefixes, delta_file=load)
    swept = log.add(_T, rows=[ChangedRow(ids=["VA", "1"])], cleanup_floor=7)
    span = await _range(log, start, swept)
    assert span.records[-1].cleanup and not span.records[0].cleanup
    assert delta_range_keys(span, _reads(tmp_path, load)).outcome == "known"

    failed = log.add(_T, whole_table=True, prefixes=prefixes, delta_file=load, delta_file_unconfirmed=True)
    span = await _range(log, landed, failed)
    answer = delta_range_keys(span, _reads(tmp_path, load))
    assert (answer.outcome, answer.why, answer.token) == ("wait", UNCONFIRMED_WAIT, failed)
    assert delta_range_keys(span, {}).outcome == "wait", "an unconfirmed file not read still waits"
    confirmed = TableDelta(name=_T, types=_TYPES, key=("state", "geo_id"))
    confirmed.clears(prefixes)
    write_delta_file(tmp_path, confirmed, "load", confirmed=True)
    assert delta_range_keys(span, _reads(tmp_path, load)).outcome == "known"


# --- a reset naming its file (study of unknown keys, 2026-12-02, cause 2) ------------------------------------------


def _reset_file(root: Path, write: str, rows: Sequence[dict[str, Any]], *, clear: bool = True) -> str:
    """a reset's file as its writer saves it: the clear (the one empty prefix), then the rows written after it."""
    delta = TableDelta(name=_T, types=_TYPES, key=("state", "geo_id"))
    if clear:
        delta.clears_table()
    delta.rows(list(rows), ["state", "geo_id", "votes", "payload"])
    return write_delta_file(root, delta, write)


_AFTER_RESET = [_row("VA", 1, 5), _row("IL", 7, 70), _row("OH", 2, 20)]


def test_a_reset_then_three_rows_is_a_file_saying_the_clear_and_the_three_keys(tmp_path: Path) -> None:
    """Flips if a reset's file does not say, in the form every reader reads, that the table was cleared (the one empty
    prefix) and then exactly the keys the reset's transaction wrote: a reader would keep the old table's rows, or miss
    one written after the clear."""
    read = read_delta_key_rows(tmp_path / _reset_file(tmp_path, "reset", _AFTER_RESET), state_column="state", table=_T)
    assert read.prefixes.to_pylist() == [{"state": None, "geo_id": None, PREFIX_WIDTH: 0}]
    assert read.rows.to_pylist() == [
        {"state": "IL", "geo_id": 7, "_3tears_deleted": False},
        {"state": "OH", "geo_id": 2, "_3tears_deleted": False},
        {"state": "VA", "geo_id": 1, "_3tears_deleted": False},
    ]


async def test_a_range_over_a_commit_a_reset_naming_its_file_and_a_commit_is_known_end_to_end(tmp_path: Path) -> None:
    """Flips if [commit, reset with its rows naming its file, commit] reads as keys unknown (every reader following by
    key starts again from a full at every reset), or the reset's record stops reading as a reset (a reader extending a
    chain would keep the old table's files)."""
    log = _Log()
    start = log.commit(_T, None)
    before, reset, after = (
        _file(tmp_path, "before"),
        _reset_file(tmp_path, "reset", _AFTER_RESET),
        _file(tmp_path, "after"),
    )
    log.commit(_T, before)
    log.add(_T, whole_table=True, reason=RESET_REASON, delta_file=reset)
    end = log.commit(_T, after)
    span = await _range(log, start, end)
    (resets,) = [record for record in span.records if record.reset]
    assert resets.whole_table and resets.file == reset
    answer = delta_range_keys(span, _reads(tmp_path, before, reset, after))
    assert (answer.outcome, answer.why, answer.token) == ("known", None, None)


async def test_a_reset_naming_a_file_not_read_or_not_saying_the_clear_is_unknown(tmp_path: Path) -> None:
    """Flips if a reset naming a file the reader did not read reads as anything but that file unread, or one whose
    file does not say the clear reads as known: the reader would apply the reset's rows over the old table."""
    log = _Log()
    start = log.commit(_T, None)
    reset = log.add(_T, whole_table=True, reason=RESET_REASON, delta_file=f"{_T}/lost.arrow")
    answer = delta_range_keys(await _range(log, start, reset), {})
    assert (answer.outcome, answer.why, answer.token) == ("unknown", "file_unread", reset)

    unclear = _reset_file(tmp_path, "unclear", _AFTER_RESET, clear=False)
    log = _Log()
    start = log.commit(_T, None)
    reset = log.add(_T, whole_table=True, reason=RESET_REASON, delta_file=unclear)
    answer = delta_range_keys(await _range(log, start, reset), _reads(tmp_path, unclear))
    assert (answer.outcome, answer.why, answer.token) == ("unknown", "reset", reset)


@pytest.mark.parametrize("rows", [0, 1, 3, 200])
def test_a_reset_files_bytes_are_bounded_by_the_rows_its_transaction_wrote(tmp_path: Path, rows: int) -> None:
    """Flips if a reset's file grows with anything but the rows its transaction wrote after the clear (the old table's
    size, a list of what it cleared). The bound: at most an ordinary commit file of the same rows plus 16 bytes. The
    clear is ``[{}]`` where a commit's prefix list is ``[]``: two bytes of schema metadata, which the IPC file holds
    twice (its schema message and its footer), each padded to 8-byte alignment. A reset with no rows is a clear-only
    file of at most an empty commit file's bytes plus 16."""
    written = [_row("VA", geo_id, geo_id) for geo_id in range(rows)]
    reset = (tmp_path / _reset_file(tmp_path, "reset_aaaa", written)).stat().st_size
    plain = TableDelta(name=_T, types=_TYPES, key=("state", "geo_id"))
    plain.rows(written, ["state", "geo_id", "votes", "payload"])
    commit = (tmp_path / write_delta_file(tmp_path, plain, "commit_aaa")).stat().st_size
    assert commit <= reset <= commit + 16


def test_every_reason_delta_range_keys_waits_for_is_an_exported_constant() -> None:
    """a reader tells a wait's reason by name (the reports' ``moved_keys`` passes ``owed`` and ``log_restoring``,
    stops at ``unconfirmed``; ``list_not_started``, a list its writer has not begun, and ``list_not_reached``, a list
    whose tail the walk cannot vouch within a bound, join them), so every ``why`` a
    ``wait`` answer carries is a constant ``epoch_change`` exports, never a bare literal: a new wait reason cannot be
    added without a name a consumer can import. Read from the function's own source, so a new
    ``DeltaRangeKeys(outcome="wait", ...)`` is held to it as soon as it is written."""
    tree = ast.parse(inspect.getsource(epoch_change.delta_range_keys))
    waits = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "DeltaRangeKeys"
        and any(
            kw.arg == "outcome" and isinstance(kw.value, ast.Constant) and kw.value.value == "wait"
            for kw in node.keywords
        )
    ]
    assert waits, "delta_range_keys answers wait somewhere"
    named: set[str] = set()
    for call in waits:
        why = next(kw.value for kw in call.keywords if kw.arg == "why")
        # the reason itself, or a choice between reasons; the test of a choice is not a reason
        leaves = [why.body, why.orelse] if isinstance(why, ast.IfExp) else [why]
        for leaf in leaves:
            assert isinstance(leaf, ast.Name), f"a wait's why is a named constant, not {ast.unparse(leaf)}"
            assert leaf.id in epoch_change.__all__, f"{leaf.id} is exported by epoch_change"
            named.add(leaf.id)
    assert named == {"LIST_NOT_STARTED", "LIST_NOT_REACHED", "LOG_RESTORING", "OWED_WAIT", "UNCONFIRMED_WAIT"}
    assert {getattr(epoch_change, name) for name in named} == {
        "list_not_started",
        "list_not_reached",
        "log_restoring",
        "owed",
        "unconfirmed",
    }
