"""The change log's records name their commit's delta file (``docs/design-pod-delta-files.md``, decision 4).

Every record a write appends for a table names the file, a commit too large for one record included, so a follower
that reaches any of them has the whole commit; a write naming none appends records byte for byte as before. Every
record carries its commit's lowest row epoch (``s_min``) the same way (``design-append-only-l3.md``, decision 3).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from threetears.core.backends.broker_generation import naming_commit_s_max, naming_commit_s_min
from threetears.core.collections.epoch_change import ChangedRow, advance_recording, read_epoch_change_body
from threetears.core.collections.generation import advance_for_write
from threetears.core.ddl.row_epoch import next_epoch
from threetears.core.testing.kv import FakeChangeLog, FakeNatsClient
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationReader, EpochGenerationSource

_TABLE = "delta_files_test_results"
_FILE = f"{_TABLE}/0123456789abcdef0123456789abcdef.arrow"


async def test_every_record_of_a_write_names_its_delta_file() -> None:
    """Flips if a record of an opted-in table's commit, the earlier runs of a large one included, does not name the
    commit's delta file."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, database="platform")
    await source.start_log()
    start = await source.read(_TABLE) or f"{(await source.log_state()).incarnation}:0"  # type: ignore[union-attr]
    rows = [ChangedRow(ids=[f"{i:06d}" + "k" * 200]) for i in range(3_000)]
    head = await source.advance_with_change(_TABLE, rows, delta_file=_FILE)
    walk = await EpochGenerationReader(bus).changes_after(_TABLE, start, head)
    assert walk.complete and len(walk.changes) > 1
    assert {change.delta_file for change in walk.changes} == {_FILE}


async def test_a_write_naming_no_delta_file_appends_as_before() -> None:
    """Flips if a table that does not opt in gets a delta file field in its records."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    written = await source.advance_with_change(_TABLE, [ChangedRow(ids=["k1"])])
    raw = (await bus.change_log(EPOCH_CHANGES_BUCKET).at(int(written.rpartition(":")[2]))).value  # type: ignore[union-attr]
    assert "delta_file" not in json.loads(raw)
    record = await EpochGenerationReader(bus).change(_TABLE, written)
    assert record is not None and record.delta_file is None


async def test_a_loads_intent_record_names_its_file_unconfirmed_beside_its_loading_writer() -> None:
    """Flips if the log's source drops the loading writer's beat key from a load's intent record (the writer could then
    not tell a crashed hub from one still loading), or stores the file as confirmed."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    writer = "write-ledger.platform.hub-0195f3"
    written = await source.advance_with_change(
        _TABLE, None, prefixes=[{"state": "VA"}], unconfirmed_delta_file=_FILE, unconfirmed_writer=writer
    )
    record = await EpochGenerationReader(bus).change(_TABLE, written)
    assert record is not None
    assert (record.delta_file, record.delta_file_unconfirmed, record.unconfirmed_writer) == (_FILE, True, writer)


async def test_a_keys_only_file_goes_through_advance_recording_under_its_own_field() -> None:
    """Flips if lost-write recovery's or a log restore's keys-only file does not reach the log through
    ``advance_recording``, is stored as ``delta_file`` (an older reader would apply its null columns), or is not read
    back as the record's file marked keys-only."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    written = await advance_recording(source, _TABLE, None, keys_unknown=True, keys_delta_file=_FILE, repair=False)
    assert written is not None
    raw = (await bus.change_log(EPOCH_CHANGES_BUCKET).at(int(written.rpartition(":")[2]))).value  # type: ignore[union-attr]
    stored = json.loads(raw)
    assert "delta_file" not in stored and stored["keys_delta_file"] == _FILE
    record = await EpochGenerationReader(bus).change(_TABLE, written)
    assert record is not None and (record.delta_file, record.delta_file_keys_only) == (_FILE, True)


async def test_a_stopped_loads_record_carries_its_outcome_beside_its_unconfirmed_file() -> None:
    """Flips if the log's source drops the hub's outcome of a stopped load (what landed, what is in doubt): the writer
    then confirms a load that committed nothing by reading its request's keys from L3."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    outcome = {
        "rows_committed": 0,
        "whole_files": 0,
        "stopped_file": 0,
        "stopped_file_rows": 0,
        "rows_in_doubt": 0,
        "not_started_from": 1,
    }
    written = await advance_for_write(
        source,
        _TABLE,
        None,
        schema=None,
        prefixes=[{"state": "VA"}],
        unconfirmed_delta_file=_FILE,
        unconfirmed_outcome=outcome,
    )
    assert written is not None
    record = await EpochGenerationReader(bus).change(_TABLE, written)
    assert record is not None and record.delta_file_unconfirmed
    assert record.unconfirmed_outcome == outcome
    assert record.load_outcome is not None and record.load_outcome.nothing_landed


async def test_a_run_deleteds_record_carries_each_prefixs_delete_epoch() -> None:
    """Flips if the log's source drops a run deleted's delete epochs (one a prefix): a copy of a table that opts in to
    delta files then cannot tell the record from an older writer's load and reloads the table whole."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    prefixes = [{"state": "VA", "run_id": "run9"}]
    written = await advance_recording(source, _TABLE, None, prefixes=prefixes, run_deleted_at=[7 << 40])
    assert written is not None
    record = await EpochGenerationReader(bus).change(_TABLE, written)
    assert record is not None and record.whole_table and record.prefixes == prefixes
    assert record.run_deleted_at == [7 << 40]


async def test_every_record_of_a_commit_carries_its_lowest_row_epoch() -> None:
    """Flips if a record of a commit, the earlier runs of a large one or a keys-unknown one included, does not carry
    the commit's lowest row epoch (``s_min``, append-only L3 decision 3), whether the broker names it or the commit
    being settled in this context does."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, database="platform")
    await source.start_log()
    start = await source.read(_TABLE) or f"{(await source.log_state()).incarnation}:0"  # type: ignore[union-attr]
    s_min = next_epoch()
    rows = [ChangedRow(ids=[f"{i:06d}" + "k" * 200]) for i in range(3_000)]
    await advance_for_write(source, _TABLE, rows, schema=None, s_min=s_min)
    with naming_commit_s_min(s_min + 1):
        head = await advance_for_write(source, _TABLE, None, schema=None, keys_unknown=True)
    assert head is not None
    walk = await EpochGenerationReader(bus).changes_after(_TABLE, start, head)
    assert walk.complete and len(walk.changes) > 2
    assert [change.s_min for change in walk.changes] == [s_min] * (len(walk.changes) - 1) + [s_min + 1]


async def test_every_record_of_a_commit_carries_its_bracket_its_lowest_and_highest_row_epochs() -> None:
    """Flips if a record of a commit, the earlier runs of a large one or a keys-unknown one included, does not carry
    the commit's highest row epoch beside its lowest (``s_max``, plan T9: the bracket the durable list of delta files
    keeps), whether the broker names the pair or the commit being settled in this context does; or if an advance that
    names its own ``s_min`` takes the context's ``s_max`` (another commit's), or a write that joined no transaction
    (its statement stamp alone) names a top."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, database="platform")
    await source.start_log()
    start = await source.read(_TABLE) or f"{(await source.log_state()).incarnation}:0"  # type: ignore[union-attr]
    s_min = next_epoch()
    s_max = s_min + 40
    rows = [ChangedRow(ids=[f"{i:06d}" + "k" * 200]) for i in range(3_000)]
    await advance_for_write(source, _TABLE, rows, schema=None, s_min=s_min, s_max=s_max)
    with naming_commit_s_min(s_min + 1), naming_commit_s_max(s_max + 1):
        settled = await advance_for_write(source, _TABLE, None, schema=None, keys_unknown=True)
        own = await advance_for_write(source, _TABLE, [ChangedRow(ids=["own"])], schema=None, s_min=s_min + 2)
    assert settled is not None and own is not None
    walk = await EpochGenerationReader(bus).changes_after(_TABLE, start, own)
    assert walk.complete and len(walk.changes) > 3
    brackets = [(change.s_min, change.s_max) for change in walk.changes]
    assert brackets == [(s_min, s_max)] * (len(walk.changes) - 2) + [(s_min + 1, s_max + 1), (s_min + 2, None)]


async def test_a_record_from_a_writer_built_before_s_max_reads_with_none() -> None:
    """Flips if a record an older writer appended (its body names ``s_min`` and no ``s_max``) stops reading, or reads
    with a top it never named: the field is expand only, and the list's entry of it names no bracket."""
    older = b'{"table":"%s","rows":[{"ids":["k1"]}],"delta_file":"%s","s_min":7,"part":[0,1]}' % (
        _TABLE.encode(),
        _FILE.encode(),
    )
    record = read_epoch_change_body(older, _TABLE, "inc:3")
    assert (record.s_min, record.s_max, record.delta_file) == (7, None, _FILE)


async def test_a_commit_that_stamped_no_row_epoch_appends_no_s_min() -> None:
    """Flips if a record of a commit that names no lowest row epoch gets the field."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    written = await source.advance_with_change(_TABLE, [ChangedRow(ids=["k1"])])
    raw = (await bus.change_log(EPOCH_CHANGES_BUCKET).at(int(written.rpartition(":")[2]))).value  # type: ignore[union-attr]
    assert "s_min" not in json.loads(raw)
    assert "s_max" not in json.loads(raw)


async def test_concurrent_commits_of_a_table_interleave_and_each_record_names_its_place_in_its_own() -> None:
    """Flips if a commit's records stop naming their place among its records naming its file (``part``: index, count;
    a later one where the first went, ``part_from``), which is how the writer rebuilding a lost file finds every one of
    them. The records of two commits of one table appended at once are interleaved in the log (nothing holds a table's
    appends together), so their place in the log alone cannot say where a commit's records end."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, database="platform")
    await source.start_log()
    start = await source.read(_TABLE) or f"{(await source.log_state()).incarnation}:0"  # type: ignore[union-attr]
    other = f"{_TABLE}/fedcba9876543210fedcba9876543210.arrow"
    rows = [ChangedRow(ids=[f"{i:06d}" + "k" * 200]) for i in range(3_000)]
    await asyncio.gather(
        source.advance_with_change(_TABLE, rows, delta_file=_FILE),
        source.advance_with_change(_TABLE, rows, delta_file=other),
    )
    head = await source.read(_TABLE)
    assert head is not None
    walk = await EpochGenerationReader(bus).changes_after(_TABLE, start, head)
    files = [change.delta_file or "" for change in walk.changes]
    assert files != sorted(files), "the two commits' records are interleaved"
    for file in (_FILE, other):
        mine = [change for change in walk.changes if change.delta_file == file]
        first = int(mine[0].token.rpartition(":")[2])
        assert [change.part for change in mine] == [(index, len(mine)) for index in range(len(mine))]
        assert [change.part_from for change in mine] == [None] + [first] * (len(mine) - 1)


class _EmptiedOnce(FakeChangeLog):
    """a log that loses what it holds right after the ``after``-th append, as when every server restarts just then."""

    def __init__(self, bucket: str, after: int) -> None:
        super().__init__(bucket)
        self._left = after
        #: what each append asked to have kept
        self.asked_kept: tuple[bool, ...] = ()

    async def append(self, key: str, value: bytes, *, keep: bool = False, **how: Any) -> int:
        self.asked_kept = (*self.asked_kept, keep)
        seq = await super().append(key, value, keep=keep, **how)
        self._left -= 1
        if self._left == 0:
            self.empty_as_it_was()
        return seq


class _OneLog(FakeNatsClient):
    """a client whose change log is the one it is given."""

    def __init__(self, log: FakeChangeLog) -> None:
        super().__init__()
        self._log = log

    def change_log(self, name: str) -> FakeChangeLog:
        return self._log


async def test_a_commit_appended_again_to_a_log_that_was_lost_is_kept_and_names_its_parts_as_at_first() -> None:
    """Flips if the records put into the log that took the lost one's place age out, or a later one does not say where
    its commit began: the writer rebuilding the file would then not find the whole commit."""
    rows = [ChangedRow(ids=[f"{i:06d}" + "k" * 200]) for i in range(3_000)]
    counted = FakeNatsClient()
    await EpochGenerationSource(counted).advance_with_change(_TABLE, rows, delta_file=_FILE)
    whole = await counted.change_log(EPOCH_CHANGES_BUCKET).state()
    assert whole is not None and whole.last_seq > 1

    log = _EmptiedOnce(EPOCH_CHANGES_BUCKET, after=1 + whole.last_seq)
    source = EpochGenerationSource(_OneLog(log))
    await source.start_log()
    await log.raise_bound(64 * 1024 * 1024, rollups=True, keep_records=True)
    # so that the log is labelled, and the one that takes its place is another
    before = await source.advance_with_change("another", [ChangedRow(ids=["k"])])
    await source.start_log()
    written = await source.advance_with_change(_TABLE, rows, delta_file=_FILE, keep=True)
    incarnation = written.rpartition(":")[0]
    assert incarnation != before.rpartition(":")[0]
    walk = await EpochGenerationReader(_OneLog(log)).changes_after(_TABLE, f"{incarnation}:0", written)
    assert [change.part for change in walk.changes] == [(at, whole.last_seq) for at in range(whole.last_seq)]
    assert [change.part_from for change in walk.changes] == [None] + [1] * (whole.last_seq - 1)
    assert log.asked_kept[-whole.last_seq :] == (True,) * whole.last_seq


async def test_a_one_record_commit_naming_a_file_is_its_only_part_and_one_naming_none_names_no_part() -> None:
    """Flips if a commit of one record naming a delta file does not say it is the whole commit (``(0, 1)``), so the
    writer rebuilding its file would walk the log for parts that do not exist; or if a record naming no file, which no
    rebuild reads, carries a part."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    reader = EpochGenerationReader(bus)
    named = await reader.change(
        _TABLE, await source.advance_with_change(_TABLE, [ChangedRow(ids=["k1"])], delta_file=_FILE)
    )
    plain = await source.advance_with_change(_TABLE, [ChangedRow(ids=["k2"])])
    raw = (await bus.change_log(EPOCH_CHANGES_BUCKET).at(int(plain.rpartition(":")[2]))).value  # type: ignore[union-attr]
    assert named is not None and (named.part, named.part_from) == ((0, 1), None)
    assert "part" not in json.loads(raw)
