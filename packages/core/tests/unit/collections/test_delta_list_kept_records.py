"""the epoch change log keeps a listed table's records until its durable list holds them (plan 2 T7b).

The contract this pins (the owner's rulings):

- the writer appends a listed table's record kept (``Nats-TTL: never``, on a log that keeps records), so it outlives
  the log's age;
- once the list holds it (or a gap entry passed it) and the log has aged past it, the fold asks the hub to remove it,
  once; the hub removes exactly that table's records, never past how far the log aged out;
- a list fallen past the log's age still writes its gap entry, kept records or not: the log cannot say whether an
  unkept record of the table beside the kept ones aged out, so listing what it still holds could skip one silently
  (the walk that would list them is the owner's to settle);
- an unlisted table's record, a pod that names no listed table, a writer built before ``keep`` and a log that keeps no
  records all behave as before: the record ages out, and a list that missed it writes its gap entry, the loud answer;
- the keeper publishes how far the log aged out, and every reader judges age by it, not by a kept record holding the
  log's front;
- at night size (40 listed tables, a log of 100,000 records), a five-row change of one table costs the keeper two reads,
  the fold one ask and the hub one record removed.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from packages.core.tests.arrow_door_support import RecordingHub  # noqa: E402
from threetears.core.backends.broker_generation import COMMIT_LISTED_FIELD, naming_listed_tables  # noqa: E402
from threetears.core.collections.caller_transaction import CallerTransaction  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, versioned_write_id, write_delta_file  # noqa: E402
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.delta_list import DeltaListPosition, delta_file_ranges_at  # noqa: E402
from threetears.core.collections.epoch_change import ChangedRow, advance_recording  # noqa: E402
from threetears.core.collections.generation import advance_for_write  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.collections.volume_fulls import FullTable, publish_full_manifest  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.kv import FakeChangeLog, FakeNatsClient  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationReader, EpochGenerationSource  # noqa: E402
from threetears.epoch.generation import generation_kv_key  # noqa: E402
from threetears.nats.change_log import ChangeLogState  # noqa: E402

_LISTED, _ELSEWHERE = "votes", "elsewhere"
_SCOPE = ("state", "state:")
#: night size: the tables one writer folds, and the night's log behind them (``test_delta_list_reach``'s)
_NIGHT_TABLES = 40
_NIGHT_RECORDS = 100_000


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test kept records")
    try:
        yield made
    finally:
        await made.close()


def _schema(name: str) -> TableSchema:
    return TableSchema(
        name=name,
        primary_key=("state", "geo_id"),
        columns=[
            Column("state", STRING_TYPE),
            Column("geo_id", BIGINT_TYPE),
            Column("votes", BIGINT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
    )


def _save(root: Path, table: str, name: str) -> str:
    """a commit's delta file, saved before its commit."""
    schema = _schema(table)
    delta = TableDelta(
        name=table, types=rail_arrow_types(schema.columns), key=tuple(schema.pk_columns), scope_column="state"
    )
    delta.rows([{"state": "TX", "geo_id": 1, "votes": 3}], ["votes"])
    return write_delta_file(root, delta, versioned_write_id(5, name))


class _NoL3:
    """L3 the writer never reads: its full holds every table."""

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        raise AssertionError(f"the writer read L3: {sql}")


class _Hub:
    """the hub's door for the fold's asks: each ask recorded, then answered by the source's own removal, as the hub's
    handler calls it for the keys the pod reads the table under (here the one platform key)."""

    def __init__(self, source: EpochGenerationSource) -> None:
        self.source = source
        self.asks: list[tuple[str, str, int]] = []
        self.removed: list[int | None] = []

    async def __call__(self, table: str, incarnation: str, through: int) -> None:
        self.asks.append((table, incarnation, through))
        self.removed.append(await self.source.remove_listed(generation_kv_key(table), incarnation, through))


async def _kept_log(keeps: bool = True) -> tuple[FakeNatsClient, EpochGenerationSource, EpochGenerationReader]:
    """the log declared, and (``keeps``) its owner turning kept records on: one write after, so the writer's view of
    the log says it keeps them."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, keeps_records=keeps)
    await source.advance(_ELSEWHERE)
    await source.raise_bound(rollups=False)
    await source.advance(_ELSEWHERE)
    return bus, source, EpochGenerationReader(bus)


def _log(bus: FakeNatsClient) -> FakeChangeLog:
    return bus.change_log(EPOCH_CHANGES_BUCKET)


async def _state(bus: FakeNatsClient) -> ChangeLogState:
    state = await _log(bus).state()
    assert state is not None
    return state


def _seq(token: str) -> int:
    return int(token.rpartition(":")[2])


async def _started(
    root: Path,
    source: EpochGenerationSource,
    reader: EpochGenerationReader,
    workers: ProcessWorkers,
    tables: Sequence[str],
    *,
    at: str,
    version: int,
    hub: _Hub | None = None,
) -> DeltaFolds:
    publish_full_manifest(root, term=version - 4, tables={name: FullTable(version=at) for name in tables})
    folds = DeltaFolds(
        root, [FoldedTable.of(_schema(name), scope=_SCOPE) for name in tables], retention="keep", workers=workers
    )
    folds.remove_listed_by(hub)
    await folds.start(_NoL3(), source, changes=reader, version=version)
    await folds.wait()
    return folds


async def _commit(
    folds: DeltaFolds | None, source: EpochGenerationSource, root: Path, table: str, name: str, *, keep: bool
) -> str:
    """a commit of ``table`` with its delta file, its record kept or not as its writer named the table; told to the
    fold when one runs."""
    file = _save(root, table, name)
    token = await source.advance_with_change(table, [ChangedRow(ids=["TX", "1"])], delta_file=file, keep=keep)
    if folds is not None:
        folds.committed({table: file}, {table: token}, version=5, in_flight_from=None)
        await folds.wait()
    return token


async def _list_round(folds: DeltaFolds, table: str) -> None:
    """a round with no commit (a copy's ask for a state), so the list round after it runs with the log as it is."""
    assert folds.fold_states(table, frozenset({"state:TX"}))
    await folds.wait()


async def _span(
    reader: EpochGenerationReader, root: Path, workers: ProcessWorkers, after: str, upto: str, *, position: int = 1
) -> Any:
    (answer,) = await delta_file_ranges_at(
        reader, root, {_LISTED: (DeltaListPosition(after, position), upto)}, workers=workers
    )
    return answer.span


async def _away_past_the_log_s_age(
    tmp_path: Path, workers: ProcessWorkers, *, keep: bool
) -> tuple[FakeNatsClient, EpochGenerationSource, EpochGenerationReader, str, str]:
    """a writer lists one commit, goes away; a second commit and a night of other records follow, and the log ages out
    every record it does not keep; the keeper publishes how far. Both commits kept, or neither: a key never holds an
    unkept record after a kept one (the writer's per-key promise; the report names what breaks without it). Answers
    the bus, source, reader, the listed commit and the unheard one."""
    bus, source, reader = await _kept_log()
    start = f"{(await _state(bus)).incarnation}:{(await _state(bus)).last_seq}"
    folds = await _started(tmp_path, source, reader, workers, (_LISTED,), at=start, version=5)
    listed = await _commit(folds, source, tmp_path, _LISTED, "w0001", keep=keep)
    await folds.close()
    unheard = await _commit(None, source, tmp_path, _LISTED, "w0002", keep=keep)
    for _ in range(3):
        await source.advance(_ELSEWHERE)
    _log(bus).age_out((await _state(bus)).last_seq)
    await source.publish_aged_out_through()
    return bus, source, reader, listed, unheard


# --- a listed table's record outlives the log's age until listed, then is removed once ------------------------------


async def test_a_listed_table_s_record_outlives_the_log_s_age_until_listed_then_is_asked_removed_exactly_once(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a listed table's record leaves the log by age; if the fold asks the hub to remove it before the log
    has aged past it, does not ask once its list holds it and the log aged past it, or asks more than once; or if the
    hub's removal leaves it."""
    bus, source, reader = await _kept_log()
    start = await _state(bus)
    hub = _Hub(source)
    folds = await _started(
        tmp_path, source, reader, workers, (_LISTED,), at=f"{start.incarnation}:{start.last_seq}", version=5, hub=hub
    )
    listed = await _commit(folds, source, tmp_path, _LISTED, "w0001", keep=True)
    span = await _span(reader, tmp_path, workers, f"{start.incarnation}:{start.last_seq}", listed, position=0)
    assert span.outcome == "complete" and [r.token for r in span.records] == [listed], span
    assert hub.asks == [], "the log has not aged past it: nothing asked"
    for _ in range(3):
        await source.advance(_ELSEWHERE)
    _log(bus).age_out((await _state(bus)).last_seq)
    assert _log(bus).holds(_seq(listed)), "the kept record outlived the log's age"
    head = await _state(bus)
    assert await source.publish_aged_out_through() == head.last_seq
    await _list_round(folds, _LISTED)
    assert hub.asks == [(_LISTED, head.incarnation, _seq(listed))], "one ask, through the list's newest record"
    assert hub.removed == [_seq(listed)] and not _log(bus).holds(_seq(listed)), "the hub removed it"
    await _list_round(folds, _LISTED)
    await source.publish_aged_out_through()
    await _list_round(folds, _LISTED)
    assert len(hub.asks) == 1, "never asked again for the same records"
    # a newer record the log has not aged past is listed and kept, and not asked for until the log ages past it
    newer = await _commit(folds, source, tmp_path, _LISTED, "w0002", keep=True)
    await _list_round(folds, _LISTED)
    assert len(hub.asks) == 1 and _log(bus).holds(_seq(newer))
    await folds.close()


async def test_a_list_fallen_past_the_log_s_age_writes_its_gap_and_the_kept_records_it_passed_are_removed(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a list whose writer was away past the log's age lists past the span silently, though the log still
    holds the table's kept records there (nothing in the log says whether an unkept record of the table beside them
    aged out: the walk judged by what the log holds skipped one, test_an_unlisted_table_s_record_ages_out...), or if
    the kept records the gap entry passed stay in the log for ever."""
    bus, source, reader, listed, unheard = await _away_past_the_log_s_age(tmp_path, workers, keep=True)
    assert _log(bus).holds(_seq(unheard)), "the kept record outlived the log's age"
    head = await _state(bus)
    assert head.aged_out_through == head.last_seq, "every record the log does not keep has aged out"
    hub = _Hub(source)
    again = await _started(
        tmp_path, source, reader, workers, (_LISTED,), at=f"{head.incarnation}:{head.last_seq}", version=9, hub=hub
    )
    await _list_round(again, _LISTED)
    span = await _span(reader, tmp_path, workers, listed, unheard)
    assert (span.outcome, span.reason) == ("incomplete", "list_gap"), span
    assert hub.asks == [(_LISTED, head.incarnation, _seq(unheard))]
    assert not _log(bus).holds(_seq(listed)) and not _log(bus).holds(_seq(unheard))
    await again.close()


async def test_the_hub_removes_nothing_younger_than_the_log_s_age_whatever_it_is_asked(tmp_path: Path) -> None:
    """Flips if the hub's removal takes a record the log has not aged past (some follower's only news of a row), one of
    another log, or any record on a log that keeps none."""
    bus, source, _reader = await _kept_log()
    young = await _commit(None, source, tmp_path, _LISTED, "w0001", keep=True)
    state = await _state(bus)
    assert await source.remove_listed(generation_kv_key(_LISTED), state.incarnation, _seq(young)) is None
    await source.publish_aged_out_through()
    assert await source.remove_listed(generation_kv_key(_LISTED), "another-log", _seq(young)) is None
    assert _log(bus).holds(_seq(young)) and _log(bus).removed == []
    plain, plain_source, _ = await _kept_log(keeps=False)
    kept_nothing = await _commit(None, plain_source, tmp_path, _LISTED, "w0002", keep=True)
    plain_state = await _state(plain)
    assert not plain_state.keeps_records
    assert await plain_source.remove_listed(generation_kv_key(_LISTED), plain_state.incarnation, 10) is None
    assert _log(plain).holds(_seq(kept_nothing)) and _log(plain).removed == []


# --- an unlisted table, a peer naming none, a log that keeps none: as before ------------------------------------------


async def test_an_unlisted_table_s_record_ages_out_as_before_and_a_list_that_missed_it_writes_its_gap(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a record whose writer did not name its table listed is kept, stored any other way than before, or
    left out of the list silently: it ages out, and the list that missed it writes the gap entry its readers are told
    as ``list_gap``. Nothing is asked of the hub for it."""
    bus, source, reader, listed, unheard = await _away_past_the_log_s_age(tmp_path, workers, keep=False)
    assert not _log(bus).holds(_seq(unheard)), "an unlisted record ages out as before"
    head = await _state(bus)
    hub = _Hub(source)
    again = await _started(
        tmp_path, source, reader, workers, (_LISTED,), at=f"{head.incarnation}:{head.last_seq}", version=9, hub=hub
    )
    await _list_round(again, _LISTED)
    after = await _commit(again, source, tmp_path, _LISTED, "w0003", keep=False)
    span = await _span(reader, tmp_path, workers, listed, after)
    assert (span.outcome, span.reason) == ("incomplete", "list_gap"), span
    assert hub.asks == [], "nothing kept: nothing to remove"
    assert _log(bus).removed == [] and _log(bus).holds(_seq(after))
    await again.close()


async def test_a_kept_record_is_stored_byte_for_byte_as_an_unkept_one_and_a_log_that_keeps_none_takes_it_plainly(
    tmp_path: Path,
) -> None:
    """Flips if keeping a record changes what is stored (an older reader reads every record as before), or if a
    write naming its table listed fails, or is kept, on a log whose owner did not turn kept records on."""
    bus, source, _reader = await _kept_log()
    kept = await source.advance_with_change(_LISTED, [ChangedRow(ids=["TX", "1"])], keep=True)
    plain = await source.advance_with_change(_LISTED, [ChangedRow(ids=["TX", "1"])])
    (kept_entry,) = await _log(bus).records_after(generation_kv_key(_LISTED), _seq(kept) - 1, _seq(kept))
    (plain_entry,) = await _log(bus).records_after(generation_kv_key(_LISTED), _seq(plain) - 1, _seq(plain))
    assert kept_entry.value == plain_entry.value and kept_entry.key == plain_entry.key
    _log(bus).age_out(_seq(plain))
    assert _log(bus).holds(_seq(kept)) and not _log(bus).holds(_seq(plain))
    off, off_source, _ = await _kept_log(keeps=False)
    named = await off_source.advance_with_change(_LISTED, [ChangedRow(ids=["TX", "1"])], keep=True)
    _log(off).age_out(_seq(named))
    assert not _log(off).holds(_seq(named)), "a log that keeps no records takes the write as before"


async def test_a_pod_naming_no_listed_table_sends_no_field_and_one_naming_them_sends_them_on_its_commit() -> None:
    """Flips if a commit's ``l3.tx.commit`` carries the listed-tables field when the writer named none (the request
    is byte for byte as before), or leaves out the tables its fold lists once it named them."""

    async def commit(tell: Any) -> dict[str, Any]:
        hub = RecordingHub(write_arrow=True)
        proxy = hub.proxy()
        if tell is not None:
            proxy.tell_listed_tables(tell)
        async with proxy.acquire() as conn, CallerTransaction(conn) as transaction:
            transaction.note_write_version(17)
        [body] = [json.loads(data) for subject, data in hub.raw if subject.endswith("tx.commit")]
        assert isinstance(body, dict)
        return body

    silent = await commit(None)
    assert COMMIT_LISTED_FIELD not in silent
    told = await commit(lambda: frozenset({"votes", "runs"}))
    assert told[COMMIT_LISTED_FIELD] == ["runs", "votes"]
    assert {key: value for key, value in told.items() if key not in (COMMIT_LISTED_FIELD, "correlation_id")} == {
        key: value for key, value in silent.items() if key != "correlation_id"
    }
    assert COMMIT_LISTED_FIELD not in await commit(lambda: ()), "an empty list names none"


async def test_an_advance_keeps_its_record_only_where_its_commit_named_the_table_and_an_older_writer_appends_plainly(
    tmp_path: Path,
) -> None:
    """Flips if a write's own advance keeps a record its commit did not name listed, drops one it did, or hands
    ``keep`` to a writer built before it (which would refuse the call)."""
    bus, source, _reader = await _kept_log()
    plain = await advance_for_write(source, _LISTED, [ChangedRow(ids=["TX", "1"])], schema=None)
    with naming_listed_tables({_LISTED}):
        named = await advance_for_write(source, _LISTED, [ChangedRow(ids=["TX", "2"])], schema=None)
        other = await advance_for_write(source, _ELSEWHERE, [ChangedRow(ids=["TX", "3"])], schema=None)
    assert plain is not None and named is not None and other is not None
    _log(bus).age_out((await _state(bus)).last_seq)
    assert [_log(bus).holds(_seq(token)) for token in (plain, named, other)] == [False, True, False]

    class _OlderWriter:
        """a source built before ``keep``: its advance takes no such keyword."""

        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def current(self, table_name: str) -> str:
            return "old:1"

        async def advance(self, table_name: str) -> str:
            return "old:1"

        async def advance_with_change(
            self, table_name: str, rows: Any, *, keys_unknown: bool = False, tenant: str | None = None
        ) -> str:
            self.calls.append({"table": table_name, "keys_unknown": keys_unknown})
            return "old:1"

    older = _OlderWriter()
    assert await advance_recording(older, _LISTED, [ChangedRow(ids=["TX", "1"])], keep=True, repair=False) == "old:1"
    assert older.calls == [{"table": _LISTED, "keys_unknown": False}]


# --- how far the log aged out decides, not the front a kept record holds ---------------------------------------------


async def test_the_aged_out_number_not_the_log_s_front_decides_what_a_reader_takes_for_aged_out() -> None:
    """Flips if a reader takes a walk over records the log let go for a whole one because a kept record holds the
    log's front, or reads anything differently from before on a log whose owner published no number."""
    bus, source, reader = await _kept_log()
    mark = await source.advance(_ELSEWHERE)
    kept = await source.advance_with_change(_LISTED, [ChangedRow(ids=["TX", "1"])], keep=True)
    gone = await source.advance(_ELSEWHERE)
    head = await source.advance(_ELSEWHERE)
    _log(bus).age_out(_seq(gone))
    state = await _state(bus)
    assert state.first_seq == _seq(kept), "the kept record holds the log's front"
    # no number published yet: the front alone decides, as before (the walk finds the newest and calls it whole)
    assert state.aged_out_through is None and state.held_from == state.first_seq
    before = await reader.changes_after(_ELSEWHERE, mark, head)
    assert before.complete, "as before: the front is the only judge"
    assert await source.publish_aged_out_through() == _seq(gone)
    state = await _state(bus)
    assert state.held_from == _seq(gone) + 1
    walked = await reader.changes_after(_ELSEWHERE, mark, head)
    assert (walked.complete, walked.reason) == (False, "aged_out"), "a record after the mark aged out"
    assert (await reader.quiet_after(_ELSEWHERE, mark)).aged_out
    assert await reader.change(_LISTED, kept) is None, "a follower past the number reads the list, not the log"
    # a log that keeps no records: nothing is read and nothing published, the front decides
    plain, plain_source, _ = await _kept_log(keeps=False)
    assert await plain_source.publish_aged_out_through() is None
    assert (await _state(plain)).aged_out_through is None


# --- change-sized at night size --------------------------------------------------------------------------------------


async def test_a_five_row_change_of_one_listed_table_costs_change_sized_work_at_night_size(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if, with 40 listed tables and a log of 100,000 records behind them, a five-row change of one table costs
    more than change-sized work once the log ages past it: the keeper reads more than the kept record and the one
    after it, the fold asks the hub for any table but the changed one or more than once, or the hub removes more than
    that table's one record."""
    tables = tuple(f"t{n:02d}" for n in range(_NIGHT_TABLES))
    bus, source, reader = await _kept_log()
    state = await _state(bus)
    hub = _Hub(source)
    folds = await _started(
        tmp_path, source, reader, workers, tables, at=f"{state.incarnation}:{state.last_seq}", version=5, hub=hub
    )
    file = _save(tmp_path, tables[0], "w0001")
    rows = [ChangedRow(ids=["TX", str(n)]) for n in range(5)]
    token = await source.advance_with_change(tables[0], rows, delta_file=file, keep=True)
    folds.committed({tables[0]: file}, {tables[0]: token}, version=5, in_flight_from=None)
    await folds.wait()
    _log(bus).advance_head(_NIGHT_RECORDS)
    await source.advance(_ELSEWHERE)
    _log(bus).age_out((await _state(bus)).last_seq)
    reads: list[int] = []
    oldest_unkept = _log(bus).oldest_unkept

    async def counted(seq: int) -> tuple[int | None, int]:
        answer = await oldest_unkept(seq)
        reads.append(answer[1])
        return answer

    monkeypatch.setattr(_log(bus), "oldest_unkept", counted)
    held = (await _state(bus)).last_seq
    assert await source.publish_aged_out_through() == held
    assert sum(reads) <= 2, reads
    await _list_round(folds, tables[1])
    assert hub.asks == [(tables[0], state.incarnation, _seq(token))], "one ask, of the changed table alone"
    assert _log(bus).removed == [(generation_kv_key(tables[0]), _seq(token))]
    assert not _log(bus).holds(_seq(token))
    # the next mark: the log holds nothing kept, so the keeper reads one record or none
    reads.clear()
    await source.publish_aged_out_through()
    assert sum(reads) <= 1, reads
    await folds.close()
