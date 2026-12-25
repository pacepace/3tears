"""an owed delta file: a record names a file its table's owning writer still owes (study of resets the hub makes itself,
2026-12-02, option (c); study of unknown keys, causes 2, 5 and 6). Every reader waits on it, keeping what it holds; the
owner writes it by key, marked confirmed; every reader then applies it. No reader reloads or rebuilds the table.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.registry import CollectionRegistry  # noqa: E402
from threetears.core.arrow_keys import PREFIX_WIDTH  # noqa: E402
from threetears.core.collections.delta_files import read_delta_key_rows  # noqa: E402
from threetears.core.collections.delta_list import append_delta_list_job  # noqa: E402
from threetears.core.collections.delta_recreate import DeltaRecreator, owed_file_confirmed  # noqa: E402
from threetears.core.collections.owed_holds import OwedHold  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.collections.epoch_change import (  # noqa: E402
    OWED_WAIT,
    ChangedRow,
    DeltaFileRange,
    EpochChange,
    advance_recording,
    delta_range_keys,
    epoch_change_body,
    read_epoch_change_body,
)
from threetears.core.collections.generation import advance_for_write  # noqa: E402
from threetears.core.tenancy import PodTenants, tenant_column, value_tenant  # noqa: E402
from threetears.core.testing.delta_lists import delta_list_entry  # noqa: E402
from threetears.core.testing.kv import FakeNatsClient  # noqa: E402
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationReader, EpochGenerationSource  # noqa: E402
from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402

from packages.core.tests.unit.collections.listed_entries import list_alone, read_back  # noqa: E402

_TABLE = "owed_results"
_OWED = f"{_TABLE}/0123456789abcdef0123456789abcdef.arrow"


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    """the worker process a durable list's blocks are read in."""
    made = ProcessWorkers(workers=1, name="test owed files list")
    try:
        yield made
    finally:
        await made.close()


def test_a_reset_names_an_owed_clear_under_its_own_fields_so_an_older_reader_reads_the_reset_as_before() -> None:
    """Flips if an owed file is stored where an older reader would apply it or refuse the record (``delta_file`` or
    ``unconfirmed_delta_file``), or a newer reader does not read it as the file every reader waits on."""
    body = epoch_change_body(_TABLE, None, reason="reset", owed_delta_file=_OWED, owed_kind="cleared")
    stored = json.loads(body)
    assert stored["owed_delta_file"] == _OWED and stored["owed_kind"] == "cleared"
    assert "delta_file" not in stored and "unconfirmed_delta_file" not in stored and "keys_delta_file" not in stored

    record = read_epoch_change_body(body, _TABLE, "inc:4")
    assert record.delta_file == _OWED and record.delta_file_unconfirmed and record.delta_file_owed == "cleared"
    assert not record.delta_file_keys_only and record.whole_table and record.reason == "reset"

    # an older reader's model knows none of the new fields: the reset as it read it before, naming no file
    older = {key: value for key, value in stored.items() if key not in ("owed_delta_file", "owed_kind")}
    as_before = read_epoch_change_body(json.dumps(older).encode(), _TABLE, "inc:4")
    assert as_before.delta_file is None and not as_before.delta_file_unconfirmed and as_before.reason == "reset"


def test_an_owed_keys_file_may_name_listed_keys_a_bracket_or_prefixes_and_reads_keys_only() -> None:
    """Flips if an owed ``keys`` file cannot be named on a record of listed keys, of a bracket or of prefixes, or is
    not read as keys-only (a copy would then merge it as rows)."""
    listed = read_epoch_change_body(
        epoch_change_body(_TABLE, [ChangedRow(ids=["a", "1"])], owed_delta_file=_OWED, owed_kind="keys"),
        _TABLE,
        "inc:5",
    )
    assert listed.delta_file_owed == "keys" and listed.delta_file_keys_only and listed.delta_file_unconfirmed
    bracket = read_epoch_change_body(
        epoch_change_body(_TABLE, None, keys_unknown=True, s_min=10, s_max=20, owed_delta_file=_OWED, owed_kind="keys"),
        _TABLE,
        "inc:6",
    )
    assert bracket.keys_unknown and bracket.delta_file_owed == "keys"
    cleared = read_epoch_change_body(
        epoch_change_body(_TABLE, None, prefixes=[{"race": "r1"}], owed_delta_file=_OWED, owed_kind="keys"),
        _TABLE,
        "inc:7",
    )
    assert cleared.prefixes == [{"race": "r1"}] and cleared.delta_file_owed == "keys"


@pytest.mark.parametrize(
    ("rows", "reason", "kind", "extra"),
    [
        (None, "reset", "rows", {}),  # no such kind
        ([ChangedRow(ids=["a"])], None, "cleared", {}),  # a clear owed on rows written
        (None, None, "keys", {"keys_unknown": True}),  # keys unknown, and no bracket to name them by
        (None, "reset", "cleared", {"delta_file": f"{_TABLE}/ffffffffffffffffffffffffffffffff.arrow"}),  # beside a file
    ],
)
def test_an_owed_file_the_record_cannot_describe_is_refused(
    rows: list[ChangedRow] | None, reason: str | None, kind: str, extra: dict[str, object]
) -> None:
    """Flips if a record names an owed file its owner could not write from the record alone, or one beside another
    file."""
    with pytest.raises(ValueError):
        epoch_change_body(_TABLE, rows, reason=reason, owed_delta_file=_OWED, owed_kind=kind, **extra)  # type: ignore[arg-type]


async def test_advance_for_write_names_the_owed_file_on_every_record_of_its_keys() -> None:
    """Flips if ``advance_for_write`` drops the owed file and its kind, or a large change's later records name none
    (a reader reaching one of them would read past a file not yet written)."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, database="platform")
    await source.start_log()
    start = f"{(await source.log_state()).incarnation}:0"  # type: ignore[union-attr]
    rows = [ChangedRow(ids=[f"{i:06d}" + "k" * 200]) for i in range(3_000)]
    head = await advance_for_write(
        source, _TABLE, rows, schema=None, owed_delta_file=_OWED, owed_kind="keys", s_min=10, s_max=20
    )
    assert head is not None
    walk = await EpochGenerationReader(bus).changes_after(_TABLE, start, head)
    assert walk.complete and len(walk.changes) > 1
    assert {(change.delta_file, change.delta_file_owed) for change in walk.changes} == {(_OWED, "keys")}
    reset = await advance_recording(source, _TABLE, None, reason="reset", owed_delta_file=_OWED, owed_kind="cleared")
    raw = (await bus.change_log(EPOCH_CHANGES_BUCKET).at(int(str(reset).rpartition(":")[2]))).value  # type: ignore[union-attr]
    assert json.loads(raw)["owed_kind"] == "cleared"


async def test_an_owed_file_is_never_named_under_a_key_its_owner_does_not_read() -> None:
    """Flips if one owed file is named on records under two keys (rows of two tenants), or under a key the table's
    owner never reads (a column table's rows under a customer's key: its owner, ``PodTenants(schema=...)``, reads such
    a table under ``_all``). The owner writes the file only from a record its own reader finds, so a record elsewhere
    names a file nobody writes, and every platform reader of ``*.<table>.e`` waits on it for ever. Refused before
    anything is appended: the caller named the file."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, database="platform")
    await source.start_log()
    two = [ChangedRow(ids=["a"], tenant=value_tenant("c1")), ChangedRow(ids=["b"])]
    with pytest.raises(ValueError, match="one key"):
        await source.advance_with_change(_TABLE, two, owed_delta_file=_OWED, owed_kind="keys")
    customer = [ChangedRow(ids=["a"], columns={"customer_id": "c1"})]
    with pytest.raises(ValueError, match="never reads"):
        await advance_for_write(
            source,
            _TABLE,
            customer,
            schema="agent_owner",
            tenancy=tenant_column("customer_id"),
            owed_delta_file=_OWED,
            owed_kind="keys",
        )
    assert (await source.log_state()).last_seq == 0, "nothing appended"  # type: ignore[union-attr]
    everyone = [ChangedRow(ids=["a"], columns={"customer_id": None})]
    token = await advance_for_write(
        source,
        _TABLE,
        everyone,
        schema="agent_owner",
        tenancy=tenant_column("customer_id"),
        owed_delta_file=_OWED,
        owed_kind="keys",
    )
    assert token is not None
    owner = EpochGenerationReader(bus, tenants=PodTenants(schema="agent_owner"))
    record = await owner.change(_TABLE, token)
    assert record is not None and record.delta_file == _OWED, "under _all: the owner's own reader finds it"


async def test_a_source_built_before_owed_files_records_the_change_naming_none() -> None:
    """Flips if an owed file is handed to a source that does not take it (an older broker): the change must be recorded
    as it was before, never refused and never named as a confirmed file."""

    class _Older:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        async def advance(self, table_name: str) -> str:
            return "inc:1"

        async def advance_with_change(
            self, table_name: str, rows: object, *, keys_unknown: bool = False, reason: str | None = None
        ) -> str:
            self.calls.append({"reason": reason})
            return "inc:1"

    older = _Older()
    await advance_recording(older, _TABLE, None, reason="reset", owed_delta_file=_OWED, owed_kind="cleared")  # type: ignore[arg-type]
    assert older.calls == [{"reason": "reset"}]


async def test_a_range_waits_on_an_owed_file_and_is_known_once_the_owner_confirms_it(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a reader following by key passes an owed record before its file is written (it would miss the change)
    or answers it unknown (it would start again from a full) instead of waiting on it."""
    record = read_epoch_change_body(
        epoch_change_body(_TABLE, None, reason="reset", owed_delta_file=_OWED, owed_kind="cleared"), _TABLE, "inc:2"
    )
    # listed by the writer's fold and read back by position from the list as stored
    await asyncio.to_thread(list_alone, tmp_path, record)
    listed = await read_back(tmp_path, record, workers)
    assert listed.owed == "cleared" and not listed.confirmed and listed.reset
    span = DeltaFileRange(table=_TABLE, after="inc:1", upto="inc:2", outcome="complete", records=(listed,))
    waiting = delta_range_keys(span, {})
    assert (waiting.outcome, waiting.why, waiting.token) == ("wait", OWED_WAIT, "inc:2")


def test_an_older_list_entry_reads_without_the_owed_kind_and_an_older_reader_of_the_list_waits(tmp_path: Path) -> None:
    """Flips if a durable list entry of a record naming no owed file gains a field (every list written before stays
    format 1), or an owed entry drops ``unconfirmed`` (an older reader of the list would pass it unwritten)."""
    plain = EpochChange(table=_TABLE, token="inc:3", rows=[ChangedRow(ids=["a"])], delta_file=_OWED)
    # each entry as the list's block stores it, each in a list of its own
    assert "owed" not in list_alone(tmp_path / "plain", plain)
    owed = read_epoch_change_body(
        epoch_change_body(_TABLE, [ChangedRow(ids=["a"])], owed_delta_file=_OWED, owed_kind="keys"), _TABLE, "inc:4"
    )
    encoded = list_alone(tmp_path / "owed", owed)
    assert encoded["unconfirmed"] is True and encoded["owed"] == "keys" and encoded["keys_only"] is True


# --- B: the owner writes the owed file from the record alone, by key -------------------------------------------------


class _NoL3:
    """L3 that answers nothing: the owner's write of an owed clear or of listed keys reads no row."""

    statements = 0

    async def fetch(self, query: str, *args: object) -> list[object]:
        type(self).statements += 1
        raise AssertionError(f"an owed file of a clear or of listed keys reads nothing from L3: {query}")


class _Fold:
    """the owner's fold, told each owed file written: a clear as any confirmed file, a keys-only one to read by key."""

    def __init__(self) -> None:
        self.told: list[tuple[str, str, str]] = []

    def confirmed(self, table: str, *, file: str, epoch: str) -> None:
        self.told.append(("confirmed", file, epoch))

    def keys_confirmed(self, table: str, *, file: str, epoch: str) -> None:
        self.told.append(("keys_confirmed", file, epoch))


def _followed() -> FollowedTable:
    return FollowedTable(
        name=_TABLE,
        key=("race", "geo_id"),
        columns=(
            Column(name="race", column_type=STRING_TYPE),
            Column(name="geo_id", column_type=BIGINT_TYPE),
            Column(name="votes", column_type=BIGINT_TYPE),
        ),
        delta_files=True,
    )


async def _owned(tmp_path: Path) -> tuple[EpochGenerationSource, DeltaRecreator, _Fold]:
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, database="platform")
    await source.start_log()
    fold = _Fold()
    recreator = DeltaRecreator([_followed()], _NoL3(), source, root=tmp_path, folds=fold, generations=source)
    return source, recreator, fold


async def test_the_owner_writes_an_owed_clear_reading_nothing_and_once(tmp_path: Path) -> None:
    """Flips if the owner's write of an owed ``cleared`` file reads L3, is not the clear alone marked confirmed, writes
    again once confirmed, or is not told to its fold as a confirmed file (folded as the reset it is)."""
    source, recreator, fold = await _owned(tmp_path)
    token = await advance_recording(source, _TABLE, None, reason="reset", owed_delta_file=_OWED, owed_kind="cleared")
    record = await source.change(_TABLE, str(token))
    assert record is not None and record.delta_file_owed == "cleared"
    _NoL3.statements = 0

    assert await recreator.confirm_owed(_TABLE, record) == "recreated"
    read = read_delta_key_rows(tmp_path / _OWED, state_column="race", table=_TABLE)
    assert read.confirmed and read.prefixes.column(PREFIX_WIDTH).to_pylist() == [0] and read.rows.num_rows == 0
    assert fold.told == [("confirmed", _OWED, token)]
    assert await recreator.confirm_owed(_TABLE, record) == "present", "idempotent: a confirmed file is left as it is"
    assert _NoL3.statements == 0 and len(fold.told) == 1


async def test_the_owner_writes_an_owed_keys_file_from_every_record_s_listed_keys_reading_nothing(
    tmp_path: Path,
) -> None:
    """Flips if an owed ``keys`` file of listed keys misses a key of a later record of the change (one too large for
    one record), reads L3 for keys the records already name, is not keys-only and confirmed, or is told to the fold as
    rows to fold (its columns but the key are null)."""
    source, recreator, fold = await _owned(tmp_path)
    rows = [ChangedRow(ids=[f"r{i % 7}" + "x" * 200, str(i)]) for i in range(2_000)]
    token = await advance_recording(source, _TABLE, rows, owed_delta_file=_OWED, owed_kind="keys")
    walk = await source.changes_after(_TABLE, f"{str(token).rpartition(':')[0]}:0", str(token))
    assert len(walk.changes) > 1, "the change is several records"
    first = walk.changes[0]
    _NoL3.statements = 0

    assert await recreator.confirm_owed(_TABLE, first) == "recreated"
    read = read_delta_key_rows(tmp_path / _OWED, state_column="race", table=_TABLE)
    assert read.confirmed and read.keys_only and read.prefixes.num_rows == 0
    assert read.rows.num_rows == 2_000 and read.rows.schema.field("geo_id").type == pa.int64()
    assert fold.told == [("keys_confirmed", _OWED, first.token)]
    assert _NoL3.statements == 0


async def test_an_owed_keys_file_of_a_record_naming_prefixes_carries_each_prefix_s_clear(tmp_path: Path) -> None:
    """Flips if the owner's write of an owed ``keys`` file drops a prefix its record names (2026-12-05, the question of
    whether every rewritten file carries its record's clears): the change cleared that prefix in L3, and a copy applies
    a file's own clears alone, so it would keep the prefix's rows L3 deleted. Nothing is read from L3."""
    source, recreator, fold = await _owned(tmp_path)
    token = await advance_recording(
        source, _TABLE, None, prefixes=[{"race": "r1"}], owed_delta_file=_OWED, owed_kind="keys"
    )
    record = await source.change(_TABLE, str(token))
    assert record is not None and record.delta_file_owed == "keys" and record.prefixes == [{"race": "r1"}]
    _NoL3.statements = 0

    assert await recreator.confirm_owed(_TABLE, record) == "recreated"
    read = read_delta_key_rows(tmp_path / _OWED, state_column="race", table=_TABLE)
    assert read.confirmed and read.keys_only
    assert read.prefixes.column("race").to_pylist() == ["r1"]
    assert read.prefixes.column(PREFIX_WIDTH).to_pylist() == [1], "the prefix's clear, not the table's"
    assert _NoL3.statements == 0


async def test_an_owed_keys_file_of_a_change_not_wholly_appended_is_pending_never_written_partial(
    tmp_path: Path,
) -> None:
    """Flips if the owner writes an owed keys file before every record of its change is appended (its keys would be
    fewer than the change's, and a reader would pass the change missing them)."""
    source, _, _ = await _owned(tmp_path)
    head = await source.advance_with_change(
        _TABLE, [ChangedRow(ids=["r1", "1"])], owed_delta_file=_OWED, owed_kind="keys"
    )
    record = await source.change(_TABLE, head)
    assert record is not None
    torn = record.model_copy(update={"part": (0, 2)})  # its second record not appended yet

    class _Torn:
        async def change(self, table: str, token: str) -> EpochChange | None:
            return torn

        async def changes_after(self, table: str, after: str, upto: str) -> object:
            return await source.changes_after(table, after, upto)

    recreator = DeltaRecreator([_followed()], _NoL3(), _Torn(), root=tmp_path, generations=source)  # type: ignore[arg-type]
    assert await recreator.confirm_owed(_TABLE, torn) == "pending"
    assert not (tmp_path / _OWED).exists()


async def test_two_owners_racing_on_one_owed_file_each_leave_it_whole_and_confirmed(tmp_path: Path) -> None:
    """Flips if two writers (a lease handed over mid-write) confirming one owed file at once can leave it partly
    written or unconfirmed: each writes through a temporary name renamed into place, so a reader sees one whole file."""
    source, first, _ = await _owned(tmp_path)
    second = DeltaRecreator([_followed()], _NoL3(), source, root=tmp_path, folds=_Fold(), generations=source)
    token = await advance_recording(
        source, _TABLE, [ChangedRow(ids=["r1", "1"])], owed_delta_file=_OWED, owed_kind="keys"
    )
    record = await source.change(_TABLE, str(token))
    assert record is not None
    answers = await asyncio.gather(first.confirm_owed(_TABLE, record), second.confirm_owed(_TABLE, record))
    assert set(answers) <= {"recreated", "present"}
    read = read_delta_key_rows(tmp_path / _OWED, state_column="race", table=_TABLE)
    assert read.confirmed and read.rows.column("race").to_pylist() == ["r1"]
    assert [p.name for p in (tmp_path / _TABLE).iterdir()] == [Path(_OWED).name], "no temporary file left"


async def test_an_owed_clear_past_the_log_is_written_from_its_list_entry_alone(tmp_path: Path) -> None:
    """Flips if a reader's named ask for an owed file whose record left the log is answered without writing it, when
    the durable list's entry alone says what it holds (a clear)."""
    source, _, _ = await _owned(tmp_path)
    record = read_epoch_change_body(
        epoch_change_body(_TABLE, None, reason="reset", owed_delta_file=_OWED, owed_kind="cleared"), _TABLE, "gone:7"
    )
    as_the_pool(append_delta_list_job, str(tmp_path), _TABLE, "gone", "gone:0", (delta_list_entry(1, record),))
    workers = ProcessWorkers(workers=1, name="test owed files")
    try:
        lister = DeltaRecreator([_followed()], _NoL3(), source, root=tmp_path, generations=source, workers=workers)
        assert await lister.recreate_named(_TABLE, _OWED, "gone:7") == "recreated"
    finally:
        await workers.close()
    read = read_delta_key_rows(tmp_path / _OWED, state_column="race", table=_TABLE)
    assert read.confirmed and read.prefixes.column(PREFIX_WIDTH).to_pylist() == [0]


# --- B2: the owner is told each held file it writes, whichever path wrote it -----------------------------------------


def _written_by(told: list[tuple[OwedHold, str]]) -> Callable[[OwedHold, str], None]:
    """the owner's hook: each held file written, with its record's epoch."""
    return lambda hold, epoch: told.append((hold, epoch))


def _held_file(n: int) -> str:
    return f"{_TABLE}/{n:032x}.arrow"


async def test_the_owner_is_told_each_held_file_written_by_its_fold_or_by_a_copy_s_ask(tmp_path: Path) -> None:
    """Flips if the hook that tells the owner a held file is written (the hub holds cleanup for it until the owner
    reports it) misses the file its fold handed over (``confirm_owed``), misses one a copy's ask wrote first (the fold
    never hears that one), names a wrong ``s_min``, fires twice for one file, or fires for a file the hub holds nothing
    for (a clear, a keys file with no bracket) or one already confirmed (not written)."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, database="platform")
    await source.start_log()
    told: list[tuple[OwedHold, str]] = []
    recreator = DeltaRecreator(
        [_followed()], _NoL3(), source, root=tmp_path, folds=_Fold(), generations=source, owed_written=_written_by(told)
    )
    folds_file, asked_file, unbracketed, cleared = (_held_file(n) for n in range(1, 5))
    by_fold = await advance_recording(
        source, _TABLE, [ChangedRow(ids=["r1", "1"])], owed_delta_file=folds_file, owed_kind="keys", s_min=10, s_max=20
    )
    by_ask = await advance_recording(
        source, _TABLE, [ChangedRow(ids=["r2", "2"])], owed_delta_file=asked_file, owed_kind="keys", s_min=30, s_max=40
    )
    no_bracket = await advance_recording(
        source, _TABLE, [ChangedRow(ids=["r3", "3"])], owed_delta_file=unbracketed, owed_kind="keys"
    )
    reset = await advance_recording(source, _TABLE, None, reason="reset", owed_delta_file=cleared, owed_kind="cleared")
    record = await source.change(_TABLE, str(by_fold))
    assert record is not None

    # the fold's path: it hands the record over
    assert await recreator.confirm_owed(_TABLE, record) == "recreated"
    assert told == [(OwedHold(_TABLE, 10, folds_file), str(by_fold))]
    # a copy's ask for a file the fold has not reached yet: the same hook, the same key
    assert await recreator.recreate(_TABLE, asked_file, str(by_ask)) == "recreated"
    assert told[1:] == [(OwedHold(_TABLE, 30, asked_file), str(by_ask))]
    # no hold for these: written, and nothing told
    assert await recreator.recreate(_TABLE, unbracketed, str(no_bracket)) == "recreated"
    assert await recreator.recreate(_TABLE, cleared, str(reset)) == "recreated"
    # already confirmed: not written again, so nothing told again (cleanup's reminder covers a restart here)
    assert await recreator.confirm_owed(_TABLE, record) == "present"
    assert await recreator.recreate(_TABLE, asked_file, str(by_ask)) == "present"
    assert len(told) == 2, told
    for file in (folds_file, asked_file, unbracketed, cleared):
        assert await owed_file_confirmed(tmp_path, _TABLE, file), file


async def test_an_owed_file_reads_confirmed_only_once_its_owner_wrote_it_whole(tmp_path: Path) -> None:
    """Flips if the owner's check of one held file answers confirmed for a file missing, unreadable, or of another
    table (it would report a file nobody wrote, and the hub would release a hold still needed)."""
    assert not await owed_file_confirmed(tmp_path, _TABLE, _OWED)
    (tmp_path / _TABLE).mkdir()
    (tmp_path / _OWED).write_bytes(b"not a delta file")
    assert not await owed_file_confirmed(tmp_path, _TABLE, _OWED)


# --- C: every reader waits on an owed reset, keeping what it holds, then applies it from the file ---------------------


class _Copy:
    """a derived cache taking files (a copy), recording what the registry told it, in order."""

    def __init__(self, registry: CollectionRegistry) -> None:
        self.said: list[tuple[str, Any]] = []
        registry.register_derived_cache(
            _TABLE,
            on_row=lambda message: self.said.append(("row", list(message.ids))),
            on_table_dropped=lambda: self.said.append(("dropped", None)),
            on_partition=lambda partition: self.said.append(("partition", dict(partition))),
            on_table_reset=lambda token: self.said.append(("reset", token)),
            on_file_prefixes=lambda prefixes, epoch: self.said.append(
                ("cleared", ([dict(p) for p in prefixes], epoch))
            ),
            on_keys=lambda keys, epoch: self.said.append(("keys", (keys.num_rows, epoch))),
        )


async def test_a_reader_waits_at_an_owed_reset_keeping_what_it_holds_and_applies_it_once_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a catch-up meeting a reset whose file its owner still owes drops or reloads the table, or applies a
    later write before the reset (the reset's clear would then wipe it), or does not move on by itself once the owner
    has written the file: then it must apply the clear, then the later write, in order, reading nothing else."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    source, recreator, _ = await _owned(tmp_path)
    registry = CollectionRegistry()
    copy = _Copy(registry)
    registry.follow_generation(_TABLE)
    before = await source.advance_with_change(_TABLE, [ChangedRow(ids=["r0", "0"])])
    await registry.catch_up_generation(_TABLE, before, changes=source)
    reset = await advance_recording(source, _TABLE, None, reason="reset", owed_delta_file=_OWED, owed_kind="cleared")
    after = await source.advance_with_change(_TABLE, [ChangedRow(ids=["r1", "1"])])
    copy.said.clear()

    await registry.catch_up_generation(_TABLE, after, changes=source)
    assert copy.said == [], "waiting: nothing applied past the owed reset, and the table is not dropped"
    assert registry.generation_marks.recorded(_TABLE) == before
    await registry.catch_up_generation(_TABLE, after, changes=source)
    assert copy.said == [], "still waiting while the file is not written"

    record = await source.change(_TABLE, str(reset))
    assert record is not None and await recreator.confirm_owed(_TABLE, record) == "recreated"
    await registry.catch_up_generation(_TABLE, after, changes=source)
    assert copy.said == [("cleared", ([{}], reset)), ("keys", (0, reset)), ("keys", (1, after))]
    assert registry.generation_marks.recorded(_TABLE) == after


async def test_an_owed_reset_handed_straight_to_the_registry_is_never_a_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if ``apply_epoch_change`` given an owed reset whose file is not written drops the table (the old path for
    a reset naming a file it cannot have): it applies nothing and the catch-up waits on it."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    registry = CollectionRegistry()
    copy = _Copy(registry)
    owed = read_epoch_change_body(
        epoch_change_body(_TABLE, None, reason="reset", owed_delta_file=_OWED, owed_kind="cleared"), _TABLE, "inc:3"
    )
    await registry.apply_epoch_change(owed)
    assert copy.said == []
