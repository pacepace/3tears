"""A full carries where its table's data stands, and a copy loading it never hands its floor out as that mark.

Why (cobalt dev 2026-12-16): the writer's quiet pass moves a quiet table's full to the epoch log's head by the
manifest alone (``delta_fold.quiet_round``), so the full's floor (:1050283) was no record of the table. A reports pod
cold-started from that full handed the floor out as its data mark (``CopyFollower.marks``/``current``) until its first
catch-up read the table's newest data record (:945032). A file-set pass between (02:47:10Z, demographic_analysis and
race_detail ``advanced: true``) recorded the floor as the set's position; every later cut pinned :945032, below it, and
was refused (``FullBelowSetError``): 306 refusals, the sets stuck, old files served. The contract this pins:

- the quiet pass records, beside the moved full, the table's newest data record (``FullTable.data_mark``), and a copy
  cold-started from it hands that mark out from the first moment, by ``marks()`` and by a pin (``current()``);
- a full an older writer published says none: the copy withholds the table's mark (None, as for a table with no mark)
  until its catch-up reads the table's newest, then hands out the data's, never the floor; while withheld the table
  is named so (a pin's ``HeldMarks.withheld``, ``withheld()``), and a table with no mark at all never is;
- the manifest carries the mark both ways and an entry without it encodes as before; a mark is read only for the very
  floor it was said for.

The world: one scoped table, two states each loaded once, then other tables' records move the log's head far past the
table's newest. L3 is never read.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from packages.core.tests.copy_workers_support import COPY_WORKERS, as_the_pool  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, versioned_write_id, write_delta_file  # noqa: E402
from threetears.core.collections.delta_fold import quiet_round  # noqa: E402
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.generation import GenerationMarks, HeldMarks  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullManifest,
    FullTable,
    VolumeFulls,
    current_full_manifest,
    full_table_floor,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402

_TABLE = "lsf"
_KEY = ("state", "run_id", "geo_id")
_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="run_id", column_type=BIGINT_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
_FOLLOWED = FollowedTable(name=_TABLE, key=_KEY, columns=_COLUMNS, scope=("state", "state:"), delta_files=True)
_TYPES = rail_arrow_types(_COLUMNS)
_SCHEMA = pa.schema(list(_TYPES.items()))
_NAMES = list(_SCHEMA.names)
_ROWS = 10
#: other tables' records after the table's last load: the log's head runs far past the table's newest, as on dev
#: (:945032 the data, :1050283 the head)
_OTHERS = 100


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    yield tmp_path


def _run(state: str, votes: int) -> Any:
    """a state's run 1 rows, each key once."""
    return pa.table(
        {
            "state": pa.array([state] * _ROWS, pa.string()),
            "run_id": pa.array([1] * _ROWS, pa.int64()),
            "geo_id": pa.array(range(_ROWS), pa.int64()),
            "votes": pa.array([votes] * _ROWS, pa.int64()),
        }
    ).cast(_SCHEMA)


class _Log:
    """the shared epoch log: the table's records, and other tables' records that move the head past its newest."""

    def __init__(self) -> None:
        self.head = 1
        self.newest = 0
        self.records: dict[str, EpochChange] = {}

    async def current(self, table: str) -> str:
        """the table's newest record, as ``GenerationSource.current`` reads it: never the log's head."""
        return f"inc:{self.newest}"

    def load(self, state: str, delta_file: str) -> str:
        self.head += 1
        self.newest = self.head
        token = f"inc:{self.head}"
        self.records[token] = EpochChange(
            table=_TABLE,
            token=token,
            whole_table=True,
            prefixes=[{"state": state, "run_id": "1"}],
            delta_file=delta_file,
        )
        return token

    def others(self, records: int) -> str:
        self.head += records
        return f"inc:{self.head}"

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get(token)

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        return tuple(self.records.get(token) for token in tokens)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Scopes:
    """the writer's record with no write in progress."""

    def __init__(self) -> None:
        self.version = 1
        self.epochs = {"state:VA": 1, "state:IL": 1}

    async def settled(self) -> Any:
        return SimpleNamespace(
            version=self.version, epochs=dict(self.epochs), pending=frozenset(), withheld=frozenset()
        )

    def commit(self, state: str) -> None:
        self.version += 1
        self.epochs[f"state:{state}"] = self.version


class _L3:
    """L3, never read: every statement counted."""

    def __init__(self) -> None:
        self.statements = 0

    async def answers_from_yugabyte(self) -> bool:
        return False

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        if not sql.startswith("SELECT version()"):
            self.statements += 1
        return []


class _World:
    """a reports-shaped copy cold-started from the volume: the full's parts loaded, no catch-up run yet."""

    def __init__(self, volume: Path, log: _Log, lock: _Scopes) -> None:
        self.l3 = _L3()
        self.shared = SharedCopy([_FOLLOWED])
        registry = CollectionRegistry()
        registry.follow_generation(_TABLE)
        self.follower = CopyFollower(
            registry,
            [_FOLLOWED],
            self.shared.copy,
            self.l3,
            settled=lock.settled,
            generation=log.current,
            changes=log,
            page_size=50_000,
            stamp_table="scope_epochs",
            fulls=VolumeFulls(volume, [_FOLLOWED], poll_seconds=0.01),
            drift_workers=COPY_WORKERS,
            queries=self.shared.queries,
        )

    async def __aenter__(self) -> _World:
        self.follower.register()
        await self.shared.started()
        await self.follower.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        self.follower.stop()
        await self.shared.close()

    async def pinned(self) -> dict[str, str | None]:
        """each table's mark as a pin of the copy hands it to a consumer (reports' file-set pass)."""
        async with self.follower.current() as (_, _stamp, marks):
            return dict(marks)


def _night(volume: Path, log: _Log, lock: _Scopes) -> str:
    """VA's and IL's loads, each a committed write, folded into a full at the last one: the table's newest data record.
    Blocking: setup, on a thread."""
    for state in ("VA", "IL"):
        delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
        delta.arrow(_run(state, 10), _NAMES)
        log.load(state, write_delta_file(volume, delta, versioned_write_id(lock.version + 1, state.lower())))
        lock.commit(state)
    data = f"inc:{log.newest}"
    parts = tuple(
        write_full_part(volume, _TABLE, f"state:{state}", _run(state, 10), data, key=_KEY) for state in ("VA", "IL")
    )
    publish_full_manifest(volume, term=1, tables={_TABLE: FullTable(version=data, parts=parts)})
    return data


def _quiet_moved(volume: Path, log: _Log) -> str:
    """other tables written, then the writer's quiet pass moves the table's full to the log's head by the manifest
    alone, as the writer runs it (its worker's function, the newest data record read by key as the pass reads it)."""
    head = log.others(_OTHERS)
    answer = as_the_pool(quiet_round, str(volume), 1, ("inc", 1, log.head), ((_TABLE, log.newest),), ())
    assert answer.outcome == "advanced" and answer.moved == (_TABLE,), answer
    return head


async def test_a_copy_cold_started_from_a_quiet_moved_full_hands_out_the_data_mark_never_the_head(
    _volume: Path,
) -> None:
    """Flips if a copy cold-started from a full the quiet pass moved to the log's head hands that head out as the
    table's data mark before its first catch-up (cobalt dev 2026-12-16: :1050283 handed out, the data at :945032, the
    set's position lifted to the head and 306 cuts refused), or if the quiet pass records no data mark beside the head.
    """
    log, lock = _Log(), _Scopes()
    data = await asyncio.to_thread(_night, _volume, log, lock)
    head = await asyncio.to_thread(_quiet_moved, _volume, log)
    manifest = current_full_manifest(_volume)
    assert manifest is not None
    entry = manifest.tables[_TABLE]
    assert full_table_floor(_TABLE, entry) == head, "the case: the full's floor is the log's head, no record of it"

    async with _World(_volume, log, lock) as world:
        assert world.follower.marks() == {_TABLE: data}, "the copy's first marks are the data's, never the floor"
        assert await world.pinned() == {_TABLE: data}, "a pin's first marks are the data's, never the floor"
        await world.follower.catch_up()
        assert world.follower.marks() == await world.pinned() == {_TABLE: data}
        assert world.l3.statements == 0
    assert entry.encode().get("data_mark") == {"floor": head, "data": data}, (
        "the quiet pass records where the data stands beside the head it moved to"
    )


async def test_an_older_manifest_with_no_data_mark_withholds_the_mark_until_the_newest_is_read(_volume: Path) -> None:
    """Flips if a copy cold-started from a quiet-moved full an older writer published (no data mark) hands the floor out
    as the table's data mark at any moment: the mark is withheld (None, a table with no mark yet) until its catch-up
    reads the table's newest, and is the data's from then on."""
    log, lock = _Log(), _Scopes()
    data = await asyncio.to_thread(_night, _volume, log, lock)
    head = await asyncio.to_thread(_quiet_moved, _volume, log)
    manifest = current_full_manifest(_volume)
    assert manifest is not None
    # the same full as an older writer's quiet pass published it: the manifest says nothing of the data
    older = {name: FullTable.decode(_without_data_mark(entry.encode())) for name, entry in manifest.tables.items()}
    assert "data_mark" not in older[_TABLE].encode()
    await asyncio.to_thread(publish_full_manifest, _volume, term=1, tables=older)

    async with _World(_volume, log, lock) as world:
        assert world.follower.marks() == {_TABLE: None}, "withheld until read, never the floor"
        assert await world.pinned() == {_TABLE: None}, "a pin withholds it too, never the floor"
        await world.follower.catch_up()
        assert world.follower.marks() == {_TABLE: data}, "once the newest is read, the data's mark"
        assert await world.pinned() == {_TABLE: data}
        assert head not in (world.follower.marks()[_TABLE], (await world.pinned())[_TABLE])
        assert world.l3.statements == 0


async def test_a_withheld_mark_is_named_withheld_for_the_pinned_state_until_the_newest_is_read(_volume: Path) -> None:
    """Flips if a copy cold-started from a full with no data mark does not name the table withheld, by a pin
    (``HeldMarks.withheld``) and by ``withheld()``, while its mark reads None, or still names it once the catch-up read
    the table's newest. Why (cobalt dev 2026-12-16): None alone reads as "the copy holds no change of the table", and a
    reports set pass taking it so would record its set's position without the table; it must wait instead."""
    log, lock = _Log(), _Scopes()
    await asyncio.to_thread(_night, _volume, log, lock)
    await asyncio.to_thread(_quiet_moved, _volume, log)
    manifest = current_full_manifest(_volume)
    assert manifest is not None
    older = {name: FullTable.decode(_without_data_mark(entry.encode())) for name, entry in manifest.tables.items()}
    await asyncio.to_thread(publish_full_manifest, _volume, term=1, tables=older)

    async with _World(_volume, log, lock) as world:
        async with world.follower.current() as (_, _stamp, marks):
            assert dict(marks) == {_TABLE: None}
            assert isinstance(marks, HeldMarks) and marks.withheld == frozenset({_TABLE}), "named withheld at the pin"
        assert world.follower.withheld() == frozenset({_TABLE})
        await world.follower.catch_up()
        async with world.follower.current() as (_, _stamp, marks):
            assert isinstance(marks, HeldMarks) and marks.withheld == frozenset(), "the withhold ended with the read"
        assert world.follower.withheld() == frozenset()


def test_a_table_with_no_mark_is_never_named_withheld() -> None:
    """Flips if a table with no mark at all (never sighted, or a None token in the change's marks) is named withheld:
    a consumer would wait on it for good. Only a full's floor adopted with no data mark is, until its newest is read."""
    marks = GenerationMarks()
    for table in ("unsaid", "unseen", "said"):
        marks.follow(table)
    marks.adopt_full("unsaid", "inc:50", None)
    marks.adopt_full("said", "inc:50", "inc:3")
    held = HeldMarks({"unsaid": "inc:50", "unseen": None, "said": "inc:50"}, marks)
    assert dict(held) == {"unsaid": None, "unseen": None, "said": "inc:3"}
    assert held.withheld == frozenset({"unsaid"}), "None for no mark is not withheld"
    assert marks.withheld("unsaid") and not marks.withheld("unseen") and not marks.withheld("said")
    assert not marks.withheld("not followed")
    marks.saw_newest("unsaid", "inc:3")
    assert not marks.withheld("unsaid") and HeldMarks({"unsaid": "inc:50"}, marks).withheld == frozenset()


def _without_data_mark(body: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in body.items() if key != "data_mark"}


def test_the_manifest_carries_the_data_mark_both_ways_and_an_entry_without_one_encodes_as_before() -> None:
    """Flips if the data mark is lost on a round trip, if an entry without one gains a key (an older reader's manifest
    must encode byte for byte as before), or if a manifest without it fails to load."""
    plain = FullTable(version="inc:9", folded_below=4, commit_gated=True)
    marked = FullTable(version="inc:9", folded_below=4, commit_gated=True, data_mark=("inc:9", "inc:3"))
    assert "data_mark" not in plain.encode()
    assert marked.encode() == {**plain.encode(), "data_mark": {"floor": "inc:9", "data": "inc:3"}}
    assert FullTable.decode(marked.encode()) == marked
    assert FullTable.decode(plain.encode()) == plain and FullTable.decode(plain.encode()).data_mark is None
    for manifest in (
        FullManifest(term=3, seq=2, previous=None, tables={_TABLE: marked}),
        FullManifest(term=3, seq=2, previous=None, tables={_TABLE: plain}),
    ):
        assert FullManifest.decode(manifest.encode()) == manifest
    # an older reader reads its fields by name: the manifest without the new key is what it took before
    raw = json.loads(FullManifest(term=3, seq=2, previous=None, tables={_TABLE: marked}).encode())
    raw["tables"][_TABLE].pop("data_mark")
    assert (
        json.dumps(raw, sort_keys=True).encode()
        == FullManifest(term=3, seq=2, previous=None, tables={_TABLE: plain}).encode()
    )
    # a malformed mark is none, never an error
    assert FullTable.decode({**plain.encode(), "data_mark": "inc:3"}).data_mark is None


def test_a_data_mark_is_read_only_for_the_floor_it_was_said_for() -> None:
    """Flips if a copy takes a data mark said for another floor (a fold moved the floor since), one past the floor, or
    one of another incarnation."""
    entry = FullTable(version="inc:9", data_mark=("inc:9", "inc:3"))
    assert entry.data_at("inc:9") == "inc:3"
    assert entry.data_at("inc:12") is None, "said for another floor"
    assert FullTable(version="inc:9", data_mark=("inc:9", "inc:10")).data_at("inc:9") is None, "past the floor"
    assert FullTable(version="inc:9", data_mark=("inc:9", "old:3")).data_at("inc:9") is None, "another incarnation"
    assert FullTable(version="inc:9", data_mark=("inc:9", "inc:0")).data_at("inc:9") is None, "names no record"


def test_a_fold_keeps_the_mark_for_its_floor_takes_a_record_floor_and_drops_any_other() -> None:
    """Flips if a fold's publish keeps a data mark once the full's floor moved past the floor it was said for, or says
    none where the floor is a commit of the table the round carried (the data's record itself)."""
    kept = FullTable(version="inc:20", data_mark=("inc:9", "inc:3"))
    assert kept.kept_data_mark(_TABLE, {"inc:15"}) is None, "the floor moved to a version no record names"
    held = FullTable(version="inc:9", data_mark=("inc:9", "inc:3"))
    assert held.kept_data_mark(_TABLE, {"inc:9"}) == ("inc:9", "inc:3"), "the mark said for this floor stays"
    folded = FullTable(version="inc:14")
    assert folded.kept_data_mark(_TABLE, {"inc:14"}) == ("inc:14", "inc:14"), "a commit is its own data"
    assert folded.kept_data_mark(_TABLE, ()) is None, "a floor no record of the round names says none"


def test_marks_adopted_from_a_full_hand_out_the_data_or_nothing_never_the_floor() -> None:
    """Flips if ``GenerationMarks`` hands a full's floor out as the data's mark: with the full's data mark it is the
    data's from the first moment; with none it is withheld (None) until the table's newest is read (``saw_newest``) or a
    record of it applied, and a read that names no record (":0") lets it go as marks stood before."""
    marks = GenerationMarks()
    for table in ("said", "unsaid", "applied", "empty"):
        marks.follow(table)
    marks.adopt_full("said", "inc:50", "inc:3")
    assert marks.held("said") == "inc:3" and marks.held_at("said", "inc:50") == "inc:3"
    assert marks.recorded("said") == "inc:50", "the walk still stands at the floor"

    marks.adopt_full("unsaid", "inc:50", None)
    assert marks.held("unsaid") is None and marks.held_at("unsaid", "inc:50") is None
    marks.vouch("unsaid", "inc:60")
    assert marks.held("unsaid") is None, "a quiet move learns nothing of the data"
    marks.saw_newest("unsaid", "inc:3")
    assert marks.held("unsaid") == "inc:3" and marks.held_at("unsaid", "inc:50") == "inc:3"

    marks.adopt_full("applied", "inc:50", None)
    marks.applied("applied", "inc:51")
    assert marks.held("applied") == "inc:51", "a record applied is where the data stands"

    marks.adopt_full("empty", "inc:50", None)
    marks.saw_newest("empty", "inc:0")
    assert marks.held("empty") == "inc:50", "the read ran and named no record: the mark stands as before"
