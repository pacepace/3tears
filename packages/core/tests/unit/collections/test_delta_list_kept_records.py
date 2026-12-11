"""the epoch change log keeps a listed table's records until its durable list holds them (plan 2 T7b).

The contract this pins (the owner's rulings):

- the writer appends a listed table's record kept (``Nats-TTL: never``, on a log that keeps records), so it outlives
  the log's age;
- once the list holds it (or a gap entry passed it) and the log has aged past it, the fold asks the hub to remove it,
  once; the hub removes exactly that table's records, never past how far the log aged out;
- every record names its key's previous one, checked by the log at the append (option B): a list fallen past the
  log's age lists the kept records it still holds where each links back to its last, and writes its gap entry where a
  link does not meet (an unkept record between two kept ones aged out), where a record names none (a writer built
  before the chain, judged by age as before), or where nothing after a key's last record can say; the table's
  generation never goes back to a kept record held below the log's age;
- the writer reads a key's last record once, then names the one it appended last; another writer's append, or a
  record it named leaving the log, costs one refused append and one keyed read;
- a pod catching up, with change files kept or deleted once covered, gets every change or a loud gap;
- an unlisted table's record, a pod that names no listed table, a writer built before ``keep`` and a log that keeps no
  records all behave as before: the record ages out, and a list that missed it writes its gap entry, the loud answer;
- the keeper publishes how far the log aged out, and every reader judges age by it, not by a kept record holding the
  log's front;
- at night size (40 listed tables, a log of 100,000 records), a five-row change of one table costs the keeper two reads,
  the fold one ask and the hub one record removed.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from packages.core.tests.arrow_door_support import RecordingHub  # noqa: E402
from threetears.core.backends.broker_generation import COMMIT_LISTED_FIELD, naming_listed_tables  # noqa: E402
from threetears.core.collections.caller_transaction import CallerTransaction  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    DeltaRetention,
    TableDelta,
    read_delta_table,
    versioned_write_id,
    write_delta_file,
)
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.delta_list import DeltaListPosition, delta_file_ranges_at  # noqa: E402
from threetears.core.collections.epoch_change import (  # noqa: E402
    RECORD_DROPPED,
    ChangedRow,
    advance_recording,
    epoch_change_body,
    read_epoch_change_body,
    stored_prev,
)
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
from threetears.core.testing.delta_copies import NO_COPIES, SetCopies  # noqa: E402
from threetears.core.testing.kv import FakeChangeLog, FakeNatsClient  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402
from threetears.core.tenancy import PodTenants  # noqa: E402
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


async def _kept_log(
    keeps: bool = True, *, keyed: bool = False
) -> tuple[FakeNatsClient, EpochGenerationSource, EpochGenerationReader]:
    """the log declared, and (``keeps``) its owner turning kept records on: one write after, so the writer's view of
    the log says it keeps them. ``keyed``: the reader is a pod's, reading each table by its keys (here the platform
    key), so a walk is judged by each key's chain; otherwise it reads every key through the wildcard."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, keeps_records=keeps)
    await source.advance(_ELSEWHERE)
    await source.raise_bound(rollups=False)
    await source.advance(_ELSEWHERE)
    return bus, source, EpochGenerationReader(bus, tenants=PodTenants() if keyed else None)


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
    retention: DeltaRetention = "keep",
    copies: SetCopies | None = None,
) -> DeltaFolds:
    """a writer's fold started on a full published at ``at``; deleting, it holds a covered file for ``copies`` (none
    given: no copy holds one)."""
    publish_full_manifest(root, term=version - 4, tables={name: FullTable(version=at) for name in tables})
    folds = DeltaFolds(
        root,
        [FoldedTable.of(_schema(name), scope=_SCOPE) for name in tables],
        retention=retention,
        workers=workers,
        copies=(copies if copies is not None else NO_COPIES) if retention == "delete" else None,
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
    tmp_path: Path, workers: ProcessWorkers, *, keep: bool, keyed: bool = False
) -> tuple[FakeNatsClient, EpochGenerationSource, EpochGenerationReader, str, str]:
    """a writer lists one commit, goes away; a second commit and a night of other records follow, and the log ages out
    every record it does not keep; the keeper publishes how far. Both commits kept, or neither. Answers the bus,
    source, reader, the listed commit and the unheard one."""
    bus, source, reader = await _kept_log(keyed=keyed)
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


async def test_a_list_fallen_past_the_log_s_age_lists_every_kept_record_when_each_links_back_to_its_last(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a list whose writer was away past the log's age writes a gap entry, or skips a record, where every
    record of its table the log still holds (kept) names the one before it back to the list's last: the chain says
    nothing left the log, whatever its age (plan 2 T7b, option B). And if the records it then lists are not asked
    removed."""
    bus, source, reader, listed, unheard = await _away_past_the_log_s_age(tmp_path, workers, keep=True, keyed=True)
    assert _log(bus).holds(_seq(unheard)), "the kept record outlived the log's age"
    head = await _state(bus)
    assert head.aged_out_through == head.last_seq, "every record the log does not keep has aged out"
    hub = _Hub(source)
    again = await _started(
        tmp_path, source, reader, workers, (_LISTED,), at=f"{head.incarnation}:{head.last_seq}", version=9, hub=hub
    )
    after = await _commit(again, source, tmp_path, _LISTED, "w0003", keep=True)
    await _list_round(again, _LISTED)
    span = await _span(reader, tmp_path, workers, listed, after)
    assert span.outcome == "complete" and [r.token for r in span.records] == [unheard, after], span
    assert head.aged_out_through is not None
    assert hub.asks == [
        (_LISTED, head.incarnation, _seq(listed)),
        (_LISTED, head.incarnation, head.aged_out_through),
    ], "the list's last at its start, then through how far the log aged out once it listed past it"
    assert not _log(bus).holds(_seq(listed)) and not _log(bus).holds(_seq(unheard))
    assert _log(bus).holds(_seq(after)), "a record the log has not aged past stays"
    await again.close()


async def test_an_unkept_record_after_a_kept_one_that_aged_out_is_a_gap_never_a_generation_gone_back(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if, once an unkept record appended after a kept one of the same key (the hub's own advance of a listed
    table) has aged out, the table's generation goes back to the kept one, or any walk passes over the lost record:
    while nothing names it the generation is read as for a table whose records aged out and a list behind is told it
    is behind; once the next record names it, the list writes its gap entry. The case that broke the walk judged by
    what the log holds (plan 2 T7b)."""
    bus, source, reader = await _kept_log(keyed=True)
    start = await _state(bus)
    folds = await _started(
        tmp_path, source, reader, workers, (_LISTED,), at=f"{start.incarnation}:{start.last_seq}", version=5
    )
    listed = await _commit(folds, source, tmp_path, _LISTED, "w0001", keep=True)
    await folds.close()
    kept = await _commit(None, source, tmp_path, _LISTED, "w0002", keep=True)
    lost = await source.advance(_LISTED)
    for _ in range(3):
        await source.advance(_ELSEWHERE)
    _log(bus).age_out((await _state(bus)).last_seq)
    head_mark = await source.publish_aged_out_through()
    assert _log(bus).holds(_seq(kept)) and not _log(bus).holds(_seq(lost))
    now = await source.current(_LISTED)
    assert _seq(now) != _seq(kept) and _seq(now) < _seq(lost), "never back to the kept record: read as aged out"
    assert (await reader.quiet_after(_LISTED, listed)).aged_out, "a mark behind it is told it aged out"
    hub = _Hub(source)
    head = await _state(bus)
    again = await _started(
        tmp_path, source, reader, workers, (_LISTED,), at=f"{head.incarnation}:{head.last_seq}", version=9, hub=hub
    )
    await _list_round(again, _LISTED)
    behind = await _span(reader, tmp_path, workers, listed, lost)
    assert behind.outcome == "incomplete", behind
    after = await _commit(again, source, tmp_path, _LISTED, "w0003", keep=True)
    walk = await reader.changes_after(_LISTED, listed, after)
    assert (walk.complete, walk.reason) == (False, "aged_out"), "the next record names the lost one"
    span = await _span(reader, tmp_path, workers, listed, after)
    assert (span.outcome, span.reason) == ("incomplete", "list_gap"), span
    assert head_mark == head.aged_out_through
    await again.close()


async def test_a_record_a_writer_built_before_the_chain_appended_is_judged_by_age_and_never_vouched_past(
    tmp_path: Path,
) -> None:
    """Flips if a record naming no previous one (a writer built before the chain, mid-upgrade) is trusted as a link:
    a walk past the log's age over it must be told it aged out, as before, even where the records either side link;
    within the log's age nothing changes. Or if a reader reads a record naming its previous one any other way than
    one naming none (an older reader ignores the field)."""
    bus, source, reader = await _kept_log(keyed=True)
    mark = await source.advance_with_change(_LISTED, [ChangedRow(ids=["TX", "0"])], keep=True)
    kept = await source.advance_with_change(_LISTED, [ChangedRow(ids=["TX", "1"])], keep=True)
    old_body = epoch_change_body(_LISTED, [ChangedRow(ids=["TX", "2"])])
    old = await _log(bus).append(generation_kv_key(_LISTED), old_body, msg_id="an older writer", keep=True)
    newer = await source.advance_with_change(_LISTED, [ChangedRow(ids=["TX", "3"])], keep=True)
    (stored,) = await _log(bus).records_after(generation_kv_key(_LISTED), _seq(newer) - 1, _seq(newer))
    assert stored_prev(stored.value) == old, "the writer named the older writer's record, the key's last"
    within = await reader.changes_after(_LISTED, mark, newer)
    assert within.complete and [c.token for c in within.changes] == [kept, f"{mark.rpartition(':')[0]}:{old}", newer]
    for _ in range(3):
        await source.advance(_ELSEWHERE)
    _log(bus).age_out((await _state(bus)).last_seq)
    await source.publish_aged_out_through()
    tail = await source.advance_with_change(_LISTED, [ChangedRow(ids=["TX", "4"])], keep=True)
    past = await reader.changes_after(_LISTED, mark, tail)
    assert (past.complete, past.reason) == (False, "aged_out"), "the link into the older writer's record is untrusted"
    linked = await reader.changes_after(_LISTED, newer, tail)
    assert linked.complete, "two records that both name their previous one link, whatever the age"
    token = f"{mark.rpartition(':')[0]}:{old}"
    assert read_epoch_change_body(stored.value, _LISTED, token) == read_epoch_change_body(
        stored.value.rpartition(b',"prev":')[0] + b"}", _LISTED, token
    ), "the field changes nothing a reader reads"


async def _catching_up(tmp_path: Path, workers: ProcessWorkers, retention: DeltaRetention) -> tuple[Any, Any, Any]:
    """a pod catching up across a list whose first record the hub removed from the log once listed, then a span where
    an unkept record (the hub's own advance) aged out between two kept ones while the writer was away. Answers the
    spans a catching-up reader is given: start to the first record, the first to the last, and the same read again."""
    bus, source, reader = await _kept_log(keyed=True)
    start = await _state(bus)
    begin = f"{start.incarnation}:{start.last_seq}"
    hub = _Hub(source)
    folds = await _started(
        tmp_path, source, reader, workers, (_LISTED,), at=begin, version=5, hub=hub, retention=retention
    )
    first = await _commit(folds, source, tmp_path, _LISTED, "w0001", keep=True)
    for _ in range(3):
        await source.advance(_ELSEWHERE)
    _log(bus).age_out((await _state(bus)).last_seq)
    await source.publish_aged_out_through()
    await _list_round(folds, _LISTED)
    assert not _log(bus).holds(_seq(first)), "listed, aged past, and removed"
    await folds.close()
    await _commit(None, source, tmp_path, _LISTED, "w0002", keep=True)
    await source.advance(_LISTED)
    await _commit(None, source, tmp_path, _LISTED, "w0003", keep=True)
    for _ in range(3):
        await source.advance(_ELSEWHERE)
    _log(bus).age_out((await _state(bus)).last_seq)
    await source.publish_aged_out_through()
    head = await _state(bus)
    again = await _started(
        tmp_path,
        source,
        reader,
        workers,
        (_LISTED,),
        at=f"{head.incarnation}:{head.last_seq}",
        version=9,
        hub=hub,
        retention=retention,
    )
    last = await _commit(again, source, tmp_path, _LISTED, "w0004", keep=True)
    await _list_round(again, _LISTED)
    spans = (
        await _span(reader, tmp_path, workers, begin, first, position=0),
        await _span(reader, tmp_path, workers, first, last),
        await _span(reader, tmp_path, workers, first, last),
    )
    await again.close()
    return spans


def _every_change_or_a_loud_gap(span: Any, wanted: Sequence[str] | None) -> None:
    """a span ends with every change asked for, or says it does not: never complete and short."""
    if span.outcome == "complete":
        assert wanted is not None and [r.token for r in span.records] == list(wanted), span
    else:
        assert span.outcome == "incomplete" and span.reason, span


async def test_a_pod_catching_up_with_change_files_kept_gets_every_change_or_a_loud_gap(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if, with every change file kept (``retention="keep"``), a pod catching up is given a span short of a
    change without being told: across a record the hub removed once listed it is given that record, from the list;
    across an unkept record that aged out between two kept ones it is told the gap."""
    whole, across, again = await _catching_up(tmp_path, workers, "keep")
    assert whole.outcome == "complete" and len(whole.records) == 1, "the removed record is the list's to give"
    _every_change_or_a_loud_gap(whole, [whole.records[0].token])
    assert (across.outcome, across.reason) == ("incomplete", "list_gap"), across
    assert (again.outcome, again.reason) == (across.outcome, across.reason), "the same answer every time it is asked"


async def test_a_pod_catching_up_with_covered_change_files_deleted_gets_every_change_or_a_loud_gap(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if, with a change file deleted once the fulls cover it (the default, ``retention="delete"``), a pod
    catching up is given a span short of a change without being told, across a record the hub removed once listed
    or an unkept record that aged out between two kept ones."""
    whole, across, again = await _catching_up(tmp_path, workers, "delete")
    assert whole.outcome == "complete" and len(whole.records) == 1, "the removed record is the list's to give"
    _every_change_or_a_loud_gap(whole, [whole.records[0].token])
    assert (across.outcome, across.reason) == ("incomplete", "list_gap"), across
    assert (again.outcome, again.reason) == (across.outcome, across.reason), "the same answer every time it is asked"


#: a commit's rows in the catch-up test: four upserts (each past the first commit updates a key an earlier one wrote)
#: and, from the second commit on, one delete of a key an earlier one wrote: a five-row change
_UPSERTS = 4


def _night_commit(root: Path, table: str, name: str, step: int) -> tuple[str, dict[tuple[str, int], int | None]]:
    """commit ``step``'s delta file of ``table``, saved before its commit, and what it changes: each key onto its new
    votes, or None where it deletes the key."""
    schema = _schema(table)
    delta = TableDelta(
        name=table, types=rail_arrow_types(schema.columns), key=tuple(schema.pk_columns), scope_column="state"
    )
    first = step * (_UPSERTS - 1)
    geos = range(first, first + _UPSERTS)
    delta.rows([{"state": "TX", "geo_id": geo, "votes": step * 1_000 + geo} for geo in geos], ["votes"])
    changes: dict[tuple[str, int], int | None] = {("TX", geo): step * 1_000 + geo for geo in geos}
    if step:
        gone = first - (_UPSERTS - 1)
        delta.deletes([["TX", gone]], scope="TX")
        changes[("TX", gone)] = None
    return write_delta_file(root, delta, versioned_write_id(5, name)), changes


def _applied(root: Path, table: str, files: Sequence[str]) -> tuple[dict[tuple[str, int], int], int]:
    """the state a reader holds once it applies ``files`` in order from nothing, and the rows it read doing so."""
    state: dict[tuple[str, int], int] = {}
    read = 0
    for file in files:
        delta = read_delta_table(root / file, table=table)
        read += delta.rows.num_rows
        rows = delta.rows.select(["state", "geo_id", "votes"]).to_pylist()
        for row, deleted in zip(rows, delta.deleted.to_pylist(), strict=True):
            key = (row["state"], row["geo_id"])
            if deleted:
                state.pop(key, None)
            else:
                state[key] = row["votes"]
    return state, read


@pytest.mark.parametrize("retention", ["delete", "keep"])
async def test_a_pod_behind_while_its_tables_lines_left_the_log_catches_up_exactly_at_night_size(
    tmp_path: Path, workers: ProcessWorkers, retention: DeltaRetention
) -> None:
    """Flips if a pod's copy that stood still while the log aged a night out from under it and the hub removed its 40
    listed tables' lines does not catch up to exactly its writer's state: a table's range not complete (the fallback
    would be a whole reload, and the only full load is a cold start with no data), a commit missing or given twice,
    the files it names applying to any other state, or more rows read than were changed. Under both settings for the
    stored change files (the owner's ruling 2026-12-11 07:20Z): only what current pages need (``"delete"``, the copy's
    beat holding its files) and everything for history (``"keep"``).

    The night: twice, two commits of every table listed while the writer runs, then 100,000 other records (the writer
    listing inside the log's age, as its quiet pass does) that the log ages out, every record it does not keep, and
    the hub's removal of the listed lines. Then the writer away while a commit of every table lands, kept on the log
    past another night: the copy is told to wait, never a gap. The writer back, every table's next commit names what
    came before it, and the copy reads every commit from the list."""
    tables = tuple(f"t{n:02d}" for n in range(_NIGHT_TABLES))
    bus, source, reader = await _kept_log(keyed=True)
    state = await _state(bus)
    begin = f"{state.incarnation}:{state.last_seq}"
    # the pod's copy stands at the start, and its beat says so: a deleting fold holds every file it has not applied
    copies = SetCopies({"pod": dict.fromkeys(tables, begin)})
    hub = _Hub(source)
    folds = await _started(
        tmp_path, source, reader, workers, tables, at=begin, version=5, hub=hub, retention=retention, copies=copies
    )
    tokens: dict[str, list[str]] = {name: [] for name in tables}
    want: dict[str, dict[tuple[str, int], int]] = {name: {} for name in tables}
    changed = 0

    async def commit_every_table(step: int, *, told: bool) -> None:
        nonlocal changed
        files, epochs = {}, {}
        for name in tables:
            file, changes = _night_commit(tmp_path, name, f"w{step:04d}", step)
            rows = [ChangedRow(ids=[scope, str(geo)]) for scope, geo in changes]
            epochs[name] = await source.advance_with_change(name, rows, delta_file=file, keep=True)
            files[name] = file
            tokens[name].append(epochs[name])
            changed += len(changes)
            for key, votes in changes.items():
                if votes is None:
                    want[name].pop(key, None)
                else:
                    want[name][key] = votes
        if told:
            folds.committed(files, epochs, version=5, in_flight_from=None)
            await folds.wait()

    async def a_night_ages_out(*, writer_runs: bool) -> None:
        _log(bus).advance_head(_NIGHT_RECORDS)
        await source.advance(_ELSEWHERE)
        if writer_runs:
            # a running writer's list rounds keep its reach inside the log's age (a round at least each quiet pass)
            await _list_round(folds, tables[0])
        _log(bus).age_out((await _state(bus)).last_seq)
        await source.publish_aged_out_through()

    for step in range(2):
        await commit_every_table(2 * step, told=True)
        await commit_every_table(2 * step + 1, told=True)
        await a_night_ages_out(writer_runs=True)
        await _list_round(folds, tables[0])
    removed = [token for name in tables for token in tokens[name]]
    assert not any(_log(bus).holds(_seq(token)) for token in removed), "every listed line left the log"
    assert len(hub.asks) == 2 * _NIGHT_TABLES, "one ask a table a night"
    await folds.close()
    await commit_every_table(4, told=False)
    await a_night_ages_out(writer_runs=False)
    assert all(_log(bus).holds(_seq(tokens[name][-1])) for name in tables), "the unlisted lines are kept past the age"

    async def caught_up() -> tuple[Any, ...]:
        head = await _state(bus)
        upto = f"{head.incarnation}:{head.last_seq}"
        return await delta_file_ranges_at(
            reader, tmp_path, {name: (DeltaListPosition(begin, 0), upto) for name in tables}, workers=workers
        )

    # the writer away past the log's age: the copy is told to wait for it, never given a short range or a gap
    waits = {(answer.span.outcome, answer.span.reason) for answer in await caught_up()}
    assert waits == {("incomplete", "list_behind_log")}, waits
    head = await _state(bus)
    folds = await _started(
        tmp_path,
        source,
        reader,
        workers,
        tables,
        at=f"{head.incarnation}:{head.last_seq}",
        version=9,
        hub=hub,
        retention=retention,
        copies=copies,
    )
    await commit_every_table(5, told=True)
    caught = await caught_up()
    await folds.close()
    read = 0
    for name, answer in zip(tables, caught, strict=True):
        span = answer.span
        assert span.outcome == "complete", span
        assert [record.token for record in span.records] == tokens[name], "every commit, once, in order"
        assert answer.blocks_read <= -(-len(tokens[name]) // 128) + 1, answer.blocks_read
        held, rows = _applied(tmp_path, name, [record.file for record in span.records if record.file is not None])
        assert held == want[name], name
        read += rows
    # six commits a table: their upserts, and a delete in each but the first
    assert read == changed == _NIGHT_TABLES * (6 * _UPSERTS + 5), "rows read are the rows changed"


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


async def test_a_kept_record_is_stored_as_an_unkept_one_and_a_log_that_keeps_none_takes_it_plainly(
    tmp_path: Path,
) -> None:
    """Flips if keeping a record changes what is stored but the previous record it names (an older reader reads every
    record as before), or if a write naming its table listed fails, or is kept, on a log whose owner did not turn kept
    records on."""
    bus, source, _reader = await _kept_log()
    kept = await source.advance_with_change(_LISTED, [ChangedRow(ids=["TX", "1"])], keep=True)
    plain = await source.advance_with_change(_LISTED, [ChangedRow(ids=["TX", "1"])])
    (kept_entry,) = await _log(bus).records_after(generation_kv_key(_LISTED), _seq(kept) - 1, _seq(kept))
    (plain_entry,) = await _log(bus).records_after(generation_kv_key(_LISTED), _seq(plain) - 1, _seq(plain))
    assert stored_prev(plain_entry.value) == _seq(kept), "each names its key's previous record"
    assert kept_entry.value.rpartition(b',"prev":')[0] == plain_entry.value.rpartition(b',"prev":')[0]
    assert kept_entry.key == plain_entry.key and kept_entry.kept and not plain_entry.kept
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
    # no number published yet (it is as fresh as the keeper's last mark): the age says the walk is whole, but the
    # record after the lost one names it, so the walk is told what it missed all the same (plan 2 T7b, option B)
    assert state.aged_out_through is None and state.held_from == state.first_seq
    before = await reader.changes_after(_ELSEWHERE, mark, head)
    assert (before.complete, before.reason) == (False, RECORD_DROPPED), "the chain tells it before the number does"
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


async def test_a_burst_after_every_unkept_record_aged_out_names_where_the_log_let_go_and_reads_only_the_burst(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if, once the log has aged out every record it does not keep with nothing removed, a writer that does not
    remember its tables' last records (another hub process) makes a list that reached inside the log's age see a
    record left the log: each append must name the newest sequence the log no longer holds, never the log's head (a
    burst's earlier record of another table), so a walk from that reach is whole, no gap and no reload (the owner's
    ruling 2026-12-11 19:58Z). And if finding it reads more than the burst: at night size (40 tables, a log of
    100,000 records) the n-th append reads at most n records by sequence, never the log's length."""
    tables = tuple(f"t{n:02d}" for n in range(_NIGHT_TABLES))
    bus, source, reader = await _kept_log(keyed=True)
    rows = [ChangedRow(ids=["TX", "1"])]
    for table in tables:
        await source.advance_with_change(table, rows, keep=True)
    _log(bus).advance_head(_NIGHT_RECORDS)
    reach = await source.advance(_ELSEWHERE)  # where a list round inside the log's age reached
    _log(bus).age_out(_seq(reach))
    await source.publish_aged_out_through()
    assert (await _log(bus).oldest_unkept(1))[0] is None, "the log holds no record it does not keep"
    reads = 0
    newest_gone = _log(bus).newest_gone

    async def counted(start: int, head: int) -> tuple[int | None, int]:
        nonlocal reads
        answer = await newest_gone(start, head)
        reads += answer[1]
        return answer

    monkeypatch.setattr(_log(bus), "newest_gone", counted)
    other = EpochGenerationSource(bus, keeps_records=True)
    burst: list[tuple[str, str, int]] = []
    for table in tables:
        reads = 0
        burst.append((table, await other.advance_with_change(table, rows, keep=True), reads))
    for n, (table, token, read) in enumerate(burst, 1):
        (stored,) = await _log(bus).records_after(generation_kv_key(table), _seq(token) - 1, _seq(token))
        assert stored_prev(stored.value) == _seq(reach), (table, stored_prev(stored.value))
        walk = await reader.changes_after(table, reach, token)
        assert walk.complete and [change.token for change in walk.changes] == [token], (table, walk.reason)
        assert read <= n, (table, read)


async def test_the_fake_log_reads_back_from_its_head_to_the_newest_sequence_it_no_longer_holds() -> None:
    """Flips if the test log's ``newest_gone`` answers other than the newest sequence it no longer holds between its
    two bounds (aged out or removed), reads more than the held records above it plus one, or answers one where it
    holds every sequence."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, keeps_records=True)
    await source.advance(_ELSEWHERE)
    await source.raise_bound(rollups=False)
    log = _log(bus)
    first = await source.advance_with_change(_LISTED, [ChangedRow(ids=["TX", "1"])], keep=True)
    aged = await source.advance(_ELSEWHERE)
    log.age_out(_seq(aged))
    kept = [await source.advance_with_change(_LISTED, [ChangedRow(ids=["TX", str(n)])], keep=True) for n in range(3)]
    head = _seq(kept[-1])
    assert await log.newest_gone(1, head) == (_seq(aged), 4), "three held, then the one that aged out"
    assert await log.newest_gone(_seq(kept[0]), head) == (None, 3), "every one held: none"
    await log.remove_through(generation_kv_key(_LISTED), _seq(kept[1]))
    assert await log.newest_gone(1, head) == (_seq(kept[1]), 2), "a removal leaves its sequences gone too"
    assert log.holds(_seq(first)) is False


async def test_an_append_reads_nothing_once_its_writer_holds_the_key_s_last_record_at_night_size() -> None:
    """Flips if naming each record's previous one costs a read per append: at night size (40 tables, a log of 100,000
    records, 1,000 appends) the writer reads each key's last record once, then appends naming the one it appended
    last; a second writer's append to a key costs the first one refused append and one keyed read there; and a record
    the writer named that left the log costs the same, the next record still naming it."""
    tables = tuple(f"t{n:02d}" for n in range(_NIGHT_TABLES))
    bus, source, _reader = await _kept_log(keeps=False)
    log = _log(bus)
    log.advance_head(_NIGHT_RECORDS)
    rows = [ChangedRow(ids=["TX", str(n)]) for n in range(5)]
    reads = log.last_reads
    for _ in range(25):
        for table in tables:
            await source.advance_with_change(table, rows)
    assert (log.last_reads - reads, log.key_moved) == (_NIGHT_TABLES, 0), "one keyed read a key, then none"
    other = EpochGenerationSource(bus)
    theirs = await other.advance_with_change(tables[0], rows)
    reads = log.last_reads
    mine = await source.advance_with_change(tables[0], rows)
    assert (log.key_moved, log.last_reads - reads) == (1, 1), "refused once, read once, by key"
    (stored,) = await log.records_after(generation_kv_key(tables[0]), _seq(mine) - 1, _seq(mine))
    assert stored_prev(stored.value) == _seq(theirs), "it names the other writer's record, the key's last"
    named = await source.advance_with_change(tables[1], rows)
    log.age_out((await _state(bus)).last_seq)
    reads = log.last_reads
    after = await source.advance_with_change(tables[1], rows)
    (stored,) = await log.records_after(generation_kv_key(tables[1]), _seq(after) - 1, _seq(after))
    assert (log.key_moved, log.last_reads - reads) == (2, 1)
    told = stored_prev(stored.value)
    assert told is not None and told >= _seq(named), "a reader is told"


async def test_concurrent_appends_to_one_key_all_land_and_one_process_s_never_refuse_each_other() -> None:
    """Flips if naming the key's last record makes concurrent writers of one table fail: 32 commits of one process
    run one at a time per key (no append refused), and 32 processes each get their epoch, linked in order."""
    bus, source, reader = await _kept_log(keeps=False, keyed=True)
    log = _log(bus)
    mark = await source.advance(_LISTED)
    mine = await asyncio.gather(
        *(source.advance_with_change(_LISTED, [ChangedRow(ids=["TX", str(n)])]) for n in range(32))
    )
    assert log.key_moved == 0 and len({_seq(token) for token in mine}) == 32
    theirs = await asyncio.gather(
        *(EpochGenerationSource(bus).advance_with_change(_LISTED, [ChangedRow(ids=["TX", str(n)])]) for n in range(32))
    )
    assert len({_seq(token) for token in theirs}) == 32
    walk = await reader.changes_after(_LISTED, mark, max((*mine, *theirs), key=_seq))
    assert walk.complete and len(walk.changes) == 64, "every link meets"
