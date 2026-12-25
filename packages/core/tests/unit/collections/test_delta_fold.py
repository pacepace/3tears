"""The writer's fold (:mod:`threetears.core.collections.delta_fold`, ``docs/design-pod-delta-files.md`` decisions 8, 9, 10,
13, 15, 16 and 19): after each commit, off the serving process, each state whose deltas since its last fold reach half
its part gets a new part (old part plus deltas, merged as L3 merged them, then the table's keep rule), published in a
manifest at the writer's term; covered deltas and files no manifest in use names are deleted.
"""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import logging
import os
import re
import shutil
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest
from prometheus_client import REGISTRY

pa = pytest.importorskip("pyarrow")
pa_ipc = pytest.importorskip("pyarrow.ipc")
pc = pytest.importorskip("pyarrow.compute")
duckdb = pytest.importorskip("duckdb")

from threetears.core.collections.delta_files import (  # noqa: E402
    OWN_DELTA_SAVES,
    DeltaRetention,
    TableDelta,
    read_volume_file,
    versioned_write_id,
    write_delta_file,
)
from threetears.core.testing.delta_files import apply_delta_row, read_delta_file
from threetears.core.collections.delta_files import read_delta_file_keys  # noqa: E402
from threetears.core.collections.delta_recreate import DeltaRecreator  # noqa: E402
from threetears.core.testing.keyed_statements import bound_values
from threetears.core.collections import delta_files, delta_fold, volume_lookup  # noqa: E402
from threetears.core.testing.delta_copies import NO_COPIES, SetCopies  # noqa: E402
from threetears.core.collections.delta_copy_beats import CopyBeat, CopyBeats, CopyPositionsReader  # noqa: E402
from threetears.core.coordination.lease import KVLease  # noqa: E402
from threetears.nats.errors import KvError  # noqa: E402
from threetears.core.testing.kv import FakeNatsClient  # noqa: E402
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.delta_list import (  # noqa: E402
    DeltaListPast,
    append_delta_list_job,
    begin_delta_list_job,
    delta_list_entries,
    delta_list_head_job,
    delta_list_past,
)
from packages.core.tests.unit.collections import copy_computed  # noqa: E402
from packages.core.tests.unit.collections.copy_computed import LABEL, VOTES_STORE  # noqa: E402
from packages.core.tests.unit.collections.keys_only_files import keys_only_file  # noqa: E402
from threetears.core.collections.delta_keep import DeltaKeepRule  # noqa: E402
from threetears.core.collections.epoch_change import (  # noqa: E402
    EVERY_STATE,
    EVERY_STATE_NAMED,
    RESET_REASON,
    ChangedRow,
    EpochChange,
    EpochWalk,
    epoch_change_body,
    owed_delta_file_name,
    quiet_pass_interval,
    walk_by_count,
)
from threetears.core.collections.copy_full_wait import FullWait  # noqa: E402
from threetears.core.collections.noted_change import NotedChange  # noqa: E402
from threetears.core.tenancy import epoch_change_key  # noqa: E402
from threetears.core.collections.noted_keys import NotedKeysCursor, NotedKeysPage  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    ENUM_TYPE,
    NUMERIC_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.cache.duckdb import StagedChange  # noqa: E402
from threetears.core.collections import shared_copy  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullAbsent,
    FullManifest,
    FullPart,
    FullTable,
    STORE_LAYOUT,
    StaleTermError,
    claim_holding,
    claimed_holding,
    current_full_manifest,
    deletable_full_files,
    full_table_floor,
    VolumeFulls,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402
from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402
from threetears.core.exceptions import FilelessResetError, GenerationUnavailableError  # noqa: E402
from threetears.core.collections.generation import split_generation_token  # noqa: E402
from threetears.core.keyed import ThreadedDuckDB, read_keyed_arrow  # noqa: E402
from threetears.core.process_workers import ProcessWorkers, require_plain  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.epoch import generation as epoch_generation  # noqa: E402
from threetears.epoch import (  # noqa: E402
    EPOCH_CHANGES_BUCKET,
    EpochChangeRetention,
    EpochGenerationReader,
    EpochGenerationSource,
)

_SCOPE = ("state", "state:")


class _NewestTwoRuns(DeltaKeepRule):
    """a thinning-like rule: each race's two newest runs (monotone, as LSF's run thinning is)."""

    @classmethod
    def keep(cls, rows: Any) -> Any:
        by_race: dict[tuple[Any, Any], list[int]] = {}
        for state, race, run in zip(
            rows.column("state").to_pylist(),
            rows.column("race").to_pylist(),
            rows.column("run").to_pylist(),
            strict=True,
        ):
            by_race.setdefault((state, race), []).append(run)
        newest = {race: set(sorted(runs)[-2:]) for race, runs in by_race.items()}
        mask = [
            run in newest[(state, race)]
            for state, race, run in zip(
                rows.column("state").to_pylist(),
                rows.column("race").to_pylist(),
                rows.column("run").to_pylist(),
                strict=True,
            )
        ]
        return rows.filter(pa.array(mask, pa.bool_()))


class _NewestRun(DeltaKeepRule):
    """LSF county projections' rule: each race's newest run only."""

    @classmethod
    def keep(cls, rows: Any) -> Any:
        newest: dict[tuple[Any, Any], int] = {}
        for state, race, run in zip(
            rows.column("state").to_pylist(),
            rows.column("race").to_pylist(),
            rows.column("run").to_pylist(),
            strict=True,
        ):
            newest[(state, race)] = max(run, newest.get((state, race), run))
        mask = [
            newest[(state, race)] == run
            for state, race, run in zip(
                rows.column("state").to_pylist(),
                rows.column("race").to_pylist(),
                rows.column("run").to_pylist(),
                strict=True,
            )
        ]
        return rows.filter(pa.array(mask, pa.bool_()))


class _MarkedByWorker(DeltaKeepRule):
    """keeps every row, its ``votes`` set to the process the rule ran in."""

    @classmethod
    def keep(cls, rows: Any) -> Any:
        index = rows.column_names.index("votes")
        return rows.set_column(index, "votes", pa.array([os.getpid()] * rows.num_rows, pa.int64()))


def _votes_schema(keep: type[DeltaKeepRule] | None = None) -> TableSchema:
    return TableSchema(
        name="votes",
        primary_key=("state", "geo_id"),
        columns=[
            Column("state", STRING_TYPE),
            Column("geo_id", BIGINT_TYPE),
            Column("votes", BIGINT_TYPE, nullable=True),
            Column("note", STRING_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
        delta_keep=keep,
    )


def _runs_schema(keep: type[DeltaKeepRule]) -> TableSchema:
    return TableSchema(
        name="runs",
        primary_key=("state", "race", "run"),
        columns=[
            Column("state", STRING_TYPE),
            Column("race", STRING_TYPE),
            Column("run", BIGINT_TYPE),
            Column("votes", BIGINT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
        delta_keep=keep,
    )


class _Writer:
    """a writing load's side of the fold: saves each commit's delta file, then tells the fold, as a commit does."""

    def __init__(self, root: Path, schema: TableSchema, folds: DeltaFolds) -> None:
        self.root = root
        self.schema = schema
        self.folds = folds
        self.count = 0
        self.files: list[str] = []
        self.version = 5
        #: whether the write ``version`` names stays open after each commit (a load's write spans its commits); False
        #: tells the fold each commit ended its write (decision 53: the fold then claims the write's files covered)
        self.write_open = True

    def save(
        self,
        rows: Sequence[Mapping[str, Any]] = (),
        *,
        written: Sequence[str] | None = None,
        deletes: Sequence[Sequence[Any]] = (),
        delete_scope: Any = None,
        reset: bool = False,
    ) -> str:
        """a commit's delta file, saved before the commit; not yet told to the fold. ``reset``: the commit reset the
        table first, its file the clear (the one empty prefix) and then its rows."""
        self.count += 1
        delta = TableDelta(
            name=self.schema.name,
            types=rail_arrow_types(self.schema.columns),
            key=tuple(self.schema.pk_columns),
            scope_column=self.schema.delta_scope,
        )
        if reset:
            delta.clears_table()
        key = set(self.schema.pk_columns)
        delta.rows(
            list(rows),
            list(written) if written is not None else [c.name for c in self.schema.columns if c.name not in key],
        )
        delta.deletes(list(deletes), scope=delete_scope)
        # named by the write's version, as a write under the lease names it (decision 53)
        file = write_delta_file(self.root, delta, versioned_write_id(self.version, f"w{self.count:04d}"))
        self.files.append(file)
        return file

    def tell(self, file: str) -> None:
        """the commit landed: the fold hears its file and the generation it wrote."""
        token = f"inc:{self.files.index(file) + 1}"
        self.folds.committed(
            {self.schema.name: file},
            {self.schema.name: token},
            version=self.version,
            in_flight_from=self.version if self.write_open else None,
        )

    async def commit(self, rows: Sequence[Mapping[str, Any]] = (), **kwargs: Any) -> str:
        # the delta file (a commit's rows, 5,000 of them in several tests) is saved on a thread, off the loop the
        # stall guard watches: the test's own writing, as the writer's process does it
        file = await asyncio.to_thread(lambda: self.save(rows, **kwargs))
        self.tell(file)
        await self.folds.wait()
        return file


async def _a_full_later(
    writer: _Writer, folds: DeltaFolds, *, version: int, token: str, rows: Sequence[Mapping[str, Any]] | None = None
) -> None:
    """one later write's commit, its write ended: a new state's first delta, folded at once, so a full is published
    that, with the one before it, covers every earlier write's files (decision 54 deletes a covered file only once the
    current and the previous full both cover it)."""
    writer.version = version
    file = writer.save(rows if rows is not None else _votes(f"Z{version}", range(1), 0))
    name = writer.schema.name
    folds.committed({name: file}, {name: token}, version=version, in_flight_from=None)
    await folds.wait()


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test delta folds")
    try:
        yield made
    finally:
        await made.close()


def _first_full(root: Path, *tables: str) -> FullManifest:
    """the full the writer's rebuild publishes before its first delta: every table, no part yet."""
    return publish_full_manifest(root, term=1, tables={name: FullTable(version="inc:0") for name in tables})


def _writer(
    root: Path, schema: TableSchema, workers: ProcessWorkers, *, retention: DeltaRetention = "delete"
) -> _Writer:
    _first_full(root, schema.name)
    return _Writer(
        root,
        schema,
        DeltaFolds(
            root,
            [FoldedTable.of(schema, scope=_SCOPE)],
            retention=retention,
            workers=workers,
            copies=NO_COPIES if retention == "delete" else None,
        ),
    )


def _part(root: Path, table: str, scope: str) -> FullPart | None:
    manifest = current_full_manifest(root)
    assert manifest is not None
    return next((p for p in manifest.tables[table].parts if p.scope == scope), None)


def _part_rows(root: Path, part: FullPart) -> list[dict[str, Any]]:
    rows = read_volume_file(root / part.whole_file)
    if "_3tears_deleted" in rows.column_names:
        rows = rows.filter(pc.invert(rows.column("_3tears_deleted")))
        rows = rows.drop_columns(["_3tears_deleted", "_3tears_written"])
    return sorted(rows.to_pylist(), key=lambda row: tuple(str(v) for v in row.values()))


def _votes(state: str, geo_ids: range, votes: int, note: str = "n") -> list[dict[str, Any]]:
    return [{"state": state, "geo_id": geo_id, "votes": votes, "note": note} for geo_id in geo_ids]


async def test_a_state_folds_once_its_deltas_reach_half_its_part_and_not_before(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the half-size rule (decision 10) moves: a state folding before its deltas since its last fold reach
    half its part's size, or not folding once they do, or a state with no part waiting past its first delta."""
    writer = _writer(tmp_path, _votes_schema(), workers)
    # a part of varied rows, so it is many times the size of one small delta file
    await writer.commit(
        [{"state": "TX", "geo_id": g, "votes": g * 7919 % 100003, "note": f"note-{g * 31 % 997}"} for g in range(5000)]
    )
    part = _part(tmp_path, "votes", "state:TX")
    assert part is not None and part.rows == 5000, "a state with no part folds at its first delta"
    held = (tmp_path / part.whole_file).stat().st_size
    since = 0
    waited = 0
    for step in range(40):
        file = writer.save(_votes("TX", range(1000 + step * 8, 1008 + step * 8), 2))
        since += (tmp_path / file).stat().st_size  # one state's delta: all of its bytes are the state's
        writer.tell(file)
        await writer.folds.wait()
        now = _part(tmp_path, "votes", "state:TX")
        assert now is not None
        if since * 2 >= held:
            assert now.file != part.file and now.version == f"inc:{len(writer.files)}", f"step {step}: due, not folded"
            break
        assert now.file == part.file, f"step {step}: folded at {since} bytes of a {held}-byte part"
        waited += 1
    else:
        pytest.fail("the deltas never reached half the part")
    assert waited >= 2, "the deltas were meant to take several commits to reach half the part"
    await writer.folds.close()


async def test_a_state_a_copy_asks_for_folds_now_and_its_part_is_current_to_the_newest_change_told(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a copy's ask for some states (``fold_states``, 0.96.1) waits for the half-size rule, or leaves the part
    at its own newest change: a copy past its held cap waits for those parts at or past the newest change it heard,
    and before 0.96.1 that full never came (lsf_county_projections from 03:54:39 on, cobalt prod 2026-12-01). The state
    asked for folds at once and its part is current to the table's newest change told, another state's change pending
    included; a state not asked for keeps its part and its pending change, as decision 10 says."""
    writer = _writer(tmp_path, _votes_schema(), workers)
    writer.write_open = False
    await writer.commit(_votes("TX", range(5000), 7, "a part of many rows"))
    await writer.commit(_votes("VA", range(5000), 7, "a part of many rows"))
    tx, va = _part(tmp_path, "votes", "state:TX"), _part(tmp_path, "votes", "state:VA")
    assert tx is not None and va is not None and (tx.version, va.version) == ("inc:1", "inc:2")
    await writer.commit(_votes("TX", range(1), 99))
    await writer.commit(_votes("VA", range(1), 99))
    assert _part(tmp_path, "votes", "state:TX") == tx, "a small change is not due"

    assert writer.folds.fold_states("votes", frozenset({"state:TX"}))
    await writer.folds.wait()

    now = _part(tmp_path, "votes", "state:TX")
    assert now is not None and now.file != tx.file, "the state asked for folded at once"
    assert now.version == "inc:4", f"current to the newest change told: {now.version}"
    assert {"state": "TX", "geo_id": 0, "votes": 99, "note": "n"} in _part_rows(tmp_path, now)
    assert _part(tmp_path, "votes", "state:VA") == va, "a state not asked for keeps its part"
    assert writer.files[3] in writer.folds.unfolded, "and its change stays pending"
    await writer.folds.close()


async def _tails_open(tmp_path: Path, workers: ProcessWorkers) -> tuple[_Writer, FullPart, FullPart]:
    """a writer whose two states each hold a part and a small change since, neither due (decision 10): the full a
    copy would start from has both tails open. The two parts, as folded."""
    writer = _writer(tmp_path, _votes_schema(), workers)
    writer.write_open = False
    await writer.commit(_votes("TX", range(5000), 7, "a part of many rows"))
    await writer.commit(_votes("VA", range(5000), 7, "a part of many rows"))
    tx, va = _part(tmp_path, "votes", "state:TX"), _part(tmp_path, "votes", "state:VA")
    assert tx is not None and va is not None
    await writer.commit(_votes("TX", range(1), 99))
    await writer.commit(_votes("VA", range(1), 99))
    assert _part(tmp_path, "votes", "state:TX") == tx and _part(tmp_path, "votes", "state:VA") == va
    assert len(writer.folds.unfolded) == 2, "both small changes are open"
    return writer, tx, va


def _current_to_the_head(tmp_path: Path, writer: _Writer) -> None:
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None
    versions = {part.scope: part.version for part in manifest.tables["votes"].parts}
    head = f"inc:{len(writer.files)}"
    assert versions == {"state:TX": head, "state:VA": head}, f"a start would apply deltas: {versions}"
    assert not writer.folds.unfolded, "no delta is left open"
    for state in ("TX", "VA"):
        part = _part(tmp_path, "votes", f"state:{state}")
        assert part is not None
        assert {"state": state, "geo_id": 0, "votes": 99, "note": "n"} in _part_rows(tmp_path, part)


async def test_a_writer_letting_go_of_the_lease_folds_every_open_delta_so_a_start_applies_none(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a writer that stops writing leaves its states' tails open (decision 10's half rule): the next copy's
    start then walks and stages every open delta. Cobalt prod 2026-12-01: data updates frozen at 04:56, 21 deltas open,
    lsf_projections' parts at 10520-11106 against the head 11304, and a start staged 2,229,178 keys (343 s + 168 s)
    before its copy was current. The quiet fold at the writer's let-go leaves every part current to the head."""
    writer, _tx, _va = await _tails_open(tmp_path, workers)

    assert await writer.folds.fold_open()

    _current_to_the_head(tmp_path, writer)
    await writer.folds.close()


async def test_a_copys_ask_for_every_state_of_a_table_folds_every_state_now(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a copy's ask for every state of a table (``fold_states`` with ``EVERY_STATE``, 0.96.2) folds nothing: a
    copy past its held cap on a table whose key names no state asks for its whole full, and before 0.96.2 asked for
    nothing (cobalt prod 2026-12-01 09:23, result_snapshots_by_id; every report answered empty for over ten minutes).
    Every state's open delta folds at once and every part is current to the head, with no write begun."""
    writer, _tx, _va = await _tails_open(tmp_path, workers)

    assert writer.folds.fold_states("votes", frozenset({EVERY_STATE}))
    await writer.folds.wait()

    _current_to_the_head(tmp_path, writer)
    await writer.folds.close()


class _RoundsSeen:
    """the fold's worker processes, each fold round's answer kept with the full current once it returned (what it
    published, or the one it left); the round after :meth:`hold` held in the worker until the test lets it go."""

    def __init__(self, inner: ProcessWorkers, root: Path) -> None:
        self.inner = inner
        self.root = root
        self.rounds: list[tuple[tuple[Any, ...], FullManifest | None]] = []
        self.entered = asyncio.Event()
        self.gate: asyncio.Future[None] | None = None

    def hold(self) -> asyncio.Future[None]:
        self.entered = asyncio.Event()
        self.gate = asyncio.get_running_loop().create_future()
        return self.gate

    async def run(self, job: Any, *args: Any, inline: bool = False) -> Any:
        if job is not delta_fold.fold_round:
            return await self.inner.run(job, *args, inline=inline)
        gate, self.gate = self.gate, None
        if gate is not None:
            self.entered.set()
            await gate
        answer = await self.inner.run(job, *args, inline=inline)
        self.rounds.append((answer, current_full_manifest(self.root)))
        return answer

    async def close(self, *, wait: bool = True) -> None:
        await self.inner.close(wait=wait)


def _folded_of(answer: tuple[Any, ...], table: str) -> list[str]:
    """the states of ``table`` a round's answer says it folded: written or reused (no ask to cut a part is made here)."""
    return [scope for name, scope, how, _ in answer[4] if name == table and how in {"written", "reused"}]


def _seen_writer(tmp_path: Path, workers: ProcessWorkers, *schemas: TableSchema) -> tuple[_RoundsSeen, DeltaFolds]:
    seen = _RoundsSeen(workers, tmp_path)
    _first_full(tmp_path, *(schema.name for schema in schemas))
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(schema, scope=_SCOPE) for schema in schemas],
        retention="delete",
        workers=seen,  # type: ignore[arg-type]
        copies=NO_COPIES,
    )
    return seen, folds


async def test_an_ask_the_running_round_answers_is_not_folded_again_but_one_past_the_full_is(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a copy's ask (``fold_states`` with its wait's bar ``at``) that a published full already answers is
    folded again, or if one the full does not answer is left out. Run 15 (2026-12-07): the copy asks at every look until
    it has reloaded; its last ask for lsf_projections' 51 states was posted 0.1 s before the round that folded them for
    it ended, and the next round rewrote all 51 again (473 s of its 686 s) for no one. Here the round folding TX and VA
    for an ask is held while the same ask comes again, its bar one that round covers, and a small TX change (not due)
    is told: the next round folds no state of votes and writes no part of it. Then an ask past the full folds TX."""
    seen, folds = _seen_writer(tmp_path, workers, _votes_schema())
    writer = _Writer(tmp_path, _votes_schema(), folds)
    writer.write_open = False
    await writer.commit(_votes("TX", range(5000), 7, "a part of many rows"))  # inc:1
    await writer.commit(_votes("VA", range(5000), 7, "a part of many rows"))  # inc:2
    writer.tell(writer.save(_votes("TX", range(1), 99)))  # inc:3, not due
    writer.tell(writer.save(_votes("VA", range(1), 99)))  # inc:4, not due
    await folds.wait()
    gate = seen.hold()
    assert folds.fold_states("votes", frozenset({"state:TX", "state:VA"}), at="inc:3")
    await asyncio.wait_for(seen.entered.wait(), 10.0)
    # while that round runs: the copy asks again, its bar the same, and a small TX change is told
    assert folds.fold_states("votes", frozenset({"state:TX", "state:VA"}), at="inc:3")
    writer.tell(writer.save(_votes("TX", range(1, 2), 98)))  # inc:5, not due
    asked = len(seen.rounds)
    gate.set_result(None)
    await folds.wait()

    answered, full = seen.rounds[asked]
    assert sorted(_folded_of(answered, "votes")) == ["state:TX", "state:VA"], "the held round folded the ask"
    assert full is not None
    parts = {part.scope: part for part in full.tables["votes"].parts}
    assert {scope: part.version for scope, part in parts.items()} == {"state:TX": "inc:4", "state:VA": "inc:4"}
    after = seen.rounds[asked + 1 :]
    assert after, "the told change ran a round after it"
    assert not [_folded_of(answer, "votes") for answer, _ in after if _folded_of(answer, "votes")], (
        "an ask the published full answers is folded again"
    )
    assert _part(tmp_path, "votes", "state:TX") == parts["state:TX"], "no new part of TX"
    assert _part(tmp_path, "votes", "state:VA") == parts["state:VA"], "no new part of VA"
    assert writer.files[4] in folds.unfolded, "the change not due stays pending"

    # an ask whose bar the full does not meet (TX at inc:4, asked at inc:5) is folded, its part current to it
    assert folds.fold_states("votes", frozenset({"state:TX"}), at="inc:5")
    await folds.wait()
    tx = _part(tmp_path, "votes", "state:TX")
    assert tx is not None and tx != parts["state:TX"] and tx.version == "inc:5", tx
    assert {"state": "TX", "geo_id": 1, "votes": 98, "note": "n"} in _part_rows(tmp_path, tx)
    await folds.close()


async def test_an_ask_at_the_full_s_own_version_folds_when_a_newer_change_is_told_and_not_when_none_is(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a round leaves out an ask whose bar is the part's own version while a newer change of the table is told
    (a copy whose wait is not inclusive, a slice stage past its bound, needs a full past its bar, and only that fold
    moves the part there), or folds or moves one when nothing of the table is newer (the fold would leave the part
    where it is). A guard of the rule's edge (0.96.6): "at or past" alone would leave the first copy waiting."""
    seen, folds = _seen_writer(tmp_path, workers, _votes_schema())
    writer = _Writer(tmp_path, _votes_schema(), folds)
    writer.write_open = False
    await writer.commit(_votes("TX", range(5000), 7, "a part of many rows"))  # inc:1
    await writer.commit(_votes("VA", range(5000), 7, "a part of many rows"))  # inc:2
    va = _part(tmp_path, "votes", "state:VA")
    assert va is not None and va.version == "inc:2"

    rounds = len(seen.rounds)
    assert folds.fold_states("votes", frozenset({"state:VA"}), at="inc:2")
    await folds.wait()
    assert len(seen.rounds) > rounds and not any(_folded_of(answer, "votes") for answer, _ in seen.rounds[rounds:])
    assert _part(tmp_path, "votes", "state:VA") == va, "met, nothing of the table newer: nothing folded or moved"

    writer.tell(writer.save(_votes("VA", range(1), 99)))  # inc:3, not due
    assert folds.fold_states("votes", frozenset({"state:VA"}), at="inc:2")
    await folds.wait()
    now = _part(tmp_path, "votes", "state:VA")
    assert now is not None and now.version == "inc:3", f"folded past the bar: {now}"
    await folds.close()


async def test_asked_states_fold_and_publish_in_a_round_of_their_own_before_the_due_states(
    tmp_path: Path, workers: ProcessWorkers, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a copy's ask waits for other tables' due states: asked states fold in a round of their own, published,
    then the ordinary round folds what is due (0.96.6). Run 15 (2026-12-07): lsf_feed_why_sources asked at 03:11:34,
    its 45 states were folded by 03:19:58, but the one round also folded lsf_projections' 51 states and published at
    03:28:22. Here votes' TX is due (a change as big as its part) and a copy asks for tallies' TX in the same breath:
    a full holding tallies' TX current is published before any state of votes is folded; then votes' TX folds, and
    every round's bookkeeping (files left, the log line of each fold) holds across the two."""
    seen, folds = _seen_writer(tmp_path, workers, _votes_schema(), _tallies_schema())
    votes, tallies = _Writer(tmp_path, _votes_schema(), folds), _Writer(tmp_path, _tallies_schema(), folds)
    votes.write_open = tallies.write_open = False
    await tallies.commit(_votes("TX", range(5000), 7, "a part of many rows"))  # tallies inc:1
    await tallies.commit(_votes("TX", range(1), 99))  # tallies inc:2, not due
    await votes.commit(_votes("TX", range(5000), 7, "a part of many rows"))  # votes inc:1
    held = _part(tmp_path, "votes", "state:TX")
    assert held is not None and _part(tmp_path, "tallies", "state:TX") is not None
    assert len(folds.unfolded) == 1, "tallies' small change is open"
    rounds = len(seen.rounds)

    with caplog.at_level(logging.INFO, logger=delta_fold.__name__):
        votes.tell(votes.save(_votes("TX", range(5000), 8, "every row again")))  # votes inc:2, due
        assert folds.fold_states("tallies", frozenset({"state:TX"}), at="inc:2")
        await folds.wait()

    after = seen.rounds[rounds:]
    tallied = next(i for i, (answer, _) in enumerate(after) if _folded_of(answer, "tallies"))
    voted = next(i for i, (answer, _) in enumerate(after) if _folded_of(answer, "votes"))
    assert tallied < voted, f"tallies' asked state waited for votes' due one: rounds {tallied} and {voted}"
    answer, full = after[tallied]
    assert answer[3] == "folded" and full is not None and full.name == answer[7], "the asked round published"
    asked = {part.scope: part for part in full.tables["tallies"].parts}
    assert asked["state:TX"].version == "inc:2", "the full holds the asked state current"
    assert next(p for p in full.tables["votes"].parts if p.scope == "state:TX") == held, "votes' TX not folded in it"
    assert votes.files[1] in full.tables["votes"].open, "votes' due change is listed open in the asked full"
    now = _part(tmp_path, "votes", "state:TX")
    assert now is not None and now.version == "inc:2" and now.file != held.file, "then votes' due state folded"
    assert not folds.unfolded, "nothing left open after the two rounds"
    folded_lines = [
        (getattr(record, "extra_data", {}) or {}).get("asked_round")
        for record in caplog.records
        if record.getMessage() == "delta files folded into a new full"
    ]
    assert folded_lines == [True, False], f"one line a round that folded, the asked one first: {folded_lines}"
    await folds.close()


def _unfolded(metric: str, table: str = "votes") -> float | None:
    return REGISTRY.get_sample_value(f"delta_fold_unfolded_{metric}", {"table": table})


def _volume_bytes(table: str = "votes") -> float | None:
    return REGISTRY.get_sample_value("delta_files_volume_bytes", {"table": table})


def _full_size(root: Path, table: str = "votes") -> int:
    """the bytes of the current full's parts of ``table``, stat'd by the test."""
    manifest = current_full_manifest(root)
    assert manifest is not None
    return sum((root / part.whole_file).stat().st_size for part in manifest.tables[table].parts)


def _rounds_timed(outcome: str) -> float:
    return REGISTRY.get_sample_value("delta_fold_round_seconds_count", {"outcome": outcome}) or 0.0


async def test_each_round_s_seconds_and_the_volume_s_bytes_per_table_are_recorded(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a fold round's seconds stop being observed by its outcome (``delta_fold_round_seconds``), or the
    volume's bytes per table (``delta_files_volume_bytes``) stop reading the current full's parts plus the deltas the
    fold holds unfolded, from the sizes its worker measured: after a fold and after a commit not yet due (a rebuild's and
    a recovery's are pinned in their own tests)."""
    writer = _writer(tmp_path, _votes_schema(), workers)
    folded = _rounds_timed("folded")
    await writer.commit([{"state": "TX", "geo_id": g, "votes": g, "note": f"n{g}"} for g in range(3000)])
    assert _rounds_timed("folded") == folded + 1
    assert _volume_bytes() == _full_size(tmp_path), "a fold leaves only the full on the volume"
    nothing = _rounds_timed("nothing_due")
    file = writer.save(_votes("TX", range(5000, 5002), 2))
    writer.tell(file)
    await writer.folds.wait()
    assert _rounds_timed("nothing_due") == nothing + 1
    size = (tmp_path / file).stat().st_size
    assert _unfolded("bytes") == size
    assert _volume_bytes() == _full_size(tmp_path) + size, "the full plus the delta not yet folded"
    await writer.folds.close()


async def test_the_unfolded_gauges_rise_with_each_commit_and_fall_to_zero_once_folded(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the writer stops saying, per table, how many delta files and bytes its fold holds unfolded (gap 3:
    a fold that falls behind, or a state never due, shows here before a copy's start grows slow): the gauges must
    rise with each commit the fold keeps, by exactly the bytes it measured, and read zero once every one is folded."""
    writer = _writer(tmp_path, _votes_schema(), workers)
    await writer.commit(
        [{"state": "TX", "geo_id": g, "votes": g * 7919 % 100003, "note": f"note-{g * 31 % 997}"} for g in range(5000)]
    )
    assert _unfolded("files") == 0 and _unfolded("bytes") == 0, "a state with no part folds at once"
    part = _part(tmp_path, "votes", "state:TX")
    assert part is not None
    held = (tmp_path / part.whole_file).stat().st_size
    since = 0
    for step in range(40):
        file = writer.save(_votes("TX", range(1000 + step * 8, 1008 + step * 8), 2))
        size = (tmp_path / file).stat().st_size
        writer.tell(file)
        await writer.folds.wait()
        if (since + size) * 2 >= held:
            break
        since += size
        assert _unfolded("files") == step + 1
        assert _unfolded("bytes") == since
    else:
        pytest.fail("the deltas never reached half the part")
    assert step >= 2, "the deltas were meant to take several commits to reach half the part"
    assert _unfolded("files") == 0 and _unfolded("bytes") == 0, "every delta folded"
    await writer.folds.close()


async def test_the_folded_part_is_every_delta_applied_to_the_old_part(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if the fold stops merging as L3 merged (decisions 9 and 19): a column a write left out losing its value, a
    delete marker leaving its row, a delta applied out of order, or one state's rows reaching another's part."""
    writer = _writer(tmp_path, _votes_schema(), workers)
    await writer.commit(_votes("TX", range(1, 4), 10, note="kept") + _votes("GA", range(1, 3), 7))
    old = _part(tmp_path, "votes", "state:TX")
    assert old is not None
    # three commits heard at once: one round folds them together, in commit order
    files = [
        writer.save([{"state": "TX", "geo_id": 1, "votes": 11}], written=["votes"]),
        writer.save(deletes=[("TX", 2)]),
        writer.save(
            [{"state": "TX", "geo_id": 9, "votes": 90, "note": "new"}, {"state": "TX", "geo_id": 1, "votes": 12}],
            written=["votes", "note"],
        ),
    ]
    expected = {(row["state"], row["geo_id"]): row for row in _part_rows(tmp_path, old)}
    changes = [change for file in files for change in read_delta_file(tmp_path / file).changes]
    for file in files:
        writer.tell(file)
    await writer.folds.wait()
    new = _part(tmp_path, "votes", "state:TX")
    assert new is not None and new.file != old.file and new.version == "inc:4"
    for change in changes:
        key = (change.row["state"], change.row["geo_id"])
        after = apply_delta_row(expected.get(key), change)
        if after is None:
            expected.pop(key, None)
        else:
            expected[key] = after
    rows = _part_rows(tmp_path, new)
    assert rows == sorted(expected.values(), key=lambda row: tuple(str(v) for v in row.values()))
    by_key = {row["geo_id"]: row for row in rows}
    assert by_key[1] == {"state": "TX", "geo_id": 1, "votes": 12, "note": None}, "the last write set note (to null)"
    assert 2 not in by_key, "the delete marker deleted its row"
    assert by_key[3]["note"] == "kept" and by_key[9]["note"] == "new"
    assert {row["state"] for row in rows} == {"TX"}
    ga = _part(tmp_path, "votes", "state:GA")
    assert ga is not None and [row["geo_id"] for row in _part_rows(tmp_path, ga)] == [1, 2]
    await writer.folds.close()


async def test_a_folded_part_is_written_uncompressed_each_key_once_in_key_order(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the writer's fold writes a part out of key order (it leaves the rows it kept, then the keys it merged:
    found so on 94b42fefc, the merged keys after the kept ones), names a key twice, says nothing of its order, or
    writes it compressed: a copy loads a full's part as it is, checking that order, never sorting it (0.96.2)."""
    writer = _writer(tmp_path, _votes_schema(), workers)
    await writer.commit(_votes("TX", range(1, 6), 10) + _votes("GA", range(1, 3), 7))
    files = [
        writer.save([{"state": "TX", "geo_id": 0, "votes": 1}, {"state": "TX", "geo_id": 4, "votes": 44}]),
        writer.save(deletes=[("TX", 2)]),
    ]
    for file in files:
        writer.tell(file)
    await writer.folds.wait()
    part = _part(tmp_path, "votes", "state:TX")
    assert part is not None and part.version == "inc:3"
    before = pa.total_allocated_bytes()
    rows = read_volume_file(tmp_path / part.whole_file)
    allocated = pa.total_allocated_bytes() - before
    assert rows.column("geo_id").to_pylist() == [0, 1, 3, 4, 5], "each key once, in key order"
    assert (rows.schema.metadata or {}).get(b"threetears.full.ordered") == b'["state", "geo_id"]'
    assert allocated == 0, f"reading the part allocated {allocated} bytes: it is written compressed"
    await writer.folds.close()


async def test_a_folded_part_after_a_prefix_replace_holds_what_the_copy_holds(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the fold keeps a row a cleared prefix took out of L3 (and out of every copy), drops one the load put
    back, takes a row of another state out, or never folds a delete that names a prefix and no row (decision 23): a
    load that replaced TX's rows deletes them first in a file naming the prefix, then loads the export's rows; a gone
    run of GA is a key-prefix delete alone. The part is what L3, and a copy applying the same files, hold."""
    writer = _writer(tmp_path, _votes_schema(), workers)
    await writer.commit(
        _votes("TX", range(1, 6), 10, note="old") + _votes("GA", range(1, 3), 7) + _votes("NC", range(1, 2), 1)
    )
    types = rail_arrow_types(writer.schema.columns)

    def cleared(prefix: dict[str, Any]) -> str:
        writer.count += 1
        delta = TableDelta(name=writer.schema.name, types=types, key=tuple(writer.schema.pk_columns))
        delta.clears([prefix])
        file = write_delta_file(tmp_path, delta, f"w{writer.count:04d}")
        writer.files.append(file)
        return file

    files = [
        cleared({"state": "TX"}),
        # the load's rows: a COPY inserts, setting no column of a row held
        writer.save(_votes("TX", range(2, 3), 20, note="again") + _votes("TX", range(8, 9), 80), written=[]),
        cleared({"state": "GA"}),
    ]
    for file in files:
        writer.tell(file)
    await writer.folds.wait()
    tx = _part(tmp_path, "votes", "state:TX")
    assert tx is not None and tx.version == "inc:3", "TX's last share is the load's"
    assert _part_rows(tmp_path, tx) == [
        {"state": "TX", "geo_id": 2, "votes": 20, "note": "again"},
        {"state": "TX", "geo_id": 8, "votes": 80, "note": "n"},
    ]
    ga = _part(tmp_path, "votes", "state:GA")
    assert ga is not None and _part_rows(tmp_path, ga) == [], "the delete of GA's prefix folded"
    nc = _part(tmp_path, "votes", "state:NC")
    assert nc is not None and [row["geo_id"] for row in _part_rows(tmp_path, nc)] == [1]
    await writer.folds.close()


async def test_a_left_out_column_keeps_its_value_across_a_fold(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if a write that set only some columns overwrites the others with the file's nulls (decision 19)."""
    writer = _writer(tmp_path, _votes_schema(), workers)
    await writer.commit(_votes("TX", range(1, 3), 10, note="kept"))
    await writer.commit(
        [{"state": "TX", "geo_id": 1, "votes": 99}, {"state": "TX", "geo_id": 2, "votes": 98}], written=["votes"]
    )
    part = _part(tmp_path, "votes", "state:TX")
    assert part is not None and part.version == "inc:2"
    assert [(row["votes"], row["note"]) for row in _part_rows(tmp_path, part)] == [(99, "kept"), (98, "kept")]
    await writer.folds.close()


async def test_a_folded_part_is_written_as_a_copys_store_holds_the_state(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the fold writes a state's part without naming the copy's part it is (``volume_fulls.STORE_LAYOUT``):
    every copy then converts it at every start instead of taking its bytes as the part (Pace, 2026-12-02)."""
    writer = _writer(tmp_path, _votes_schema(), workers)
    await writer.commit(_votes("TX", range(1, 4), 10))
    await writer.commit(_votes("TX", range(3, 6), 20))  # two deltas folded: a part file of the fold's own
    part = _part(tmp_path, "votes", "state:TX")
    assert part is not None and part.whole_file.startswith(".fulls/parts/"), part
    assert (part.layout, part.part) == (STORE_LAYOUT, "TX")
    await writer.folds.close()


async def test_the_keep_rule_at_each_fold_keeps_what_it_keeps_of_every_row(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the fold stops applying the table's keep rule (decision 13), or applies it so that the full differs
    from the rule over every row the deltas folded so far wrote: the rows a copy keeping by the same rule holds."""
    schema = _runs_schema(_NewestTwoRuns)
    writer = _writer(tmp_path, schema, workers)
    written: list[list[dict[str, Any]]] = []
    folds_seen = set()
    for run in range(1, 13):
        rows = [{"state": "TX", "race": race, "run": run, "votes": run * 10 + i} for i, race in enumerate("abc")]
        if run % 3:
            rows = rows[: run % 3]
        written.append(rows)
        await writer.commit(rows)
        part = _part(tmp_path, "runs", "state:TX")
        assert part is not None
        folds_seen.add(part.file)
        through = int(part.version.split(":")[1])
        every = pa.Table.from_pylist([row for rows_ in written[:through] for row in rows_])
        kept = _NewestTwoRuns.keep(every).to_pylist()
        assert _part_rows(tmp_path, part) == sorted(kept, key=lambda row: tuple(str(v) for v in row.values()))
    assert len(folds_seen) >= 3, "the test must cross several folds"
    await writer.folds.close()


async def test_a_delta_that_replaces_its_part_whole_is_named_as_the_part(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if decision 16 goes: a delta holding only its state that the keep rule makes the whole part copied to a
    new part file instead of named; or a delta named as a part deleted as covered while a manifest in use names it."""
    writer = _writer(tmp_path, _runs_schema(_NewestRun), workers)
    writer.write_open = False  # each run its own write, ended at its commit (decision 53 covers it then)
    parts_dir = tmp_path / ".fulls" / "parts" / "runs"
    named: list[str] = []
    for run in (1, 2, 3):
        writer.version = 5 + run
        file = await writer.commit([{"state": "TX", "race": race, "run": run, "votes": run} for race in "abc"])
        part = _part(tmp_path, "runs", "state:TX")
        assert part is not None and part.file == file and part.rows == 3, f"run {run}: the delta is the part"
        assert not parts_dir.exists() or not any(parts_dir.iterdir()), "no row was copied to a part file"
        named.append(file)
    # the current manifest names run 3's, the previous run 2's: both kept; run 1's is named by neither and goes
    assert (tmp_path / named[2]).exists() and (tmp_path / named[1]).exists()
    assert not (tmp_path / named[0]).exists()
    await writer.folds.close()


class _Applied(logging.Handler):
    """the copy's apply logs (``copy applied a change``): what each says of the parts it put in key order."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.resorted: list[int] = []

    def emit(self, record: logging.LogRecord) -> None:
        data = getattr(record, "extra_data", None) or {}
        if record.getMessage() == "copy applied a change":
            self.resorted.append(int(data["parts_resorted"]))


async def test_a_delta_named_as_a_part_loads_in_a_copy_as_it_is_never_resorted(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a delta the fold names as its state's part (decision 16) is written compressed or out of key order, or
    without saying so: a copy loading the full then decodes it and sorts it at every start (``parts_resorted``), the one
    part of a full not loaded as it is (0.96.2, Pace 2026-12-01). Written out of key order here, as a load's files are."""
    schema = _runs_schema(_NewestRun)
    writer = _writer(tmp_path, schema, workers)
    writer.write_open = False
    for run in (1, 2):
        writer.version = 5 + run
        file = await writer.commit([{"state": "TX", "race": race, "run": run, "votes": run} for race in "cab"])
    part = _part(tmp_path, "runs", "state:TX")
    assert part is not None and part.file == file, "the delta is the part"
    held = read_volume_file(tmp_path / part.file)
    assert held.schema.metadata[b"threetears.full.ordered"] == b'["state", "race", "run"]'
    await writer.folds.close()
    followed = FollowedTable(
        name="runs", key=("state", "race", "run"), columns=tuple(schema.columns), scope=_SCOPE, delta_files=True
    )
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None
    applied = _Applied()
    logger = logging.getLogger(shared_copy.__name__)
    level = logger.level
    logger.addHandler(applied)
    logger.setLevel(logging.INFO)
    shared = await SharedCopy([followed]).started()
    try:
        copy = shared.copy

        async def apply_each(change: StagedChange) -> None:
            await copy.apply_staged([change])

        staged = await VolumeFulls(tmp_path, [followed]).stage(copy, manifest=manifest, apply_each=apply_each)
        assert not isinstance(staged, FullAbsent)
        rows = await asyncio.to_thread(shared.rows, "runs", ["state", "race", "run", "votes"])
    finally:
        await shared.close()
        logger.removeHandler(applied)
        logger.setLevel(level)
    assert rows == [("TX", race, 2, 2) for race in "abc"]
    assert applied.resorted and all(count == 0 for count in applied.resorted), applied.resorted


async def test_a_delta_of_two_states_is_never_named_as_a_part(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if a delta holding another state's rows is named as a state's part: the part would load them."""
    writer = _writer(tmp_path, _runs_schema(_NewestRun), workers)
    await writer.commit([{"state": state, "race": "a", "run": 1, "votes": 1} for state in ("TX", "GA")])
    for state in ("TX", "GA"):
        part = _part(tmp_path, "runs", f"state:{state}")
        assert part is not None and part.whole_file.startswith(".fulls/parts/runs/") and part.rows == 1
    await writer.folds.close()


async def test_covered_deltas_and_unnamed_files_are_deleted_and_the_previous_full_kept(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the fold deletes a delta a state has not folded past, a part the current or previous manifest names,
    or leaves covered deltas, older parts, older manifests or orphans on the volume."""
    writer = _writer(tmp_path, _votes_schema(), workers)
    writer.write_open = False  # each commit ends its write: covered by name at once (decision 53)
    await writer.commit(_votes("GA", range(2000), 1))
    ga = _part(tmp_path, "votes", "state:GA")
    assert ga is not None
    # one delta holding both states: TX (no part) folds, GA (a large part) does not, so the delta stays
    shared = await writer.commit(_votes("TX", range(3), 1) + _votes("GA", range(3), 2))
    tx1 = _part(tmp_path, "votes", "state:TX")
    assert tx1 is not None and _part(tmp_path, "votes", "state:GA") == ga
    assert (tmp_path / shared).exists(), "GA has not folded past it"
    # an orphan: saved by this process for a commit that did not land; and a file another process saved, which this
    # one never named (stamped long ago by the volume: no clock compare may take it)
    orphan = writer.save(_votes("TX", range(5), 5))
    writer.files.remove(orphan)
    OWN_DELTA_SAVES.settled([orphan], landed=False)
    older = writer.save(_votes("TX", range(5), 6))
    writer.files.remove(older)
    os.utime(tmp_path / older, (time.time() - 3600, time.time() - 3600))
    # two of TX's three rows: the delta is not the whole part, so a new part file is written
    first = await writer.commit(_votes("TX", range(2), 3))
    tx2 = _part(tmp_path, "votes", "state:TX")
    assert tx2 is not None and tx2.file != tx1.file
    assert not (tmp_path / first).exists(), "a delta the full covers is deleted"
    assert (tmp_path / shared).exists(), "GA still holds it"
    assert (tmp_path / tx1.whole_file).exists(), "the previous manifest's part is kept"
    assert not (tmp_path / orphan).exists(), "this process's orphan is swept"
    assert orphan not in OWN_DELTA_SAVES.orphans, "and forgotten"
    assert (tmp_path / older).exists(), "a file this process never saved is left"
    await writer.commit(_votes("TX", range(3), 4))
    tx3 = _part(tmp_path, "votes", "state:TX")
    assert tx3 is not None
    assert not (tmp_path / tx1.whole_file).exists(), "a part neither the current nor the previous manifest names goes"
    assert (
        (tmp_path / tx2.whole_file).exists()
        and (tmp_path / tx3.whole_file).exists()
        and (tmp_path / ga.whole_file).exists()
    )
    manifests = sorted(p.name for p in (tmp_path / ".fulls" / "manifests").iterdir())
    current = current_full_manifest(tmp_path)
    assert current is not None and current.previous is not None
    assert manifests == sorted([current.previous, current.name])
    # GA folds once its deltas reach half its part: the shared delta is then covered and goes
    await writer.commit(_votes("GA", range(3000, 5000), 9))
    assert _part(tmp_path, "votes", "state:GA") != ga
    # the previous full lists it open (GA had not folded it): deleted once a later full covers it too (decision 54)
    assert (tmp_path / shared).exists()
    await _a_full_later(writer, writer.folds, version=5, token=f"inc:{len(writer.files) + 1}")
    assert not (tmp_path / shared).exists()
    await writer.folds.close()


async def _one_write_each(writer: _Writer, count: int) -> list[str]:
    """``count`` writes, each one commit ended at once (decision 53 covers it by name), each of two new states so its
    file is folded into written parts, never named as one (decision 16): each publishes a full."""
    files: list[str] = []
    for _ in range(count):
        writer.version += 1
        files.append(
            await writer.commit(_votes(f"S{writer.version}", range(2), 1) + _votes(f"Q{writer.version}", range(2), 1))
        )
    return files


def _deleting(root: Path, workers: ProcessWorkers, copies: SetCopies) -> _Writer:
    _first_full(root, "votes")
    writer = _Writer(
        root,
        _votes_schema(),
        DeltaFolds(
            root, [FoldedTable.of(_votes_schema(), scope=_SCOPE)], retention="delete", workers=workers, copies=copies
        ),
    )
    writer.write_open = False
    return writer


async def test_a_live_copy_behind_keeps_exactly_the_files_it_has_not_applied(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a fold that deletes (decision 54) deletes a covered delta file a live copy has not applied yet (its
    beat behind the file's epoch), keeps one every copy is past, deletes one only the current full covers (a copy may
    still be loading the previous), or reads the copies' beats once a round instead of right before each delete."""
    copies = SetCopies({"a": {"votes": "inc:2"}, "b": {"votes": "inc:9"}})
    writer = _deleting(tmp_path, workers, copies)
    files = await _one_write_each(writer, 5)
    # files 1-2: copy a is past them; 3-4: covered by both fulls, a behind; 5: only the current full covers it
    assert [(tmp_path / file).exists() for file in files] == [False, False, True, True, True]
    deleted = 2
    assert copies.reads >= deleted + 2, "read again before each delete and each kept file's look"
    copies.set({"a": {"votes": "inc:5"}, "b": {"votes": "inc:9"}})
    later = await _one_write_each(writer, 1)
    assert [(tmp_path / file).exists() for file in files + later] == [False, False, False, False, False, True]
    await writer.folds.close()


async def test_a_starting_copy_or_an_unreadable_beat_keeps_every_file_until_it_is_known(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a fold that deletes takes any covered file while a copy is starting (registered, its position not yet
    known), while a beat cannot be read (or the read fails), or while a beat lacks the table or is of another
    incarnation: when in doubt, keep (decision 54's first rule)."""
    copies = SetCopies({"a": {"votes": "inc:99"}, "b": None})
    writer = _deleting(tmp_path, workers, copies)
    files = await _one_write_each(writer, 3)
    assert all((tmp_path / file).exists() for file in files), "a copy starting keeps every file"
    refusals: tuple[Literal["unreadable", "read_failed"], ...] = ("unreadable", "read_failed")
    for refusal in refusals:
        copies.refuse(refusal)
        files += await _one_write_each(writer, 1)
        assert all((tmp_path / file).exists() for file in files), f"{refusal}: every file kept"
    for beats in ({"a": {"votes": "inc:99"}, "b": {"runs": "inc:99"}}, {"a": {"votes": "other:99"}}):
        copies.set(beats)
        files += await _one_write_each(writer, 1)
        assert all((tmp_path / file).exists() for file in files), f"{beats}: every file kept"
    copies.set({"a": {"votes": "inc:99"}, "b": {"votes": "inc:99"}})
    files += await _one_write_each(writer, 1)
    assert [(tmp_path / file).exists() for file in files] == [False] * (len(files) - 1) + [True], (
        "known positions past every file: all but the newest (only the current full covers it) go"
    )
    await writer.folds.close()


async def test_removing_a_gone_copy_s_beat_lets_its_files_go_and_only_the_recovery_removes_it(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a copy's beat is not what holds files back (a copy registers starting, then beats its marks), if a
    reader removes a beat by its age (only the recovery lease's holder does, at the writers' stale time, deleting at
    the revision read), or if a gone copy's removed beat still holds files."""
    now = [1_000_000.0]
    nats = FakeNatsClient()
    lagging = CopyBeats(KVLease(nats, pod_id="reports"), copy_id="a", clock=lambda: now[0])
    other = CopyBeats(KVLease(nats, pod_id="reports"), copy_id="b", clock=lambda: now[0])
    reader = CopyBeats(KVLease(nats, pod_id="reports"), clock=lambda: now[0])
    await lagging.register()
    assert (await reader.positions()).judge("votes", "inc:1") == "starting"
    await lagging.beat({"votes": "inc:1"})
    await other.beat({"votes": "inc:99"})
    writer = _deleting(tmp_path, workers, reader)  # type: ignore[arg-type]
    files = await _one_write_each(writer, 3)
    assert [(tmp_path / file).exists() for file in files] == [False, True, True], "copy a holds what it has not applied"
    now[0] += 20
    assert await other.recover_pass() == (), "within the stale time a beat is kept, however old"
    now[0] += 20
    await other.beat({"votes": "inc:99"})
    assert await other.recover_pass() == ("a",), "the recovery removes a beat the writers' stale time old"
    files += await _one_write_each(writer, 1)
    assert [(tmp_path / file).exists() for file in files] == [False, False, False, True]
    await other.stop()
    assert [beat.copy for beat in (await reader.positions()).beats] == [], "a clean stop deletes the copy's beat"
    await writer.folds.close()


class _UnreadableBucket:
    """a leases bucket whose every listing fails as a KV read does (the client's ``KvError``)."""

    async def list_keys(self, *, prefix: str = "") -> list[str]:
        raise KvError(f"KV list_keys failed: prefix={prefix}")


class _UnreadableLease(KVLease):
    """a lease factory over :class:`_UnreadableBucket`."""

    async def bucket(self) -> Any:
        return _UnreadableBucket()


async def test_a_failed_read_of_the_beats_refuses_every_delete_and_is_counted_as_an_l2_failure() -> None:
    """Flips if a beats read the KV refuses is swallowed by a log line alone (epoch discipline's l2-swallow: it goes
    through degrade_l2, counted on threetears_l2_degraded_total) or answers anything but a refusal: a read that fails
    deletes nothing that round (decision 54's first rule)."""

    def degraded() -> float:
        labels = {"table": "delta-copies", "op": "read_beats", "reason": "transport"}
        return REGISTRY.get_sample_value("threetears_l2_degraded_total", labels) or 0.0

    before = degraded()
    positions = await CopyBeats(_UnreadableLease(FakeNatsClient(), pod_id="reports")).positions()
    assert positions.refused == "read_failed"
    assert positions.judge("votes", "inc:1") != "delete"
    assert degraded() == before + 1


def test_a_fold_that_deletes_refuses_to_start_without_the_copies_positions(tmp_path: Path) -> None:
    """Flips if a fold that deletes (decision 54) can be made with no way to know where the copies are: it would delete
    files a lagging copy needs. The refusal says how to fix it."""
    with pytest.raises(ValueError, match="copies=CopyBeats"):
        DeltaFolds(tmp_path, [FoldedTable.of(_votes_schema(), scope=_SCOPE)], retention="delete")


async def test_a_fold_that_keeps_deletes_no_delta_file_and_still_drops_the_fulls_old_files(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a fold that keeps its delta files (``retention="keep"``, docs/design-pod-delta-files.md decision 51) deletes
    any: a delta a full covers, one a manifest named as a part and no longer names, or an orphan whose commit did not
    land (a commit whose reply was lost may have landed); or if it stops dropping its own scratch: the parts and
    manifests no manifest in use names, and an orphan's temporary file."""
    writer = _writer(tmp_path, _votes_schema(), workers, retention="keep")
    await writer.commit(_votes("GA", range(2000), 1))
    shared = await writer.commit(_votes("TX", range(3), 1) + _votes("GA", range(3), 2))
    tx1 = _part(tmp_path, "votes", "state:TX")
    assert tx1 is not None
    orphan = writer.save(_votes("TX", range(5), 5))
    writer.files.remove(orphan)
    partial = tmp_path / "votes" / ".v5-w0003.partial"
    partial.write_bytes(b"a save that died before its rename")
    OWN_DELTA_SAVES.settled([orphan], landed=False)
    await writer.commit(_votes("TX", range(2), 3))
    await writer.commit(_votes("TX", range(3), 4))
    await writer.commit(_votes("GA", range(3000, 5000), 9))
    assert all((tmp_path / file).exists() for file in writer.files), "every committed delta file is kept"
    assert (tmp_path / shared).exists() and (tmp_path / orphan).exists(), "covered and orphan deltas are kept"
    assert not partial.exists() and orphan not in OWN_DELTA_SAVES.orphans, "the orphan's temporary file is swept"
    assert not (tmp_path / tx1.whole_file).exists(), "a part neither the current nor the previous manifest names goes"
    current = current_full_manifest(tmp_path)
    assert current is not None and current.previous is not None
    assert sorted(p.name for p in (tmp_path / ".fulls" / "manifests").iterdir()) == sorted(
        [current.previous, current.name]
    )
    await writer.folds.close()
    # a delta named as a part (decision 16) is kept once no manifest names it
    runs_root = tmp_path / "runs-volume"
    runs_root.mkdir()
    runs = _writer(runs_root, _runs_schema(_NewestRun), workers, retention="keep")
    named = [
        await runs.commit([{"state": "TX", "race": race, "run": run, "votes": run} for race in "abc"])
        for run in (1, 2, 3)
    ]
    assert _part(runs_root, "runs", "state:TX") is not None
    assert all((runs_root / file).exists() for file in named), "a delta once named as a part is kept"
    await runs.folds.close()


async def test_a_reset_rebuild_of_a_fold_that_keeps_leaves_every_old_delta_file(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a rebuild from L3 (a reset) by a fold that keeps its delta files deletes the table's old delta files
    (decision 51), or stops publishing the table as L3 holds it and dropping its old parts."""
    l3, generations = _l3(), _Generations({"votes": "inc:0", "runs": "inc:3"})
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(_votes_schema(), scope=_SCOPE), FoldedTable.of(_runs_schema(_NewestRun), scope=_SCOPE)],
        retention="keep",
        workers=workers,
    )
    await folds.start(l3, generations, changes=_Log(), version=5)
    writer = _Writer(tmp_path, _votes_schema(), folds)
    writer.version = 5
    await writer.commit(_votes("TX", range(100, 500), 1))
    await writer.commit(_votes("TX", range(3), 3))
    old = current_full_manifest(tmp_path)
    assert old is not None
    old_parts = {part.whole_file for part in old.tables["votes"].parts}
    l3.tables["votes"] = _votes("NC", range(3), 8)
    generations.tokens["votes"] = f"inc:{len(writer.files)}"
    folds.start_fresh("votes", why="reset")
    await folds.wait()
    assert _held(tmp_path, "votes") == _sorted(_votes("NC", range(3), 8))
    assert all((tmp_path / file).exists() for file in writer.files), "every old delta file is kept"
    await writer.commit(_votes("NC", range(3, 400), 9))
    await writer.commit(_votes("NC", range(400, 900), 9))
    assert not any((tmp_path / file).exists() for file in old_parts), "the old parts still go"
    assert all((tmp_path / file).exists() for file in writer.files)
    await folds.close()


async def test_a_recovery_of_a_fold_that_keeps_leaves_every_leftover_delta_file(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a lost log's recovery (decision 28) by a fold that keeps its delta files deletes the leftover files it
    read, or no longer recovers the full L3 holds by key."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers, retention="keep")
    l3: dict[tuple[str, int], dict[str, Any]] = {}
    # a part of varied rows, many times the size of the small delta after it, which stays unfolded: the recovery's
    big: list[dict[str, Any]] = [
        {"state": "TX", "geo_id": g, "votes": g * 7919 % 100003, "note": f"note-{g * 31 % 997}"} for g in range(5000)
    ]
    for rows in (big, _votes("TX", range(1000, 1008), 2)):
        await writer.commit(rows)
        l3.update({(row["state"], row["geo_id"]): row for row in rows})
    await writer.folds.close()
    _no_whole_read(monkeypatch)
    before = _recoveries("log_lost")
    reader = _KeyedL3(list(l3.values()))
    folds = DeltaFolds(tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="keep", workers=workers)
    assert await folds.start(
        reader, _Generations({"votes": f"inc:{len(writer.files)}"}), changes=_Log(), version=6
    ) == ("votes",)
    assert _recoveries("log_lost") == before + 1
    assert _held(tmp_path, "votes") == reader.held(), "the recovered full is what L3 holds"
    assert all((tmp_path / file).exists() for file in writer.files), "every leftover delta file is kept"
    await folds.close()


async def test_a_stale_writer_s_fold_publishes_nothing(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if the term fence goes (decision 15): a writer whose lease another took (a later write's version is the
    current full's term) publishing its fold, or deleting a file of the current writer's full."""
    writer = _writer(tmp_path, _votes_schema(), workers)
    await writer.commit(_votes("TX", range(10), 1))
    ours = current_full_manifest(tmp_path)
    assert ours is not None and ours.term == writer.version
    # the next writer took the lease: its begin's version is above every one this writer took
    theirs = publish_full_manifest(tmp_path, term=writer.version + 10, tables=dict(ours.tables))
    file = await writer.commit(_votes("TX", range(10), 2))
    assert current_full_manifest(tmp_path) == theirs
    assert (tmp_path / file).exists() and all((tmp_path / name).exists() for name in theirs.files())
    await writer.folds.close()


def test_an_older_holding_s_round_at_the_same_term_neither_publishes_nor_sweeps_a_newer_holding_s_parts(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a fold round of an older writer holding, at the term a newer holding holds too (no write between them:
    the term is the write's version), publishes its full or deletes a part the newer holding wrote and has not
    published yet; or if the newer holding cannot publish, or its manifest does not say its holding. Why (decision 61):
    in a cobalt dev replay both reports pods folded at term 5557 after letting go; one's clean-up (496 files) deleted
    the other's unpublished parts, which that one then published (522 deleted), so every later full named a part no
    longer on the volume and every fold round failed on it."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    first = current_full_manifest(tmp_path)
    assert first is not None and first.holding is None, "a manifest written with no holding reads as before"
    # the newer holding claims the volume at its start, then writes a part it has not published yet
    claim_holding(tmp_path, term=7, holding=20)
    columns = pa.schema([("state", pa.string()), ("geo_id", pa.int64()), ("votes", pa.int64()), ("note", pa.string())])
    newer = write_full_part(
        tmp_path, "votes", "state:TX", pa.Table.from_pylist(_votes("TX", range(3), 1), schema=columns), "inc:1"
    )
    # the older holding's round, at the same term, with a commit due
    file = writer.save(_votes("TX", range(10), 1))
    answer = as_the_pool(
        delta_fold.fold_round,
        str(tmp_path),
        7,
        (FoldedTable.of(schema, scope=_SCOPE).plain(),),
        (("votes", file, "inc:1"),),
        (),
        (),
        (),
        (),
        (),
        "delete",
        None,
        (),
        (("votes", (EVERY_STATE,)),),
        (),
        (),
        (),
        False,
        10,
    )
    assert answer[3] == "stale", "the older holding's round publishes nothing"
    assert current_full_manifest(tmp_path) == first
    assert (tmp_path / newer.whole_file).exists(), "the newer holding's unpublished part is kept"
    assert deletable_full_files(tmp_path, term=7, holding=10) == [], "an older holding's clean-up lists nothing"
    with pytest.raises(StaleTermError, match="a later holding of the write lease began"):
        publish_full_manifest(tmp_path, term=7, tables=dict(first.tables), holding=10)
    published = publish_full_manifest(
        tmp_path, term=7, tables={"votes": FullTable(version="inc:1", parts=(newer,))}, holding=20
    )
    current = current_full_manifest(tmp_path)
    assert current == published and current.holding == 20 and (tmp_path / newer.whole_file).exists()


async def test_the_writer_s_start_claims_its_holding_and_its_folds_publish_under_it(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if ``DeltaFolds.start(holding=)`` does not claim its holding on the volume before its first round, or the
    writer's rounds publish without it: an older holding's round at the same term is then never refused (decision
    61)."""
    writer = _writer(tmp_path, _votes_schema(), workers)
    await writer.folds.start(_KeyedL3([]), _Generations({"votes": "inc:0"}), changes=_Log(), version=5, holding=40)
    assert claimed_holding(tmp_path) == (5, 40)
    await writer.commit(_votes("TX", range(10), 1))
    current = current_full_manifest(tmp_path)
    assert current is not None and current.holding == 40
    await writer.folds.close()


async def test_the_term_is_the_write_s_version(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if the fold publishes at any term but the version of the write it folds (ScopeEpochs.begin's, taken under
    the write lease): a later writer's full is then not the one readers take."""
    writer = _writer(tmp_path, _votes_schema(), workers)
    writer.version = 41
    await writer.commit(_votes("TX", range(10), 1))
    first = current_full_manifest(tmp_path)
    assert first is not None and (first.term, first.seq) == (41, 1)
    writer.version = 57
    await writer.commit(_votes("GA", range(10), 1))
    second = current_full_manifest(tmp_path)
    assert second is not None and (second.term, second.seq) == (57, 1) and second.previous == first.name
    await writer.folds.close()


async def test_the_fold_runs_off_the_serving_process(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if the fold's merge and keep rule run in the serving process instead of a worker process."""
    writer = _writer(tmp_path, _votes_schema(_MarkedByWorker), workers)
    await writer.commit(_votes("TX", range(3), 1))
    part = _part(tmp_path, "votes", "state:TX")
    assert part is not None
    pids = {row["votes"] for row in _part_rows(tmp_path, part)}
    assert len(pids) == 1 and os.getpid() not in pids
    await writer.folds.close()


async def test_a_fold_that_fails_never_fails_the_write_and_is_retried_with_the_commits_told_during_its_wait(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a fold's failure reaches the writer (the commit call raising or waiting on it), or loses the files of
    the round that failed instead of folding them, with the commit told during its wait, once the wait ends."""
    _first_full(tmp_path, "votes")
    clock = _RetryClock()
    writer = _Writer(
        tmp_path,
        _votes_schema(),
        DeltaFolds(
            tmp_path,
            [FoldedTable.of(_votes_schema(), scope=_SCOPE)],
            retention="delete",
            workers=workers,
            copies=NO_COPIES,
            retry_sleep=clock.sleep,
        ),
    )
    writer.write_open = False  # each commit ends its write: covered by name once folded (decision 53)
    blocked = tmp_path / ".fulls" / "parts" / "votes"
    blocked.parent.mkdir(parents=True)
    blocked.write_bytes(b"not a directory")  # no part can be written
    # two states' rows: no delta can be named as a part, so the fold must write one
    failed = writer.save(_votes("TX", range(3), 1) + _votes("GA", range(3), 1))
    writer.tell(failed)  # returns at once: the fold runs in the background
    await writer.folds.wait()
    assert _part(tmp_path, "votes", "state:TX") is None and (tmp_path / failed).exists()
    blocked.unlink()
    await writer.commit(_votes("TX", range(3, 6), 2))
    clock.end()  # the failed round's wait ends: the same round, the commit told meanwhile with it
    await _until(lambda: not writer.folds.unfolded, "the failed round folded once its wait ended")
    await writer.folds.wait()
    part = _part(tmp_path, "votes", "state:TX")
    assert part is not None and sorted(row["geo_id"] for row in _part_rows(tmp_path, part)) == list(range(6))
    # deleted once the current and the previous full both cover it (decision 54): one later write's full
    await _a_full_later(writer, writer.folds, version=5, token=f"inc:{len(writer.files) + 1}")
    assert not (tmp_path / failed).exists()
    await writer.folds.close()


def test_a_folded_table_s_scope_must_be_in_its_key() -> None:
    """Flips if a table whose delete markers cannot name their state is folded per state."""
    with pytest.raises(ValueError, match="must be a key column"):
        FoldedTable.of(_votes_schema(), scope=("note", "note:"))
    with pytest.raises(ValueError, match="opts in to delta files"):
        FoldedTable.of(
            TableSchema(name="plain", primary_key="id", columns=[Column("id", STRING_TYPE)], l1_eviction=TEST_L1_TABLE)
        )


# --- the rebuild from L3 (decisions 12, 14 and 15) ---------------------------------------------------------------


class _L3:
    """L3 holding each table's rows, counting the statements each table's read asks; ``on_read`` runs at each one."""

    def __init__(self, tables: Mapping[str, list[dict[str, Any]]], keys: Mapping[str, Sequence[str]]) -> None:
        self.tables = {name: list(rows) for name, rows in tables.items()}
        self.keys = keys
        self.statements: Counter[str] = Counter()
        self.on_read: Any = None

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        if sql.startswith("SELECT version()"):
            return [{"v": "PostgreSQL 16.4"}]
        found = re.search(r'FROM "?([A-Za-z_]+)"?', sql)
        assert found is not None, sql
        name = found.group(1)
        self.statements[name] += 1
        if self.on_read is not None:
            self.on_read(name)
        key = self.keys[name]
        return sorted(self.tables[name], key=lambda row: tuple(row[column] for column in key))


class _Generations:
    """a writer's generation source: each table's current token; a table never written has none."""

    def __init__(self, tokens: Mapping[str, str]) -> None:
        self.tokens = dict(tokens)

    async def current(self, table_name: str) -> str:
        token = self.tokens.get(table_name)
        if token is None:
            raise GenerationUnavailableError(f"no write generation exists yet for {table_name!r}")
        return token

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("a rebuild advances nothing")


class _Log:
    """the NATS epoch log as a copy reads it: each advance's record, naming its commit's delta file."""

    def __init__(self) -> None:
        self.records: dict[tuple[str, str], EpochChange] = {}

    def append(self, table: str, token: str, delta_file: str | None) -> None:
        self.records[(table, token)] = EpochChange(
            table=table, token=token, rows=[ChangedRow(ids=["k"])], delta_file=delta_file
        )

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get((table_name, token))

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


def _runs(state: str, race: str, runs: range) -> list[dict[str, Any]]:
    return [{"state": state, "race": race, "run": run, "votes": run * 10} for run in runs]


def _held(root: Path, table: str) -> list[dict[str, Any]]:
    """every row the current full holds of ``table``."""
    manifest = current_full_manifest(root)
    assert manifest is not None
    return sorted(
        (row for part in manifest.tables[table].parts for row in _part_rows(root, part)),
        key=lambda row: tuple(str(v) for v in row.values()),
    )


def _sorted(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return sorted((dict(row) for row in rows), key=lambda row: tuple(str(v) for v in row.values()))


_VOTES_ROWS = _votes("TX", range(5), 3) + _votes("GA", range(2), 4)
_RUNS_ROWS = _runs("TX", "pres", range(1, 4)) + _runs("GA", "sen", range(1, 3))


def _folds(root: Path, workers: ProcessWorkers, *, retry_sleep: Any = asyncio.sleep) -> DeltaFolds:
    return DeltaFolds(
        root,
        [FoldedTable.of(_votes_schema(), scope=_SCOPE), FoldedTable.of(_runs_schema(_NewestRun), scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        retry_sleep=retry_sleep,
    )


def _l3() -> _L3:
    return _L3(
        {"votes": _VOTES_ROWS, "runs": _RUNS_ROWS}, {"votes": ("state", "geo_id"), "runs": ("state", "race", "run")}
    )


async def test_no_full_reads_each_table_from_l3_once_and_publishes_its_parts_at_the_term(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a writer that finds no full on the volume (a lost volume, a new environment) reads a table from L3 more
    or less than once, or publishes other than each table's rows kept by its keep rule, one part a state, current to
    the generation read before the rows, in a manifest at its term."""
    l3, folds = _l3(), _folds(tmp_path, workers)
    rebuilt = await folds.start(l3, _Generations({"votes": "inc:7", "runs": "inc:3"}), changes=_Log(), version=12)
    assert rebuilt == ("runs", "votes")
    assert l3.statements == Counter({"votes": 1, "runs": 1}), "one read of each table, nothing else"
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None and (manifest.term, manifest.seq) == (12, 1)
    votes, runs = manifest.tables["votes"], manifest.tables["runs"]
    assert votes.version == "inc:7" and runs.version == "inc:3"
    assert sorted(part.scope or "" for part in votes.parts) == ["state:GA", "state:TX"]
    assert all(part.version == "inc:7" for part in votes.parts) and all(part.version == "inc:3" for part in runs.parts)
    assert _held(tmp_path, "votes") == _sorted(_VOTES_ROWS)
    assert _held(tmp_path, "runs") == _sorted(_runs("TX", "pres", range(3, 4)) + _runs("GA", "sen", range(2, 3)))
    assert not any((tmp_path / ".fulls" / "rebuild").rglob("*.arrow")), "the read's rows are removed once published"
    # the full now holds every table: the writer's next start reads nothing
    assert (
        await _folds(tmp_path, workers).start(
            l3, _Generations({"votes": "inc:7", "runs": "inc:3"}), changes=_Log(), version=13
        )
        == ()
    )
    assert l3.statements == Counter({"votes": 1, "runs": 1})
    await folds.close()


async def test_the_writer_reads_l3_whole_only_for_a_table_owed_a_rebuild(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the writer's whole read of a table (DeltaFolds._fresh_fulls's, through _declared_pages and
    _cold_start_pages, declared cold_start, and _schema_change_pages, declared schema_change, at each level) is reached other than for a table no
    full holds, a reset, or a schema change: a full that holds every table is read nothing, a full lacking one table
    reads that table alone, and a table never written is rebuilt before the round its first commit starts, never
    folded from its deltas alone."""
    declarations: list[str] = []

    def declared(value: Any, *, kind: str, **_: Any) -> Any:
        declarations.append(kind)
        return value

    def kinds() -> list[str]:
        # each read is declared where it is made and again where it is called
        assert declarations[::2] == declarations[1::2], declarations
        return declarations[::2]

    monkeypatch.setattr(delta_fold, "whole_read", declared)
    l3, generations = _l3(), _Generations({"votes": "inc:7"})  # runs never written: no generation yet
    folds = _folds(tmp_path, workers)
    # a full lacking runs (newly opted in): votes is read, runs waits for its generation
    assert await folds.start(l3, generations, changes=_Log(), version=5) == ("votes",)
    assert kinds() == ["cold_start"] and l3.statements == Counter({"votes": 1})
    assert "runs" not in (current_full_manifest(tmp_path) or FullManifest(0, 0, None, {})).tables
    # runs' first commit: rebuilt from L3 before that commit's round, never folded onto nothing
    writer = _Writer(tmp_path, _runs_schema(_NewestRun), folds)
    file = writer.save(_runs("TX", "pres", range(9, 10)))
    l3.tables["runs"] = _RUNS_ROWS + _runs("TX", "pres", range(9, 10))
    generations.tokens["runs"] = "inc:1"
    writer.tell(file)
    await folds.wait()
    assert kinds() == ["cold_start", "cold_start"] and l3.statements == Counter({"votes": 1, "runs": 1})
    assert _held(tmp_path, "runs") == _sorted(_runs("TX", "pres", range(9, 10)) + _runs("GA", "sen", range(2, 3)))
    # a full holding every table: a later commit reads nothing
    await writer.commit(_runs("GA", "sen", range(5, 6)))
    assert len(kinds()) == 2
    # a schema change reads the table under its own declaration; a reset as a cold start
    folds.start_fresh("votes", why="schema_change")
    await folds.wait()
    folds.start_fresh("votes", why="reset")
    await folds.wait()
    assert kinds() == ["cold_start", "cold_start", "schema_change", "cold_start"]
    assert l3.statements == Counter({"votes": 3, "runs": 1})
    await folds.close()


async def test_a_table_this_writer_reset_is_published_empty_at_its_reset_and_never_read(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a table the writer reset itself (start_fresh with its reset's generation) is read from L3 to rebuild
    its full: a reset leaves every older version in L3, hidden by its marker, and the read went through every one of
    them (replay of 2026-11-03, run 2026-11-27: no full of 14 reset tables in 20 minutes). Its full is published empty
    at the reset; a commit after the reset is folded over it, never covered by it; rows before it are gone."""
    l3, generations = _l3(), _Generations({"votes": "inc:7", "runs": "inc:1"})
    folds = _folds(tmp_path, workers)
    await folds.start(l3, generations, changes=_Log(), version=5)
    writer = _Writer(tmp_path, _runs_schema(_NewestRun), folds)
    await writer.commit(_runs("TX", "pres", range(9, 10)))
    await writer.commit(_runs("GA", "sen", range(5, 6)))
    read_before = l3.statements["runs"]
    assert _held(tmp_path, "runs"), "nothing to reset"
    # the reset commits at inc:3 (no delta file names it); this writer tells the fold its own generation
    writer.save(())
    folds.start_fresh("runs", why="reset", at="inc:3")
    await folds.wait()
    assert l3.statements["runs"] == read_before, "a table this writer reset was read from L3"
    assert _held(tmp_path, "runs") == []
    # a commit after the reset lands over the empty full
    after = _runs("OH", "gov", range(1, 2))
    await writer.commit(after)
    assert _held(tmp_path, "runs") == _sorted(after)
    assert l3.statements["runs"] == read_before
    await folds.close()


def test_an_empty_start_is_a_reset_s_alone_at_a_generation_token(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if start_fresh takes an empty start for a schema change (a migration rewrote the table: it is read) or
    at a value that is no generation token."""
    folds = _folds(tmp_path, workers)
    with pytest.raises(ValueError, match="own reset"):
        folds.start_fresh("runs", why="schema_change", at="inc:3")
    with pytest.raises(ValueError, match="own reset"):
        folds.start_fresh("runs", why="reset", at="not-a-token")


async def test_a_stale_writer_s_rebuild_changes_nothing_readers_see(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if the term fence goes (decision 15): a writer whose lease a later writer took during its read
    publishing its rebuild, deleting any file of the later writer's full, or leaving its own parts or rows behind; or a
    writer whose term is already below the current full's reading L3 at all."""
    l3 = _l3()
    theirs: list[FullManifest] = []

    def later_writer_publishes(name: str) -> None:
        if not theirs:
            part = write_full_part(
                tmp_path,
                "votes",
                "state:VA",
                pa.table({"state": ["VA"], "geo_id": [1], "votes": [1], "note": ["x"]}),
                "inc:20",
            )
            theirs.append(
                publish_full_manifest(
                    tmp_path,
                    term=40,
                    tables={"votes": FullTable("inc:20", (part,)), "runs": FullTable("inc:20")},
                )
            )

    l3.on_read = later_writer_publishes
    folds = _folds(tmp_path, workers)
    assert await folds.start(l3, _Generations({"votes": "inc:7", "runs": "inc:3"}), changes=_Log(), version=12) == ()
    (published,) = theirs
    assert current_full_manifest(tmp_path) == published
    assert all((tmp_path / file).exists() for file in published.files())
    parts = {p.relative_to(tmp_path).as_posix() for p in (tmp_path / ".fulls" / "parts").rglob("*.arrow")}
    assert parts == published.files(), "the stale writer's parts are its own to delete"
    assert not any((tmp_path / ".fulls" / "rebuild").rglob("*.arrow"))
    assert sorted(p.name for p in (tmp_path / ".fulls" / "manifests").iterdir()) == [published.name]
    # a writer already below the current term reads nothing
    reads = sum(l3.statements.values())
    stale = _folds(tmp_path, workers)
    assert await stale.start(l3, _Generations({"votes": "inc:7", "runs": "inc:3"}), changes=_Log(), version=13) == ()
    assert sum(l3.statements.values()) == reads
    await folds.close()
    await stale.close()


def _the_next_holder_s_rebuild_files(root: Path) -> list[Path]:
    """a later holder's live files under ``.fulls/rebuild``: a staged read and a recovery's work files."""
    work = uuid.uuid7().hex
    files = [
        root / ".fulls" / "rebuild" / "votes" / f"{uuid.uuid7().hex}.arrow",
        root / ".fulls" / "rebuild" / "votes" / f"{work}.reach",
        root / ".fulls" / "rebuild" / "votes" / f"{work}.keys",
    ]
    for file in files:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"the next holder's")
    return files


async def test_a_writer_fenced_by_a_later_full_removes_only_its_own_rebuild_files(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a writer whose rebuild finds a later writer's full current clears the whole of ``.fulls/rebuild``: the
    later writer's live files there (a staged read, a recovery's work files) are deleted under it, and its round fails
    on a file gone. The stale writer's own kept read goes; the later writer's files stay."""
    clock = _RetryClock()
    l3, folds = _l3(), _folds(tmp_path, workers, retry_sleep=clock.sleep)
    _fails(l3, "votes", 1)
    assert await folds.start(l3, _Generations({"votes": "inc:7", "runs": "inc:3"}), changes=_Log(), version=12) == ()
    own = list((tmp_path / ".fulls" / "rebuild" / "runs").glob("*.arrow"))
    assert own, "runs' finished read is kept for the next try"
    # the later writer: its full holds votes alone (runs still owed), and its next rebuild's files are on the volume
    part = write_full_part(
        tmp_path, "votes", "state:VA", pa.table({"state": ["VA"], "geo_id": [1], "votes": [1], "note": ["x"]}), "inc:20"
    )
    publish_full_manifest(tmp_path, term=40, tables={"votes": FullTable("inc:20", (part,))})
    theirs = _the_next_holder_s_rebuild_files(tmp_path)
    clock.end()
    await _until(lambda: not any(file.exists() for file in own), "the stale writer's try removed its own kept read")
    await folds.wait()
    assert [file for file in theirs if not file.exists()] == [], "the later writer's live files were deleted"
    assert l3.statements == Counter({"runs": 1, "votes": 1}), "a stale writer reads nothing more"
    await folds.close()


async def test_a_writer_whose_holding_a_later_one_claimed_removes_only_its_own_rebuild_files(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a writer whose holding a later one claimed on the volume (decision 61), before that holding published
    any full, clears the whole of ``.fulls/rebuild`` at its rebuild's next try: the later holding's live files there
    are deleted under it. The fenced writer's own dropped read goes; the later holding's files stay."""
    clock = _RetryClock()
    l3, folds = _l3(), _folds(tmp_path, workers, retry_sleep=clock.sleep)
    _fails(l3, "votes", 1)
    start = _Generations({"votes": "inc:7", "runs": "inc:3"})
    assert await folds.start(l3, start, changes=_Log(), version=12, holding=10) == ()
    own = list((tmp_path / ".fulls" / "rebuild" / "runs").glob("*.arrow"))
    assert own, "runs' finished read is kept for the next try"
    # runs asked for since its read: the kept read is dropped at the next try, which is this writer's own to remove
    folds.start_fresh("runs", why="reset")
    await folds.wait()
    assert claim_holding(tmp_path, term=12, holding=20) == (12, 20)
    theirs = _the_next_holder_s_rebuild_files(tmp_path)
    clock.end()
    await _until(lambda: not any(file.exists() for file in own), "the fenced writer's try removed its own dropped read")
    await folds.wait()
    assert [file for file in theirs if not file.exists()] == [], "the later holding's live files were deleted"
    assert current_full_manifest(tmp_path) is None, "a fenced holding publishes nothing"
    await folds.close()


def _fails(l3: _L3, table: str, times: int) -> None:
    """make ``table``'s next ``times`` reads from ``l3`` fail."""
    failed: list[str] = []

    def fail(name: str) -> None:
        if name == table and len(failed) < times:
            failed.append(name)
            raise ConnectionError(f"L3 cut the read of {name}")

    l3.on_read = fail


async def test_a_failed_rebuild_keeps_each_table_it_read_whole_and_reads_only_the_rest_again(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a rebuild that fails reading one table throws away another table it had read whole: the
    next try reads that table from L3 again. Starts in the failure state: runs read, votes' read cut. The next try (once
    the fold's wait after the failure ends) reads votes alone, publishes both, and leaves no file of the rebuild
    behind."""
    clock = _RetryClock()
    l3, folds = _l3(), _folds(tmp_path, workers, retry_sleep=clock.sleep)
    _fails(l3, "votes", 1)
    assert await folds.start(l3, _Generations({"votes": "inc:7", "runs": "inc:3"}), changes=_Log(), version=12) == ()
    assert l3.statements == Counter({"runs": 1, "votes": 1}) and clock.waits == [1.0]
    clock.end()
    await _until(lambda: current_full_manifest(tmp_path) is not None, "the rebuild tried once its wait ended")
    await folds.wait()
    assert l3.statements == Counter({"runs": 1, "votes": 2}), "a table read whole before the failure was read again"
    assert _held(tmp_path, "votes") == _sorted(_VOTES_ROWS)
    assert _held(tmp_path, "runs") == _sorted(_runs("TX", "pres", range(3, 4)) + _runs("GA", "sen", range(2, 3)))
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None and manifest.tables["runs"].version == "inc:3"
    assert not any((tmp_path / ".fulls" / "rebuild").rglob("*.arrow")), "the kept rows are removed once published"
    await folds.close()


async def test_a_kept_rebuild_read_is_read_again_once_its_table_is_asked_for_after_it(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a table's read a failed rebuild kept is published though the table was reset after its generation was
    read: the kept rows could hold rows the reset removed, so the table is read from L3 again. Starts in the failure
    state: runs read and kept, votes' reads cut through the start's try and the try after its wait."""
    clock = _RetryClock()
    l3, folds = _l3(), _folds(tmp_path, workers, retry_sleep=clock.sleep)
    _fails(l3, "votes", 2)
    assert await folds.start(l3, _Generations({"votes": "inc:7", "runs": "inc:3"}), changes=_Log(), version=12) == ()
    clock.end()
    await _until(lambda: clock.waits == [1.0, 2.0], "the rebuild tried again once its wait ended, and failed")
    assert l3.statements == Counter({"runs": 1, "votes": 2}), "runs' finished read is kept through the tries"
    assert current_full_manifest(tmp_path) is None
    assert any((tmp_path / ".fulls" / "rebuild" / "runs").glob("*.arrow")), "runs' finished read is kept"
    l3.tables["runs"] = _runs("OH", "gov", range(1, 2))
    folds.start_fresh("runs", why="reset")
    await folds.wait()
    clock.end()
    await _until(lambda: current_full_manifest(tmp_path) is not None, "the rebuild tried once its wait ended")
    await folds.wait()
    assert l3.statements == Counter({"runs": 2, "votes": 3})
    assert _held(tmp_path, "runs") == _sorted(_runs("OH", "gov", range(1, 2)))
    assert _held(tmp_path, "votes") == _sorted(_VOTES_ROWS)
    assert not any((tmp_path / ".fulls" / "rebuild").rglob("*.arrow"))
    await folds.close()


class _RebuildsHere:
    """the fold's worker processes, but each rebuild round run here, in this process (a seam the fold takes): a
    test's fault on a volume lookup then reaches inside the rebuild's worker job.

    The round runs on a thread, so the loop only waits for it as it waits for a worker. WHY (2026-12-04): run on the
    loop's own thread, a round's fingerprint and file writes held the loop 0.431 s in one turn (the stall guard's
    limit on that runner was 0.328 s), on brooks-14th-mbp and on brooks-nas.
    """

    def __init__(self, inner: ProcessWorkers) -> None:
        self.inner = inner

    async def run(self, job: Any, *args: Any, inline: bool = False) -> Any:
        if job is not delta_fold.rebuild_round:
            return await self.inner.run(job, *args, inline=inline)
        # the pool's own checks of a job's arguments and answer, kept
        require_plain(args, what="the arguments of rebuild_round")
        answer = await asyncio.to_thread(job, *args)
        require_plain(answer, what="the answer of rebuild_round")
        return answer

    async def close(self, *, wait: bool = True) -> None:
        await self.inner.close(wait=wait)


def _rebuild_volume_errors() -> float:
    return REGISTRY.get_sample_value("delta_fold_rebuild_volume_errors_total") or 0.0


async def test_a_volume_error_after_a_rebuild_published_keeps_the_rebuild_and_never_reads_l3_again(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a volume error (EIO) on the previous manifest's lookup, made after the rebuild's publish to list the
    old delta files it covers, fails the rebuild: the new full is current, yet the table stayed owed and was read whole
    from L3 again at the next commit. Here the rebuild stands: counted rebuilt, the error counted, and later commits
    read nothing from L3."""
    l3 = _l3()
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(_votes_schema(), scope=_SCOPE), FoldedTable.of(_runs_schema(_NewestRun), scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=_RebuildsHere(workers),  # type: ignore[arg-type]
    )
    assert await folds.start(l3, _Generations({"votes": "inc:7", "runs": "inc:3"}), changes=_Log(), version=12) == (
        "runs",
        "votes",
    )
    previous = current_full_manifest(tmp_path)
    assert previous is not None and l3.statements == Counter({"votes": 1, "runs": 1})
    looked_up = volume_lookup.file_on_volume

    def outage(path: Path) -> bool:
        if path.name == previous.name:
            raise OSError(errno.EIO, "Input/output error", os.fspath(path))
        return looked_up(path)

    monkeypatch.setattr(delta_fold, "file_on_volume", outage)
    rebuilt, errors = _rebuilds("schema_change"), _rebuild_volume_errors()
    folds.start_fresh("votes", why="schema_change")
    await folds.wait()
    current = current_full_manifest(tmp_path)
    assert current is not None and current.previous == previous.name, "the rebuild published"
    assert _rebuilds("schema_change") == rebuilt + 1, "the rebuild counted rebuilt, not failed"
    assert _rebuild_volume_errors() == errors + 1, "the volume's error counted"
    assert l3.statements == Counter({"votes": 2, "runs": 1})
    writer = _Writer(tmp_path, _runs_schema(_NewestRun), folds)
    for run in range(9, 12):
        await writer.commit(_runs("TX", "pres", range(run, run + 1)))
    assert l3.statements == Counter({"votes": 2, "runs": 1}), "a rebuilt table read whole from L3 again"
    assert _held(tmp_path, "votes") == _sorted(_VOTES_ROWS)
    await folds.close()


async def test_a_volume_error_sizing_a_rebuilt_full_keeps_the_rebuild_and_never_reads_l3_again(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a volume error (EIO) sizing the rebuilt full's parts, after its publish, fails the rebuild: the table
    stayed owed and was read whole from L3 again. The rebuild stands, counted rebuilt, the error counted."""
    l3 = _l3()
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(_votes_schema(), scope=_SCOPE), FoldedTable.of(_runs_schema(_NewestRun), scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=_RebuildsHere(workers),  # type: ignore[arg-type]
    )
    await folds.start(l3, _Generations({"votes": "inc:7", "runs": "inc:3"}), changes=_Log(), version=12)
    previous = current_full_manifest(tmp_path)
    assert previous is not None
    # the volume fails once, on the first stat of a part the rebuilt full names: armed by the rebuild's lookup of the
    # previous manifest, made after its publish and right before it sizes the new full's parts (the rebuild alone
    # runs here, so its lookups and its sizing are this process's)
    looked_up, stat = volume_lookup.file_on_volume, Path.stat
    failing: set[Path] = set()
    failed: list[Path] = []

    def armed(path: Path) -> bool:
        if path.name == previous.name and not failed:
            current = current_full_manifest(tmp_path)
            assert current is not None and current.name != previous.name, "armed only once the rebuild published"
            failing.update(tmp_path / part.whole_file for part in current.tables["votes"].parts)
        return looked_up(path)

    def outage(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if path in failing:
            failing.clear()
            failed.append(path)
            raise OSError(errno.EIO, "Input/output error", os.fspath(path))
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(delta_fold, "file_on_volume", armed)
    monkeypatch.setattr(Path, "stat", outage)
    rebuilt, errors = _rebuilds("schema_change"), _rebuild_volume_errors()
    folds.start_fresh("votes", why="schema_change")
    await folds.wait()
    current = current_full_manifest(tmp_path)
    assert current is not None and current.previous == previous.name, "the rebuild published"
    assert len(failed) == 1, "the volume failed sizing a part of the rebuilt full"
    assert _rebuilds("schema_change") == rebuilt + 1, "the rebuild counted rebuilt, not failed"
    assert _rebuild_volume_errors() == errors + 1, "the volume's error counted"
    await _Writer(tmp_path, _runs_schema(_NewestRun), folds).commit(_runs("TX", "pres", range(9, 10)))
    assert l3.statements == Counter({"votes": 2, "runs": 1}), "a rebuilt table read whole from L3 again"
    await folds.close()


class _StreamsL3(ThreadedDuckDB):
    """L3 as a DuckDB holding two tables of many states, each statement held a moment so reads at once overlap; keeps
    the most statements it had in flight at once."""

    def __init__(self, tables: Mapping[str, Sequence[Mapping[str, Any]]], *, yugabyte: bool) -> None:
        conn = duckdb.connect()
        schema = pa.schema(
            [("state", pa.string()), ("geo_id", pa.int64()), ("votes", pa.int64()), ("note", pa.string())]
        )
        for name, rows in tables.items():
            conn.execute(
                f"CREATE TABLE {name} (state VARCHAR, geo_id BIGINT, votes BIGINT, note VARCHAR, "
                "PRIMARY KEY (state, geo_id))"
            )
            conn.register("held", pa.Table.from_pylist([dict(row) for row in rows], schema=schema))
            conn.execute(f"INSERT INTO {name} SELECT * FROM held")  # noqa: S608 - the test's own names
            conn.unregister("held")
        super().__init__(conn)
        self.in_flight = 0
        self.most = 0
        self.statements: list[str] = []
        self.version = "PostgreSQL 11.2-YB-2025.1.0.0" if yugabyte else "PostgreSQL 16.4"

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        if query.startswith("SELECT version()"):
            return [{"v": self.version}]
        return await super().fetch(query, *params)

    async def fetch_arrow(
        self, query: str, /, *params: Any, types: Mapping[str, Any] | None, size: int | None = None
    ) -> Any:
        self.in_flight += 1
        self.most = max(self.most, self.in_flight)
        self.statements.append(query)
        try:
            await asyncio.sleep(0.005)
            return await super().fetch_arrow(query, *params, types=types, size=size)
        finally:
            self.in_flight -= 1


def _tallies_schema() -> TableSchema:
    return dataclasses.replace(_votes_schema(), name="tallies")


@pytest.mark.parametrize(("tables", "streams", "yugabyte"), [(2, 3, False), (2, 3, True), (1, 1, False)])
async def test_a_rebuild_reads_tables_and_states_at_once_within_its_streams_and_holds_every_row(
    tmp_path: Path, workers: ProcessWorkers, tables: int, streams: int, yugabyte: bool
) -> None:
    """Flips if the rebuild of missing fulls (DeltaFolds._fresh_fulls, RebuildConcurrency) reads more statements at once
    than its streams, reads one statement at a time when it may read several, loses or doubles a row splitting a table
    by its states (the rest past its first pages: a range of states a stream on an ordered lead, a set of them on
    YugabyteDB's hashed one), or leaves a stream's file behind."""
    votes = [
        {"state": f"S{state:02d}", "geo_id": geo, "votes": state * 100 + geo, "note": f"n{geo % 7}"}
        for state in range(12)
        for geo in range(50)
    ]
    tallies = [
        {"state": f"T{state:02d}", "geo_id": geo, "votes": geo, "note": None} for state in range(8) for geo in range(30)
    ]
    l3 = _StreamsL3({"votes": votes, "tallies": tallies}, yugabyte=yugabyte)
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(_votes_schema(), scope=_SCOPE), FoldedTable.of(_tallies_schema(), scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        rebuild=delta_fold.RebuildConcurrency(tables=tables, streams=streams),
    )
    rebuilt = await folds.start(
        l3, _Generations({"votes": "inc:4", "tallies": "inc:2"}), changes=_Log(), version=9, page_size=40
    )
    assert sorted(rebuilt) == ["tallies", "votes"]
    assert _held(tmp_path, "votes") == _sorted(votes)
    assert _held(tmp_path, "tallies") == _sorted(tallies)
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None and len(manifest.tables["votes"].parts) == 12
    split = [
        statement
        for statement in l3.statements
        if "DISTINCT" not in statement and ("ANY" if yugabyte else "<=") in statement
    ]
    if streams > 1:
        assert split, "a table past one page is read in parts by its states"
    else:
        assert not split, "one stream reads each table whole by its plain read, as before"
    if streams == 1:
        assert l3.most == 1
    else:
        assert 2 <= l3.most <= streams, l3.most
    assert not any((tmp_path / ".fulls" / "rebuild").rglob("*.arrow")), "every stream's file is removed once published"
    await folds.close()


async def test_a_reset_drops_the_table_s_files_and_rebuilds_it_at_the_writer_s_term(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a reset (or a schema change) of an opted-in table leaves its old deltas or parts in use or on the
    volume, folds its old deltas onto the old parts, or publishes other than the table read from L3 again at the
    writer's term; or if a commit after the rebuild's read is lost from the full."""
    l3, generations = _l3(), _Generations({"votes": "inc:0", "runs": "inc:3"})
    folds = _folds(tmp_path, workers)
    await folds.start(l3, generations, changes=_Log(), version=5)
    writer = _Writer(tmp_path, _votes_schema(), folds)
    writer.version = 5
    writer.write_open = False  # each commit ends its write: the rebuild's full covers it by name (decision 53)
    # a part of varied rows, many times the size of one small delta
    await writer.commit(
        [
            {"state": "TX", "geo_id": g, "votes": g * 7919 % 100003, "note": f"note-{g * 31 % 997}"}
            for g in range(100, 5000)
        ]
    )
    await writer.commit(_votes("GA", range(9), 2))
    # a delta of the old table still pending a fold: too small beside TX's part to be due
    pending = await writer.commit(_votes("TX", range(3), 3))
    old = current_full_manifest(tmp_path)
    assert old is not None
    old_parts = {part.whole_file for part in old.tables["votes"].parts}
    old_deltas = [file for file in writer.files if (tmp_path / file).exists()]
    assert pending in old_deltas and pending not in old.files()
    # an operator resets votes and reloads it
    l3.tables["votes"] = _votes("NC", range(3), 8)
    generations.tokens["votes"] = f"inc:{len(writer.files)}"
    folds.start_fresh("votes", why="reset")
    await folds.wait()
    current = current_full_manifest(tmp_path)
    assert current is not None and current.term == writer.version and current.seq == old.seq + 1
    assert current.tables["votes"].version == f"inc:{len(writer.files)}"
    assert _held(tmp_path, "votes") == _sorted(_votes("NC", range(3), 8))
    assert current.tables["runs"] == old.tables["runs"], "another table's full is kept as it was"
    for file in old_deltas:
        named = file in old.files()
        assert (tmp_path / file).exists() == named, (
            f"{file}: a delta of the old table goes unless a manifest in use names it"
        )
    assert not ({part.file for part in current.tables["votes"].parts} & old_parts)
    # a commit after the reset folds onto the rebuilt parts; the old parts go once no manifest in use names them
    await writer.commit(_votes("NC", range(3, 5), 9))
    await writer.commit(_votes("NC", range(5, 400), 9))
    assert _held(tmp_path, "votes") == _sorted(_votes("NC", range(3), 8) + _votes("NC", range(3, 400), 9))
    assert not any((tmp_path / file).exists() for file in old_parts | set(old_deltas))
    await folds.close()


async def test_a_column_added_in_place_starts_the_table_fresh_once_at_the_writer_s_start(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a writer whose newer table list added a column in place (the hub adds it with no recreate and no reset
    record) keeps the full made over the old columns instead of starting the table fresh (decision 12): one read of it
    from L3, counted as a schema change, its parts holding the new column; and if a later start rebuilds it again."""
    old = _votes_schema()
    l3, generations = _L3({"votes": _VOTES_ROWS}, {"votes": ("state", "geo_id")}), _Generations({"votes": "inc:7"})
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(old, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    assert await folds.start(l3, generations, changes=_Log(), version=5) == ("votes",)
    await folds.close()
    added = dataclasses.replace(old, columns=[*old.columns, Column("source", STRING_TYPE, nullable=True)])
    l3.tables["votes"] = [{**row, "source": f"s{row['geo_id']}"} for row in _VOTES_ROWS]
    rebuilt = _rebuilds("schema_change")
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(added, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    assert await folds.start(l3, generations, changes=_Log(), version=6) == ("votes",)
    await folds.close()
    assert l3.statements == Counter({"votes": 2}), "one read of the table for its fresh start, nothing else"
    assert _rebuilds("schema_change") == rebuilt + 1
    assert _held(tmp_path, "votes") == _sorted(l3.tables["votes"]), "the parts hold the new column"
    again = DeltaFolds(
        tmp_path, [FoldedTable.of(added, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    assert await again.start(l3, generations, changes=_Log(), version=7) == (), "started fresh once, not at each start"
    await again.close()
    assert l3.statements == Counter({"votes": 2})


def _fileless_resets(table: str) -> float:
    return REGISTRY.get_sample_value("delta_fold_fileless_resets_total", {"table": table}) or 0.0


async def test_a_reset_record_naming_no_file_fails_a_restarted_writer_s_start_and_reads_nothing(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a writer restarting past a whole-table reset whose record names no file (neither a change file nor an
    owed one) rebuilds the table from L3, recovers it by key, or folds a later commit onto the old parts, rather than
    failing its start with FilelessResetError (naming the table and the record's position) and counting it (owner,
    2026-12-03: every reset names its file since this release)."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    log = _Log()
    await writer.commit(_votes("TX", range(500), 1))
    log.append("votes", "inc:1", writer.files[-1])
    await writer.commit(_votes("TX", range(3), 2))
    log.append("votes", "inc:2", writer.files[-1])
    await writer.folds.close()
    before = _held(tmp_path, "votes")
    # a reset whose record names no file, met while no writer runs
    log.records[("votes", "inc:3")] = EpochChange(table="votes", token="inc:3", whole_table=True, reason=RESET_REASON)
    l3 = _L3({"votes": _votes("NC", range(4), 8)}, {"votes": ("state", "geo_id")})
    met, fresh, recovered = _fileless_resets("votes"), _rebuilds("reset"), _recoveries("log_lost")
    writer.folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    with pytest.raises(FilelessResetError, match=r"'votes'.*inc:3.*names no file.*since this release") as raised:
        await writer.folds.start(l3, _Generations({"votes": "inc:3"}), changes=log, version=6)
    assert (raised.value.table, raised.value.position) == ("votes", "inc:3")
    assert _fileless_resets("votes") == met + 1
    # a commit told after the failed start is not folded past the reset
    writer.version = 6
    writer.tell(writer.save(_votes("OH", range(1), 9)))
    await writer.folds.wait()
    await writer.folds.close()
    assert l3.statements == Counter(), "nothing read from L3"
    assert _rebuilds("reset") == fresh and _recoveries("log_lost") == recovered
    assert _held(tmp_path, "votes") == before, "nothing folded past the reset"


async def test_a_reset_record_naming_no_file_heard_by_a_running_writer_fails_its_fold_and_other_tables_fold_on(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a running writer whose delta list's walk of the log meets a whole-table reset record naming no file
    only lists it: the error must reach whoever awaits the fold (FilelessResetError naming the table and the record's
    position, as the start's does), counted once, a later commit of the table never folded past the reset and nothing
    read from L3, while the writer's other tables keep folding."""
    # runs is rebuilt at inc:0, so its writer's commits (inc:1, inc:2) land past its full
    l3, generations, log = _l3(), _Generations({"votes": "inc:7", "runs": "inc:0"}), _Log()
    folds = _folds(tmp_path, workers)
    await folds.start(l3, generations, changes=log, version=5)
    # the start is answered before its quiet pass begins the tables' lists: the writer runs once that pass ended
    await folds.wait()
    runs = _Writer(tmp_path, _runs_schema(_NewestRun), folds)
    votes = _Writer(tmp_path, _votes_schema(), folds)
    read_before, before = Counter(l3.statements), _held(tmp_path, "votes")
    met = _fileless_resets("votes")
    # an operator's reset of votes, its record naming no file, lands in the log while the writer runs
    log.records[("votes", "inc:8")] = EpochChange(table="votes", token="inc:8", whole_table=True, reason=RESET_REASON)
    generations.tokens["votes"] = "inc:8"
    # a commit of runs ends a round; the list walk after it hears the reset
    first = _runs("NC", "gov", range(1, 2))
    runs.tell(runs.save(first))
    with pytest.raises(FilelessResetError, match=r"'votes'.*inc:8.*names no file.*since this release") as raised:
        await folds.wait()
    assert (raised.value.table, raised.value.position) == ("votes", "inc:8")
    assert _fileless_resets("votes") == met + 1
    # a commit of votes told after is not folded past the reset; runs folds on, and the error is raised once
    votes.tell(votes.save(_votes("OH", range(1), 9)))
    second = _runs("OH", "sen", range(1, 2))
    runs.tell(runs.save(second))
    await folds.wait()
    await folds.close()
    assert _fileless_resets("votes") == met + 1, "counted once, not at every list round"
    assert _held(tmp_path, "votes") == before, "nothing folded past the reset"
    held_runs = _held(tmp_path, "runs")
    assert all(row in held_runs for row in _sorted(first + second)), "the other table keeps folding"
    assert l3.statements == read_before, "nothing read from L3"


async def test_a_reset_naming_its_file_is_folded_from_it_never_published_empty_or_read(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a reset whose file names the clear and its rows, told to the fold and then started fresh empty at its
    own token (what a writer that reset the table does), loses the reset's rows (an empty full at the reset covering
    the reset's own file), keeps a row from before it, or reads L3 (study of unknown keys, 2026-12-02, cause 2)."""
    l3, generations = _l3(), _Generations({"votes": "inc:7", "runs": "inc:1"})
    folds = _folds(tmp_path, workers)
    await folds.start(l3, generations, changes=_Log(), version=5)
    writer = _Writer(tmp_path, _runs_schema(_NewestRun), folds)
    await writer.commit(_runs("TX", "pres", range(9, 10)))
    await writer.commit(_runs("GA", "sen", range(5, 6)))
    read_before = l3.statements["runs"]
    # one run a race: the table keeps a race's newest run
    reset_rows = _runs("NC", "gov", range(2, 3)) + _runs("NC", "sen", range(1, 2))
    # the reset commits at inc:3, its record naming its file; the fold hears it, then the writer's own empty start
    writer.tell(writer.save(reset_rows, reset=True))
    folds.start_fresh("runs", why="reset", at="inc:3")
    await folds.wait()
    assert l3.statements["runs"] == read_before, "a table this writer reset was read from L3"
    assert _held(tmp_path, "runs") == _sorted(reset_rows)
    after = _runs("OH", "gov", range(1, 2))
    await writer.commit(after)
    assert _held(tmp_path, "runs") == _sorted(reset_rows + after)
    assert l3.statements["runs"] == read_before
    await folds.close()


async def test_a_reset_naming_its_file_met_by_a_restarted_writer_is_folded_from_it_never_read_from_l3(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a writer restarting past a reset whose record names its file (the clear and the rows after it) starts
    the table fresh from L3 (a whole read of a table the file describes exactly), or folds the file over the old
    rows rather than in their place."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    log = _Log()
    await writer.commit(_votes("TX", range(500), 1))
    log.append("votes", "inc:1", writer.files[-1])
    await writer.commit(_votes("TX", range(3), 2))
    log.append("votes", "inc:2", writer.files[-1])
    await writer.folds.close()
    # a reset commits while no writer runs, its record naming its file
    reset_rows = _votes("NC", range(4), 8)
    reset = writer.save(reset_rows, reset=True)
    log.records[("votes", "inc:3")] = EpochChange(
        table="votes", token="inc:3", whole_table=True, reason=RESET_REASON, delta_file=reset
    )
    l3 = _L3({"votes": reset_rows}, {"votes": ("state", "geo_id")})
    fresh = _rebuilds("reset")
    writer.folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    await writer.folds.start(l3, _Generations({"votes": "inc:3"}), changes=log, version=6)
    await writer.folds.wait()
    after = _votes("OH", range(1), 9)
    writer.version = 6
    writer.tell(writer.save(after))
    await writer.folds.wait()
    await writer.folds.close()
    assert _rebuilds("reset") == fresh
    assert l3.statements == Counter()
    assert _held(tmp_path, "votes") == _sorted(reset_rows + after)


# --- a restarted writer re-learns its unfolded deltas (decision 24) ----------------------------------------------


async def test_a_restarted_writer_relearns_its_unfolded_deltas_from_the_epoch_log_and_folds_them_at_half(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a writer that restarts with deltas on the volume not yet folded (decision 24) does not re-learn
    exactly those from the epoch log (none already folded into a part, none it was never told), reads L3 for them, or
    folds them other than at the half-size point counted across the restart (decision 10): a writer that forgot them
    would fold late, and its part would lack their rows."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    log = _Log()

    async def commit(rows: list[dict[str, Any]]) -> str:
        file = await writer.commit(rows)
        log.append("votes", f"inc:{len(writer.files)}", file)
        return file

    await commit(
        [{"state": "TX", "geo_id": g, "votes": g * 7919 % 100003, "note": f"note-{g * 31 % 997}"} for g in range(5000)]
    )
    await commit(_votes("GA", range(3), 1))
    part = _part(tmp_path, "votes", "state:TX")
    assert part is not None and part.version == "inc:1"
    held = (tmp_path / part.whole_file).stat().st_size
    unfolded = [await commit(_votes("TX", range(1000 + step * 8, 1008 + step * 8), 2)) for step in range(3)]
    since = sum((tmp_path / file).stat().st_size for file in unfolded)
    assert since * 2 < held and _part(tmp_path, "votes", "state:TX") == part, "the deltas were meant to be pending"
    await writer.folds.close()

    # the writer restarts: a new fold, knowing nothing, re-learns from the log alone
    l3 = _L3({"votes": []}, {"votes": ("state", "geo_id")})
    writer.folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    assert await writer.folds.start(l3, _Generations({"votes": "inc:5"}), changes=log, version=6) == ()
    # the start is answered once it re-learned; the round that drops the share GA's part already holds runs after it
    await writer.folds.wait()
    assert l3.statements == Counter(), "re-learned from the epoch log, never from L3"
    assert writer.folds.unfolded == set(unfolded), "exactly the unfolded deltas"
    assert _part(tmp_path, "votes", "state:TX") == part, "not due yet across the restart"
    for step in range(3, 40):
        file = writer.save(_votes("TX", range(1000 + step * 8, 1008 + step * 8), 2))
        since += (tmp_path / file).stat().st_size
        writer.tell(file)
        await writer.folds.wait()
        now = _part(tmp_path, "votes", "state:TX")
        assert now is not None
        if since * 2 >= held:
            assert now.file != part.file and now.version == f"inc:{len(writer.files)}", f"step {step}: due, not folded"
            rows = {(row["geo_id"], row["votes"]) for row in _part_rows(tmp_path, now)}
            assert {(g, 2) for g in range(1000, 1024)} <= rows, "the re-learned deltas are folded in"
            break
        assert now.file == part.file, f"step {step}: folded at {since} bytes of a {held}-byte part"
    else:
        pytest.fail("the deltas never reached half the part")
    assert l3.statements == Counter()
    await writer.folds.close()


async def test_a_restarted_writer_relearns_a_load_whose_intent_record_its_confirmed_record_superseded(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a writer restarting past a load whose hub wrote an intent record (its file named unconfirmed, before its
    first commit) and then its confirmed record leaves the file out as unconfirmed: the load's rows, every one
    committed, would be missing from every full published after. The file's newest record says how it stands."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    log = _Log()
    first = await writer.commit(
        [{"state": "TX", "geo_id": g, "votes": g * 7919 % 100003, "note": f"note-{g * 31 % 997}"} for g in range(5000)]
    )
    log.append("votes", "inc:1", first)
    loaded = writer.save(_votes("TX", range(1000, 1008), 2))
    log.records[("votes", "inc:2")] = EpochChange(
        table="votes",
        token="inc:2",
        whole_table=True,
        prefixes=[{"state": "TX"}],
        delta_file=loaded,
        delta_file_unconfirmed=True,
        unconfirmed_writer="write-ledger.platform.hub-1",
    )
    log.records[("votes", "inc:3")] = EpochChange(
        table="votes", token="inc:3", whole_table=True, prefixes=[{"state": "TX"}], delta_file=loaded
    )
    await writer.folds.close()

    l3 = _L3({"votes": []}, {"votes": ("state", "geo_id")})
    writer.folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    assert await writer.folds.start(l3, _Generations({"votes": "inc:3"}), changes=log, version=6) == ()
    assert l3.statements == Counter()
    assert loaded in writer.folds.unfolded, "a load its confirmed record names is folded, whatever its intent said"
    await writer.folds.close()


#: a stopped load's outcome saying nothing of it landed: no row committed, no COMMIT in doubt (the hub's L3LoadOutcome)
_NOTHING_LANDED = {
    "rows_committed": 0,
    "whole_files": 0,
    "stopped_file": 0,
    "stopped_file_rows": 0,
    "rows_in_doubt": 0,
    "not_started_from": 1,
}


@pytest.mark.parametrize("confirmed_first", [False, True], ids=["relearn_first", "writer_confirmed_first"])
async def test_a_restarted_writer_never_holds_open_a_stopped_load_that_landed_nothing(
    tmp_path: Path, workers: ProcessWorkers, confirmed_first: bool
) -> None:
    """Flips if a writer restarting past a stopped load whose record says nothing of it landed (0 committed, no COMMIT
    in doubt; cobalt prod 2026-12-03) leaves its file waiting to be confirmed: every full
    then lists it open and holds the table's states back until a copy asks, though no row changed; or if it ever folds
    the request's own rows (L3 never took them), or owes a recovery for it. Either order with the writer's own empty
    confirm (before the restart, or after it, told as any confirmed file) ends the same."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    writer.write_open = False  # each commit ends its write: the full claims every file below the term but those open
    log = _Log()
    first = await writer.commit(_votes("TX", range(5), 3))
    log.append("votes", "inc:1", first)
    loaded = writer.save(_votes("TX", range(1000, 1008), 2))
    log.records[("votes", "inc:2")] = EpochChange(
        table="votes",
        token="inc:2",
        whole_table=True,
        prefixes=[{"state": "TX"}],
        delta_file=loaded,
        delta_file_unconfirmed=True,
        unconfirmed_outcome=dict(_NOTHING_LANDED),
    )
    await writer.folds.close()

    def confirm_empty() -> None:
        """the writer's answer to an ask (DeltaRecreator._confirm_empty): the file written again empty, confirmed."""
        delta = TableDelta(name="votes", types=rail_arrow_types(schema.columns), key=tuple(schema.pk_columns))
        assert write_delta_file(tmp_path, delta, Path(loaded).stem, confirmed=True) == loaded

    if confirmed_first:
        confirm_empty()
    l3 = _L3({"votes": []}, {"votes": ("state", "geo_id")})
    recovered = _recoveries("log_lost")
    writer.folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    assert await writer.folds.start(l3, _Generations({"votes": "inc:2"}), changes=log, version=6) == ()
    assert l3.statements == Counter() and _recoveries("log_lost") == recovered, "no recovery is owed for it"

    def published() -> FullTable:
        manifest = current_full_manifest(tmp_path)
        assert manifest is not None
        entry = manifest.tables["votes"]
        held = {row["geo_id"] for part in entry.parts for row in _part_rows(tmp_path, part)}
        assert not held & set(range(1000, 1008)), "none of the request's own rows is folded"
        return entry

    # a later commit's round publishes the full: the stopped load is not listed open, so it holds nothing back
    await writer.commit(_votes("GA", range(2), 4))
    assert loaded not in published().open, "nothing of it landed: nothing to hold open, before any ask"
    if not confirmed_first:
        assert loaded not in writer.folds.unfolded, "never folded: its rows never reached L3"
        # the writer confirms it later (an ask from a copy built before the rule): told as any confirmed file
        confirm_empty()
        writer.folds.confirmed("votes", file=loaded, epoch="inc:2")
        await writer.commit(_votes("GA", range(2, 3), 4))
        assert loaded not in published().open
    await writer.folds.close()


async def _landed_nothing_load(
    root: Path, workers: ProcessWorkers, held_by: str, retention: DeltaRetention, copies: CopyPositionsReader
) -> tuple[_Writer, str, str]:
    """a writer with one commit folded, then a stopped load's file whose record says nothing of it landed, held as
    ``held_by`` says: the pod's file kept for that record, heard by this process's registry, or the writer's empty
    confirm of it answering a 0.96.5 copy's ask. Returns the writer, the file and the record's epoch."""
    schema = _votes_schema()
    _first_full(root, "votes")
    writer = _Writer(
        root,
        schema,
        DeltaFolds(root, [FoldedTable.of(schema, scope=_SCOPE)], retention=retention, workers=workers, copies=copies),
    )
    writer.write_open = False
    await _one_write_each(writer, 1)
    writer.version += 1
    loaded = writer.save(_votes("TX", range(1000, 1008), 2))  # the stopped load's file: no commit of it landed
    writer.files.remove(loaded)
    stop = f"inc:{writer.count}"
    if held_by == "pod_kept":
        # kept for the hub's record, which this process's registry then hears saying nothing landed
        OWN_DELTA_SAVES.settled([loaded], landed=True, nothing_landed=True)
        assert OWN_DELTA_SAVES.record_landed_nothing(loaded, epoch=stop)
    else:
        log = _Log()
        log.records[("votes", stop)] = EpochChange(
            table="votes",
            token=stop,
            whole_table=True,
            prefixes=[{"state": "TX"}],
            delta_file=loaded,
            delta_file_unconfirmed=True,
            unconfirmed_outcome=dict(_NOTHING_LANDED),
        )
        followed = FollowedTable(
            name="votes", key=tuple(schema.pk_columns), columns=tuple(schema.columns), delta_files=True
        )
        recreator = DeltaRecreator([followed], _L3({"votes": []}, {"votes": ("state", "geo_id")}), log, root=root)
        assert await recreator.recreate("votes", loaded, stop) == "recreated", "the old copy's ask"
    return writer, loaded, stop


def _landed_nothing_deleted(retention: DeltaRetention) -> float:
    return (
        REGISTRY.get_sample_value("delta_fold_landed_nothing_deleted_total", {"table": "votes", "retention": retention})
        or 0.0
    )


@pytest.mark.parametrize("retention", ["delete", "keep"])
@pytest.mark.parametrize("held_by", ["pod_kept", "writer_confirmed_empty"])
async def test_a_file_of_a_load_that_landed_nothing_is_deleted_only_once_every_copy_is_past_its_record(
    tmp_path: Path, workers: ProcessWorkers, held_by: str, retention: DeltaRetention
) -> None:
    """Flips if a stopped load's file whose record says nothing landed (the pod's file kept for that record, or the
    writer's empty confirm of it) is deleted while a copy is not yet past the record's epoch. 0.96.6 beside 0.96.5: an
    old copy ignores the outcome, waits for the file and asks; answered ``recreated`` after the empty confirm, it reads
    the file next, and a fold round's orphan sweep in between left it missing, never asked again (it was answered), and
    holding the load's states until it restarted. Flips too if the file is never deleted once every copy is past the
    record (decision 54's rule as it stands), whatever the retention: under ``"keep"`` too (Pace's ruling, 2026-12-03:
    no row of it landed, so it is no history; kept, every failed load's file stayed on the volume for ever). And flips
    if, keeping, the fold deletes anything else: an orphan whose commit's reply was lost (it may have landed) beside
    it, or any file whose rows landed (decision 51's history)."""
    copies = SetCopies({"old": {"votes": "inc:1"}})  # a 0.96.5 copy, still waiting on the record's file
    writer, loaded, stop = await _landed_nothing_load(tmp_path, workers, held_by, retention, copies)
    # a commit whose reply was lost: it may have landed, so a record naming its file must find it
    lost = writer.save(_votes("TX", range(5), 5))
    writer.files.remove(lost)
    OWN_DELTA_SAVES.settled([lost], landed=False)
    deleted = _landed_nothing_deleted(retention)

    # fold rounds while the old copy is still behind the record: both fulls come to cover the file by its name
    await _one_write_each(writer, 3)
    assert (tmp_path / loaded).exists(), "a copy not past the record still finds the file it was answered for"
    copies.set({"old": {"votes": "inc:99"}})
    await _one_write_each(writer, 1)
    assert not (tmp_path / loaded).exists(), "deleted once every copy is past it, kept or not"
    assert _landed_nothing_deleted(retention) == deleted + 1
    assert (loaded, stop) not in OWN_DELTA_SAVES.landed_nothing, "taken by the fold"
    if retention == "keep":
        assert (tmp_path / lost).exists(), "an orphan whose commit may have landed is kept"
        assert all((tmp_path / file).exists() for file in writer.files), "every file whose rows landed is kept"
    await writer.folds.close()


@pytest.mark.parametrize("held_by", ["pod_kept", "writer_confirmed_empty"])
async def test_a_keeping_fold_judges_a_file_of_a_load_that_landed_nothing_by_the_marks_pins_only_beats_carry(
    tmp_path: Path, workers: ProcessWorkers, held_by: str
) -> None:
    """Flips if, under ``"keep"`` with the copies beating as a keeping pod's do (``CopyBeats(marks=False)``: put each
    interval and at each pin, never after a change), a failed load's file whose record says nothing of it landed is
    never deleted once every copy's beat is past the record (Pace's ruling, 2026-12-03: such beats said no marks, so
    every keeping fold judged ``missing_table`` and kept the file for ever), or is deleted while a copy's beat lags the
    record, or if a mark moved by a change is put before the copy's next interval (an L2 put a change)."""
    nats = FakeNatsClient()
    copy = CopyBeats(KVLease(nats, pod_id="reports"), copy_id="a", marks=False)
    reader = CopyBeats(KVLease(nats, pod_id="reports"))
    await copy.register()
    await copy.beat({"votes": "inc:1"})
    writer, loaded, stop = await _landed_nothing_load(tmp_path, workers, held_by, "keep", reader)
    await _one_write_each(writer, 3)
    assert (tmp_path / loaded).exists(), "a copy whose beat lags the record keeps the file"
    assert not await copy.beat({"votes": "inc:99"}, renew=False), "a pins-only beat is never put for a change"
    await _one_write_each(writer, 1)
    assert (tmp_path / loaded).exists(), "a mark not yet put lets nothing go"
    assert await copy.beat({"votes": "inc:99"}), "the interval's put says the marks"
    await _one_write_each(writer, 1)
    assert not (tmp_path / loaded).exists(), "every copy's beat past the record: deleted, kept or not"
    assert all((tmp_path / file).exists() for file in writer.files), "every file whose rows landed is kept"
    await writer.folds.close()


@pytest.mark.parametrize("held_by", ["pod_kept", "writer_confirmed_empty"])
async def test_a_keeping_fold_beside_a_0_96_5_copy_whose_beat_carries_no_marks_deletes_no_file_of_a_load_that_landed_nothing(
    tmp_path: Path, workers: ProcessWorkers, held_by: str
) -> None:
    """Flips if, under ``"keep"``, a failed load's file whose record says nothing of it landed is deleted while a 0.96.5
    keeping copy is live: its pins-only beat carries no marks (an empty beat, not a starting one), so nothing says it
    is past the record, and decision 51's amendment (rolling upgrade) rests on such a beat keeping every file
    (``missing_table``). Once that copy is gone and every copy left is past the record, the file is deleted."""
    copies = SetCopies({"old": {}, "new": {"votes": "inc:99"}})
    writer, loaded, _ = await _landed_nothing_load(tmp_path, workers, held_by, "keep", copies)
    await _one_write_each(writer, 3)
    assert (tmp_path / loaded).exists(), "a copy whose beat says no marks keeps the file"
    copies.set({"new": {"votes": "inc:99"}})
    await _one_write_each(writer, 1)
    assert not (tmp_path / loaded).exists(), "every copy left past the record: deleted"
    assert all((tmp_path / file).exists() for file in writer.files), "every file whose rows landed is kept"
    await writer.folds.close()


async def test_a_volume_error_on_the_delete_of_a_file_of_a_load_that_landed_nothing_keeps_it_for_the_next_round(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a delete the volume fails (EIO, not "not there") is read as the file gone: the fold would forget it and
    it would stay on the volume for ever, the leak a fold that keeps its files (Pace's ruling, 2026-12-03) now ends; or
    if the failure ends the fold's rounds. The file is kept and deleted at a later round once the volume answers."""
    copies = SetCopies({"old": {"votes": "inc:99"}})
    writer, loaded, _ = await _landed_nothing_load(tmp_path, workers, "pod_kept", "keep", copies)
    unlink = Path.unlink

    def failing_unlink(path: Path, missing_ok: bool = False) -> None:
        if path == tmp_path / loaded:
            raise OSError(errno.EIO, "Input/output error", str(path))
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    kept = REGISTRY.get_sample_value("delta_fold_deltas_kept_total", {"table": "votes", "why": "volume_error"}) or 0.0
    await _one_write_each(writer, 3)
    assert (tmp_path / loaded).exists(), "a delete the volume failed is no file gone"
    assert (
        REGISTRY.get_sample_value("delta_fold_deltas_kept_total", {"table": "votes", "why": "volume_error"}) or 0.0
    ) > kept
    monkeypatch.setattr(Path, "unlink", unlink)
    await _one_write_each(writer, 1)
    assert not (tmp_path / loaded).exists(), "the next round's delete, the volume answering again"
    await writer.folds.close()


class _GenerationsAsOf:
    """a writer's generation source as its start read it: ``table`` at ``token`` (read before a later record of it
    landed), every other table as ``source`` answers."""

    def __init__(self, source: EpochGenerationSource, table: str, token: str) -> None:
        self.source, self.table, self.token = source, table, token

    async def current(self, table_name: str) -> str:
        return self.token if table_name == self.table else await self.source.current(table_name)

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("a start advances nothing")


@pytest.mark.parametrize("heard_first", [False, True], ids=["relearn_first", "record_heard_first"])
async def test_a_writer_restarted_mid_load_lets_go_of_the_load_once_its_record_says_nothing_landed(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch, heard_first: bool
) -> None:
    """Flips if a writer restarted while a hub load was still running (its intent record the newest at the start's
    walk, so the file is left out waiting to be confirmed) keeps holding the file open once the hub's record says the
    load stopped with nothing landed (0 committed, no COMMIT in doubt). No copy asks for such a record, so the writer's
    confirm never comes: every full listed the file open for ever and the states it reaches were never marked current
    (one open file held its table's every state back). The writer's own registry hears the record, before or after
    the start's walk, and the fold lets
    the file go; a later restart in a new process holds nothing either."""
    bus = FakeNatsClient()
    source, reader = EpochGenerationSource(bus), EpochGenerationReader(bus)
    await source.advance_with_change("votes", [ChangedRow(ids=["TX", "0"])])
    await source.advance_with_change("runs", [ChangedRow(ids=["TX", "pres", "1"])])
    l3, folds = _l3(), _folds(tmp_path, workers)
    await folds.start(l3, source, changes=reader, version=12)
    loads = _Writer(tmp_path, _votes_schema(), folds)
    loads.version = 13
    loaded = loads.save(_votes("TX", range(1000, 1008), 2))
    # the hub's load begins: its intent record names the file unconfirmed, beside its own beat; the writer restarts
    intent = await source.advance_with_change(
        "votes",
        None,
        prefixes=[{"state": "TX"}],
        unconfirmed_delta_file=loaded,
        unconfirmed_writer="write-ledger.platform.hub-1",
    )
    await folds.close()
    registry = CollectionRegistry()

    async def stopped_with_nothing_landed() -> None:
        """the hub's record of the stopped load, heard by the writer process's own registry."""
        token = await source.advance_with_change(
            "votes",
            None,
            prefixes=[{"state": "TX"}],
            unconfirmed_delta_file=loaded,
            unconfirmed_outcome=dict(_NOTHING_LANDED),
        )
        record = await reader.change("votes", token)
        assert record is not None and record.load_outcome is not None and record.load_outcome.nothing_landed
        await registry.apply_epoch_change(record)

    folds = loads.folds = _folds(tmp_path, workers)
    if heard_first:
        # heard while the start ran: its walk read votes' generation before the hub's record landed
        await stopped_with_nothing_landed()
        assert await folds.start(l3, _GenerationsAsOf(source, "votes", intent), changes=reader, version=14) == ()
    else:
        assert await folds.start(l3, source, changes=reader, version=14) == ()
        await stopped_with_nothing_landed()

    async def current_with_nothing_open(version: int) -> None:
        """a later commit of another state, a copy asking for every state: the full lists nothing of the stopped load
        open, and every part, TX's too (the state the load's file reaches), is marked current to that commit."""
        loads.version = version
        file = loads.save(_votes("GA", range(version, version + 1), 5))
        token = await source.advance_with_change("votes", [ChangedRow(ids=["GA", str(version)])], delta_file=file)
        assert folds.fold_states("votes", frozenset({EVERY_STATE}))
        folds.committed({"votes": file}, {"votes": token}, version=version, in_flight_from=None)
        await folds.wait()
        manifest = current_full_manifest(tmp_path)
        assert manifest is not None
        assert loaded not in manifest.tables["votes"].open, "nothing of the stopped load landed: nothing held open"
        assert await _versions(tmp_path, "votes") == {token}, "every state of votes is marked current"
        assert loaded not in folds.unfolded, "never folded: its rows never reached L3"
        assert not {row["geo_id"] for row in _held(tmp_path, "votes")} & set(range(1000, 1008))

    await current_with_nothing_open(15)
    await folds.close()
    # another restart, in a new process: its own saves know nothing of the load; the walk reads the hub's record
    monkeypatch.setattr(delta_fold, "OWN_DELTA_SAVES", type(OWN_DELTA_SAVES)())
    folds = loads.folds = _folds(tmp_path, workers)
    assert await folds.start(l3, source, changes=reader, version=16) == ()
    await current_with_nothing_open(17)
    assert l3.statements == Counter({"votes": 1, "runs": 1}), "the first start's reads alone: no recovery"
    await folds.close()


def _ahead(token: str) -> str:
    """an epoch of ``token``'s incarnation far past it: a copy's beat past every record of the test."""
    parsed = split_generation_token(token)
    assert parsed is not None
    return f"{parsed[0]}:{parsed[1] + 1_000_000}"


@pytest.mark.parametrize("retention", ["delete", "keep"])
@pytest.mark.parametrize("path", ["walk_reads_the_stop", "walk_after_the_stop_was_heard", "let_go_after_the_walk"])
async def test_a_stopped_load_s_file_a_restarted_writer_leaves_out_is_deleted_once_every_copy_is_past_its_record(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch, path: str, retention: DeltaRetention
) -> None:
    """Flips if the file of a stopped load whose record says nothing of it landed is never deleted, whatever the
    retention (``"keep"`` too: Pace's ruling, 2026-12-03, no row of it landed so it is no history), when a
    restarted writer left it out (its start's walk read the stop record, or its registry heard it first) or let it go
    after the walk (heard after): no path doomed such a file, the orphan sweep is ruled out on purpose (a copy older
    than 0.96.6 may still read it), so every writer restart during a stopped load left its file on the volume for
    ever. Doomed at the stop record's epoch, it is kept while a copy is behind that record and deleted once every copy
    is past it, as a file heard so in steady state is."""
    bus = FakeNatsClient()
    source, reader = EpochGenerationSource(bus), EpochGenerationReader(bus)
    await source.advance_with_change("votes", [ChangedRow(ids=["TX", "0"])])
    runs_head = await source.advance_with_change("runs", [ChangedRow(ids=["TX", "pres", "1"])])
    copies = SetCopies()

    def folds_made() -> DeltaFolds:
        return DeltaFolds(
            tmp_path,
            [FoldedTable.of(_votes_schema(), scope=_SCOPE), FoldedTable.of(_runs_schema(_NewestRun), scope=_SCOPE)],
            retention=retention,
            copies=copies,
            workers=workers,
        )

    l3, folds = _l3(), folds_made()
    await folds.start(l3, source, changes=reader, version=12)
    loads = _Writer(tmp_path, _votes_schema(), folds)
    loads.version = 13
    loaded = loads.save(_votes("TX", range(1000, 1008), 2))
    intent = await source.advance_with_change(
        "votes",
        None,
        prefixes=[{"state": "TX"}],
        unconfirmed_delta_file=loaded,
        unconfirmed_writer="write-ledger.platform.hub-1",
    )
    await folds.close()
    # an old copy still behind the stop record: it may yet read the file
    copies.set({"old": {"votes": intent, "runs": _ahead(runs_head)}})
    registry = CollectionRegistry()

    async def stopped(*, heard: bool) -> str:
        """the hub's record of the stopped load; ``heard``: by the writer process's own registry."""
        token = await source.advance_with_change(
            "votes",
            None,
            prefixes=[{"state": "TX"}],
            unconfirmed_delta_file=loaded,
            unconfirmed_outcome=dict(_NOTHING_LANDED),
        )
        if heard:
            record = await reader.change("votes", token)
            assert record is not None
            await registry.apply_epoch_change(record)
        return token

    folds = loads.folds = folds_made()
    if path == "walk_reads_the_stop":
        # a new process: nothing heard; the walk reads the stop record as the file's newest
        stop = await stopped(heard=False)
        monkeypatch.setattr(delta_fold, "OWN_DELTA_SAVES", type(OWN_DELTA_SAVES)())
        assert await folds.start(l3, source, changes=reader, version=14) == ()
    elif path == "walk_after_the_stop_was_heard":
        stop = await stopped(heard=True)
        assert await folds.start(l3, _GenerationsAsOf(source, "votes", intent), changes=reader, version=14) == ()
    else:
        assert await folds.start(l3, source, changes=reader, version=14) == ()
        stop = await stopped(heard=True)

    async def commit(version: int) -> None:
        """a later commit of another state, its write ended: each publishes a full that covers the file by its name."""
        loads.version = version
        file = loads.save(_votes("GA", range(version, version + 1), 5))
        token = await source.advance_with_change("votes", [ChangedRow(ids=["GA", str(version)])], delta_file=file)
        folds.committed({"votes": file}, {"votes": token}, version=version, in_flight_from=None)
        await folds.wait()

    for version in (15, 16, 17):
        await commit(version)
    assert (tmp_path / loaded).exists(), "a copy not past the stop record still finds the file"
    assert loaded not in folds.unfolded, "never folded: its rows never reached L3"
    copies.set({"old": {"votes": _ahead(stop), "runs": _ahead(runs_head)}})
    await commit(18)
    assert not (tmp_path / loaded).exists(), "deleted once every copy is past it, kept or not"
    assert not {row["geo_id"] for row in _held(tmp_path, "votes")} & set(range(1000, 1008))
    await folds.close()


# --- a folded table keyed without its state (decision 27: the state in a row column its markers carry) ----------


def _results_schema() -> TableSchema:
    """AP results as reports keeps them: keyed by the race, whose codes have no single shape a state can be read from;
    the state in a row column outside the key, which every delete marker carries (``delta_scope``)."""
    return TableSchema(
        name="results",
        primary_key=("office_key", "candidate"),
        columns=[
            Column("office_key", STRING_TYPE),
            Column("candidate", STRING_TYPE),
            Column("join_state_code", STRING_TYPE),
            Column("votes", BIGINT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
        delta_scope="join_state_code",
    )


def _results(state: str, race: str, candidates: range, votes: int) -> list[dict[str, Any]]:
    return [{"office_key": race, "candidate": f"c{c}", "join_state_code": state, "votes": votes} for c in candidates]


async def test_a_table_keyed_without_its_state_files_a_delete_marker_under_the_state_it_carries(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a table keyed without its state (AP results, keyed by office_key, the state in join_state_code) cannot
    be folded per state by that row column: each state one part holding every race of it (from deltas and from the
    rebuild's rows), and a delete marker (its key and the state the writer named) folded into that state's part and
    no other (decision 27); or if a scope column outside the key that the markers do not carry is accepted."""
    schema = _results_schema()
    scope = ("join_state_code", "state:")
    races = {"VA-S": "VA", "X12": "VA", "GA-S": "GA"}  # race codes of no one shape: the state is the row's
    l3 = _L3(
        {"results": [row for race, state in races.items() for row in _results(state, race, range(2), 1)]},
        {"results": ("office_key", "candidate")},
    )
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=scope)], retention="delete", copies=NO_COPIES, workers=workers
    )
    assert await folds.start(l3, _Generations({"results": "inc:0"}), changes=_Log(), version=5) == ("results",)
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None
    assert sorted(p.scope or "" for p in manifest.tables["results"].parts) == ["state:GA", "state:VA"]
    va = _part(tmp_path, "results", "state:VA")
    assert va is not None and va.rows == 4, "both of Virginia's races in its one part"
    writer = _Writer(tmp_path, schema, folds)
    await writer.commit(_results("VA", "VA-S", range(2, 40), 3) + _results("VA", "X12", range(2, 40), 3))
    ga_before = _part(tmp_path, "results", "state:GA")
    await writer.commit(deletes=[("VA-S", "c0"), ("X12", "c1")], delete_scope="VA")
    await writer.commit(_results("VA", "X12", range(40, 200), 4))
    va = _part(tmp_path, "results", "state:VA")
    assert va is not None
    held = {(row["office_key"], row["candidate"]) for row in _part_rows(tmp_path, va)}
    assert ("VA-S", "c0") not in held and ("X12", "c1") not in held, "each marker folded under the state it carries"
    assert ("VA-S", "c1") in held and ("X12", "c199") in held
    assert all(races[race] == "VA" for race, _ in held)
    assert _part(tmp_path, "results", "state:GA") == ga_before, "no other state's part is touched"
    await folds.close()
    unmarked = dataclasses.replace(schema, delta_scope=None)
    with pytest.raises(ValueError, match="must be a key column"):
        FoldedTable.of(unmarked, scope=scope)


# --- a lost epoch log is recovered by key, never read whole (decision 28) ----------------------------------------


def _bound_keys(statement: tuple[str, tuple[Any, ...], int]) -> list[tuple[Any, Any]]:
    """the (state, geo_id) keys a keyed statement on :class:`_KeyedL3` bound, however the helper bound them."""
    sql, params, _ = statement
    return list(zip(bound_values(sql, params, 1), bound_values(sql, params, 2), strict=True))


class _KeyedL3(ThreadedDuckDB):
    """L3 as a DuckDB, keeping every statement it answers and the rows each answered: a recovery's reads are keyed by
    the leftover files' keys and prefixes, never the table whole."""

    def __init__(self, rows: Sequence[Mapping[str, Any]]) -> None:
        conn = duckdb.connect()
        conn.execute(
            "CREATE TABLE votes (state VARCHAR, geo_id BIGINT, votes BIGINT, note VARCHAR, PRIMARY KEY (state, geo_id))"
        )
        held = pa.Table.from_pylist(
            [{column: row.get(column) for column in ("state", "geo_id", "votes", "note")} for row in rows],
            schema=pa.schema(
                [("state", pa.string()), ("geo_id", pa.int64()), ("votes", pa.int64()), ("note", pa.string())]
            ),
        )
        conn.register("held", held)
        conn.execute("INSERT INTO votes SELECT * FROM held")
        conn.unregister("held")
        super().__init__(conn)
        self.db = conn
        self.statements: list[tuple[str, tuple[Any, ...], int]] = []

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        rows = await super().fetch(query, *params)
        self.statements.append((query, params, len(rows)))
        return rows

    async def fetch_arrow(
        self, query: str, /, *params: Any, types: Mapping[str, Any] | None, size: int | None = None
    ) -> Any:
        rows = await super().fetch_arrow(query, *params, types=types, size=size)
        self.statements.append((query, params, rows.num_rows))
        return rows

    def held(self) -> list[dict[str, Any]]:
        columns = ("state", "geo_id", "votes", "note")
        held = self.db.execute("SELECT state, geo_id, votes, note FROM votes").fetchall()
        return _sorted([dict(zip(columns, row, strict=True)) for row in held])


def _recoveries(why: str) -> float:
    labels = {"table": "votes", "why": why, "outcome": "recovered"}
    return REGISTRY.get_sample_value("delta_fold_recoveries_total", labels) or 0.0


def _rebuilds(why: str) -> float:
    labels = {"table": "votes", "why": why, "outcome": "rebuilt"}
    return REGISTRY.get_sample_value("delta_fold_rebuilds_total", labels) or 0.0


def _no_whole_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """fail the test at the writer's whole read of a table (declared cold start or schema change), wherever made."""

    def refused(value: Any, *, kind: str, **_: Any) -> Any:
        raise AssertionError(f"a whole read of L3 ({kind}) where only keyed reads belong")

    monkeypatch.setattr(delta_fold, "whole_read", refused)


async def test_a_lost_log_is_recovered_from_the_leftover_files_keys_read_from_l3_by_key(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a writer restarting with its epoch log lost (decision 28) reads L3 whole, drops its full, or reads any
    row from L3 but those the delta files left on the volume name; or if the recovered full is not what L3 holds. The
    leftovers: unfolded updates and a delete of TX, a load that replaced GA's rows (a file clearing the prefix, read by
    a key-led read of it), and a file whose commit never landed (its rows read back as L3 has them, its new key a
    delete marker). The full is kept (NC, which no leftover names, keeps its part file), every key and prefix read in
    one keyed statement each, the result equals L3, the leftovers are deleted, and the recovery is counted."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    l3: dict[tuple[str, int], dict[str, Any]] = {}

    async def commit(rows: list[dict[str, Any]] = [], **kwargs: Any) -> str:  # noqa: B006 -- never mutated
        file = await writer.commit(rows, **kwargs)
        for row in rows:
            l3[(row["state"], row["geo_id"])] = {**l3.get((row["state"], row["geo_id"]), {}), **row}
        for state, geo_id in kwargs.get("deletes", ()):
            l3.pop((state, geo_id), None)
        return file

    await commit(
        [{"state": "TX", "geo_id": g, "votes": g * 7919 % 100003, "note": f"note-{g * 31 % 997}"} for g in range(5000)]
    )
    await commit(_votes("GA", range(1, 400), 7))
    await commit(_votes("NC", range(1, 400), 1))
    nc = _part(tmp_path, "votes", "state:NC")
    assert nc is not None
    leftovers = [
        await commit(_votes("TX", range(1000, 1008), 2)),
        await commit(deletes=[("TX", 5)]),
    ]
    # a load that replaced GA's rows, its prefix cleared then the export's rows, committed as the writer died: its
    # files are on the volume, never told to the fold
    writer.count += 1
    cleared = TableDelta(name="votes", types=rail_arrow_types(schema.columns), key=("state", "geo_id"))
    cleared.clears([{"state": "GA"}])
    leftovers.append(write_delta_file(tmp_path, cleared, versioned_write_id(writer.version, f"w{writer.count:04d}")))
    writer.files.append(leftovers[-1])
    leftovers.append(writer.save(_votes("GA", range(500, 503), 9)))
    for key in [key for key in l3 if key[0] == "GA"]:
        l3.pop(key)
    l3.update({(row["state"], row["geo_id"]): row for row in _votes("GA", range(500, 503), 9)})
    # saved before a commit that never landed: L3 never took its rows
    leftovers.append(
        writer.save([{"state": "TX", "geo_id": 7, "votes": -1, "note": "never"}, *_votes("TX", range(9999, 10000), 5)])
    )
    assert all((tmp_path / file).exists() for file in leftovers), "none folded yet"
    await writer.folds.close()

    named = {
        (change.row["state"], change.row["geo_id"])
        for file in leftovers
        for change in read_delta_file(tmp_path / file).changes
    }
    # the writer restarts with the epoch log gone: nothing names the files left on the volume
    _no_whole_read(monkeypatch)
    before, rebuilt_before = _recoveries("log_lost"), _rebuilds("cold_start")
    reader = _KeyedL3(list(l3.values()))
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    token = f"inc:{len(writer.files)}"
    assert await folds.start(reader, _Generations({"votes": token}), changes=_Log(), version=6) == ("votes",)

    assert _recoveries("log_lost") == before + 1 and _rebuilds("cold_start") == rebuilt_before
    keyed = sorted(named - {key for key in named if key[0] == "GA"})
    (by_key, by_prefix) = reader.statements
    # each key column's values bound as an array (twice: the key's index is read by them)
    assert sorted(_bound_keys(by_key)) == sorted((s, str(g)) for s, g in keyed), (
        "one statement naming exactly the leftover files' keys outside a cleared prefix"
    )
    assert by_key[2] == sum(1 for key in keyed if key in l3), "it answered the keys L3 holds, no other row"
    assert by_prefix[1][0] == ["GA"] and by_prefix[2] == 3, "the cleared prefix read by a key-led read of it alone"
    assert all('"votes"' in sql and "WHERE" in sql for sql, _, _ in reader.statements)
    assert _held(tmp_path, "votes") == reader.held(), "the recovered full is what L3 holds"
    current = current_full_manifest(tmp_path)
    assert current is not None and current.term == 6
    assert all(part.version == token for part in current.tables["votes"].parts)
    assert _volume_bytes() == _full_size(tmp_path), "the recovered full's bytes, from the recovery's worker"
    assert _part(tmp_path, "votes", "state:NC") == FullPart("state:NC", nc.file, token, nc.rows, nc.fingerprint), (
        "NC's part is kept, its fingerprint with it"
    )
    # deleted once the current and the previous full both cover them (decision 54): one later write's full
    assert all((tmp_path / file).exists() for file in leftovers), "kept until a later full covers them too"
    await _a_full_later(writer, folds, version=6, token=f"inc:{len(writer.files) + 1}")
    assert not any((tmp_path / file).exists() for file in leftovers), "the leftover files are deleted"
    assert not folds.unfolded
    # folding resumes on the recovered full
    folds.committed(
        {"votes": writer.save(_votes("TX", range(1000, 1004), 3))},
        {"votes": f"inc:{len(writer.files)}"},
        version=6,
        in_flight_from=None,
    )
    await folds.wait()
    assert len(reader.statements) == 2, "a commit after the recovery reads nothing"
    await folds.close()


async def test_a_lost_log_with_a_reset_left_on_the_volume_is_recovered_by_key_under_the_reset_s_clear(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a writer restarting with its epoch log lost (decision 28) fails to recover a table whose leftover files
    hold a reset of it (3tears ``reset_table``: the clear, the one empty prefix, then the reset's rows), as a fresh
    process that was never told the reset meets it (cobalt dev 2026-12-11, twelve reports tables after a data reset,
    each owed ``log_lost``: ``ValueError: a key batch names at least one key column``, the empty prefix read as a
    prefix of L3, every try); or if it reads L3 whole or under the clear, reads a key only a file before the reset
    named, or leaves the full other than L3: the reset's rows and the commit after it, every earlier row gone."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    await writer.commit(_votes("TX", range(5), 1))
    await writer.commit(_votes("GA", range(3), 2))
    reset_rows, later_rows = _votes("NC", range(4), 8), _votes("OH", range(2), 9)
    # committed as the writer died, never told to the fold: an update of TX, the reset, then a commit after it
    writer.save(_votes("TX", range(2), 3))
    writer.save(reset_rows, reset=True)
    writer.save(later_rows)
    await writer.folds.close()

    _no_whole_read(monkeypatch)
    before, failed = _recoveries("log_lost"), _failed_recoveries()
    reader = _KeyedL3([*reset_rows, *later_rows])
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    token = f"inc:{len(writer.files)}"
    recovered = await folds.start(reader, _Generations({"votes": token}), changes=_Log(), version=6)

    assert _failed_recoveries() == failed, "the recovery read the reset's clear as a prefix of L3"
    assert recovered == ("votes",)
    assert _recoveries("log_lost") == before + 1
    assert _held(tmp_path, "votes") == _sorted([*reset_rows, *later_rows]), "the reset's rows and the commit after it"
    _no_whole_table_read(reader)
    bound = {key for statement in reader.statements if '"votes"' in statement[0] for key in _bound_keys(statement)}
    assert bound == {(row["state"], str(row["geo_id"])) for row in [*reset_rows, *later_rows]}, (
        "the keys written at or after the reset, by key; none only a file before it named (the clear holds them)"
    )
    await folds.close()


def _owed_clear(root: Path, schema: TableSchema) -> str:
    """an owed ``cleared`` file of ``schema``'s table on the volume, as its owner writes one from a restored or lost
    write's reset record: the clear alone, under the owed name (``owed-<uuid7 hex>``), which carries no version."""
    name = owed_delta_file_name(schema.name)
    delta = TableDelta(name=schema.name, types=rail_arrow_types(schema.columns), key=tuple(schema.pk_columns))
    delta.clears_table()
    written = write_delta_file(root, delta, Path(name).stem)
    assert written == name and delta_files.delta_file_version(written) is None, "the owed name carries no version"
    return written


def _reset_record(table: str, token: str, owed: str) -> EpochChange:
    return EpochChange(
        table=table,
        token=token,
        whole_table=True,
        reason=RESET_REASON,
        delta_file=owed,
        delta_file_unconfirmed=True,
        delta_file_owed="cleared",
    )


async def test_a_lost_log_with_a_reset_s_owed_clear_past_the_full_is_recovered_with_the_clear_first(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a writer restarting with a table owed a recovery (decision 28: its log walk past the full names a
    record naming no file) fails to recover it when its leftover files hold a reset's owed ``cleared`` file, named
    ``owed-<uuid7 hex>`` and so carrying no version (cobalt dev 2026-12-12, seven lsf tables after a report set's
    reset: ``a reset's clear in a delta file of the older, unversioned name`` every try, 390 ERROR lines in 15
    minutes); or if it reads L3 whole, or leaves the full other than L3: the rows written after the reset, every row
    the full held before it gone. The log's walk past the full names the reset, so its clear goes first and every
    leftover key is read by key."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    await writer.commit(_votes("TX", range(5), 1))
    await writer.commit(_votes("GA", range(3), 2))
    # the reset, then a restored record naming no file, then a commit after it the writer died before telling
    owed = _owed_clear(tmp_path, schema)
    later_rows = _votes("NC", range(4), 8)
    later = writer.save(later_rows)
    await writer.folds.close()
    log = _Log()
    log.append("votes", "inc:2", writer.files[1])
    log.records[("votes", "inc:3")] = _reset_record("votes", "inc:3", owed)
    log.records[("votes", "inc:4")] = _restored_record("votes", "inc:4")
    log.append("votes", "inc:5", later)

    _no_whole_read(monkeypatch)
    before, failed = _recoveries("log_lost"), _failed_recoveries()
    reader = _KeyedL3(later_rows)
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    recovered = await folds.start(reader, _Generations({"votes": "inc:5"}), changes=log, version=6)

    assert _failed_recoveries() == failed, "the recovery refused the reset's owed clear"
    assert recovered == ("votes",)
    assert _recoveries("log_lost") == before + 1
    assert _held(tmp_path, "votes") == _sorted(later_rows), "the rows after the reset alone"
    _no_whole_table_read(reader)
    await folds.close()


async def test_a_restart_over_a_reset_s_owed_clear_the_full_holds_recovers_and_clears_nothing(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a writer restarting with a table owed a recovery (decision 28) refuses, or applies, a reset's owed
    ``cleared`` file whose record the full already holds: cobalt dev 2026-12-12, a cold start after a hub reset
    published lsf_projections' full AT the reset record (11:14:06.708Z, ``:702921``; 12:21:52.945Z, ``:711043``), the
    list walk wrote the owed clear for that same record 0.9 s later, and every later recovery refused it once a minute,
    ``failed_in_a_row`` 20 and rising, through a pod roll. The log's complete walk past the full's floor does not name
    it, so its record is at or below the floor: nothing is read for it and its clear wipes none of the rows the full
    holds; the rows written after the floor are read by key."""
    schema = _votes_schema()
    # the cold start's full, at the reset record (inc:0, no rows), and the owed clear the list walk wrote for it
    writer = _writer(tmp_path, schema, workers)
    owed = _owed_clear(tmp_path, schema)
    await writer.commit(_votes("TX", range(5), 1))
    await writer.commit(_votes("GA", range(3), 2))
    held_before = _held(tmp_path, "votes")
    later_rows = _votes("NC", range(4), 8)
    later = writer.save(later_rows)
    await writer.folds.close()
    log = _Log()
    log.records[("votes", "inc:0")] = _reset_record("votes", "inc:0", owed)
    log.append("votes", "inc:1", writer.files[0])
    log.append("votes", "inc:2", writer.files[1])
    # a log restore's record past the floor (it names no file by design): the start owes the recovery (log_lost). A
    # write naming no file that no restore wrote holds the full instead (owner, 2026-12-14)
    log.records[("votes", "inc:3")] = _restored_record("votes", "inc:3")
    log.append("votes", "inc:4", later)

    _no_whole_read(monkeypatch)
    before, failed = _recoveries("log_lost"), _failed_recoveries()
    reader = _KeyedL3([*held_before, *later_rows])
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    recovered = await folds.start(reader, _Generations({"votes": "inc:4"}), changes=log, version=6)

    assert _failed_recoveries() == failed, "the recovery refused an owed clear the full holds"
    assert recovered == ("votes",)
    assert _recoveries("log_lost") == before + 1
    assert _held(tmp_path, "votes") == _sorted([*held_before, *later_rows]), "nothing the full held was cleared"
    _no_whole_table_read(reader)
    await folds.close()


async def test_a_lost_log_s_recovery_leaves_out_an_owed_clear_a_complete_walk_does_not_name(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a recovery applies a reset's owed ``cleared`` file (no version in its name) that the log's complete
    walk past the full, of the full's incarnation, does not name: its record is then at or below the floor (an owed
    file is only written from its record), so the full holds it, and its whole clear would wipe the rows the full
    holds; or if the recovery refuses it, which left the table's recovery failing for good (cobalt dev 2026-12-12).
    The full keeps every row it held and gains the later commit's, read by key."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    await writer.commit(_votes("TX", range(5), 1))
    kept_rows = _votes("GA", range(3), 2)
    await writer.commit(kept_rows)
    held_before = _held(tmp_path, "votes")
    _owed_clear(tmp_path, schema)
    later_rows = _votes("NC", range(4), 8)
    later = writer.save(later_rows)
    await writer.folds.close()
    log = _Log()
    log.append("votes", "inc:2", writer.files[1])
    log.records[("votes", "inc:3")] = _restored_record("votes", "inc:3")
    log.append("votes", "inc:4", later)

    _no_whole_read(monkeypatch)
    failed = _failed_recoveries()
    reader = _KeyedL3([*held_before, *later_rows])
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    recovered = await folds.start(reader, _Generations({"votes": "inc:4"}), changes=log, version=6)

    assert _failed_recoveries() == failed, "the recovery refused an owed clear the full holds"
    assert recovered == ("votes",)
    assert _held(tmp_path, "votes") == _sorted([*held_before, *later_rows]), "no stale clear applied"
    _no_whole_table_read(reader)
    await folds.close()


@pytest.mark.parametrize("walk", ["incomplete", "other_incarnation"])
async def test_a_lost_log_s_recovery_refuses_an_owed_clear_the_log_cannot_place(
    tmp_path: Path,
    workers: ProcessWorkers,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    walk: str,
) -> None:
    """Flips if a recovery applies, or leaves out as held, a reset's owed ``cleared`` file (no version in its name)
    when the log cannot place it: the walk past the full is not complete (a record missing), or the log is of another
    incarnation than the full's. Nothing then says the full holds the reset, and a stale whole clear would wipe its
    rows (the full is left as it was, the recovery refused, as before); or if each try's one ERROR line stops saying
    how many tries failed in a row, so a stuck table reads as stuck."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    await writer.commit(_votes("TX", range(5), 1))
    kept_rows = _votes("GA", range(3), 2)
    await writer.commit(kept_rows)
    held_before = _held(tmp_path, "votes")
    _owed_clear(tmp_path, schema)
    later = writer.save(_votes("NC", range(4), 8))
    await writer.folds.close()
    log = _Log()
    log.append("votes", "inc:2", writer.files[1])
    if walk == "incomplete":
        # inc:3 is missing: the walk past the floor is not complete
        log.append("votes", "inc:4", later)
        generation = "inc:4"
    else:
        log.append("votes", "other:1", later)
        generation = "other:1"

    _no_whole_read(monkeypatch)
    failed = _failed_recoveries()
    reader = _KeyedL3(_votes("NC", range(4), 8))
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(schema, scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        retry_waits=(0.01, 0.01),
    )
    caplog.set_level(logging.ERROR, logger=delta_fold.__name__)
    await folds.start(reader, _Generations({"votes": generation}), changes=log, version=6)
    await _until(lambda: _failed_recoveries() >= failed + 3, "refused at each try, never applied")

    assert _held(tmp_path, "votes") == held_before, "the full is left as it was: no stale clear applied"
    said = [
        record
        for record in caplog.records
        if record.getMessage().startswith("a recovery of a table's full by key failed")
    ]
    assert [record.extra_data["failed_in_a_row"] for record in said[:3]] == [1, 2, 3]  # type: ignore[attr-defined]
    await folds.close()


async def test_a_lost_log_s_recovery_reads_only_the_files_its_kept_full_does_not_cover_never_the_kept_history(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a recovery after a lost epoch log (decision 28) reads a delta file its kept full covers by name
    (decision 53: below the full's version claim and not listed open), so a writer that keeps every delta (decision 51)
    rereads its whole history at every loss and a damaged old file fails the recovery every time. Many versioned
    files are kept below the claim, the oldest damaged; the recovery reads exactly the files at or above the claim and
    the ones listed open (the keys bound are theirs alone), skips the rest unopened, and succeeds."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers, retention="keep")
    l3: dict[tuple[str, int], dict[str, Any]] = {}
    # a part many times a delta's size, so the later small deltas stay pending, unfolded: listed open
    writer.version = 2
    big: list[dict[str, Any]] = [
        {"state": "TX", "geo_id": g, "votes": g * 7919 % 100003, "note": f"n{g * 31 % 997}"} for g in range(5000)
    ]
    await writer.commit(big)
    l3.update({(row["state"], row["geo_id"]): row for row in big})
    kept: list[str] = []
    for index in range(12):
        writer.version = 3 + index  # one write each, as each load of the night is
        # two small TX deltas first, too small to fold beside TX's part, then GA's, which fold at their own pace
        rows = (
            _votes("TX", range(9000 + index, 9001 + index), 1)
            if index < 2
            else _votes("GA", range(index * 40, index * 40 + 40), index)
        )
        kept.append(await writer.commit(rows))
        l3.update({(row["state"], row["geo_id"]): row for row in rows})
    current = current_full_manifest(tmp_path)
    assert current is not None
    entry = current.tables["votes"]
    assert entry.folded_below is not None and entry.folded_below >= 7, "the claim: below the write told at its publish"
    assert all(delta_files.delta_file_version(file) is not None for file in writer.files), "named by their versions"
    covered = [file for file in writer.files if entry.covers(file)]
    unread = [file for file in writer.files if not entry.covers(file)]
    assert len(covered) >= 5 and kept[-1] in unread, "the newest write's file is never claimed, nor any open one"
    assert set(entry.open) <= set(unread) and entry.open, "the small TX deltas pending a fold are listed open"
    # the writer dies with a load of write 15 saved, never told; the oldest covered file is damaged on the volume
    writer.version = 15
    died = writer.save(_votes("NC", range(3), 5))
    l3.update({(row["state"], row["geo_id"]): row for row in _votes("NC", range(3), 5)})
    # a file a full names as its part (decision 16) is the full's own, read by any fold: the damaged one is history only
    history = [file for file in covered if file not in current.files()]
    assert len(history) >= 5
    damaged = tmp_path / history[0]
    raw = bytearray(await asyncio.to_thread(damaged.read_bytes))
    raw[len(raw) // 2] ^= 0x5A
    damaged.write_bytes(bytes(raw))
    await writer.folds.close()

    _no_whole_read(monkeypatch)
    before, failed = (
        _recoveries("log_lost"),
        REGISTRY.get_sample_value(
            "delta_fold_recoveries_total", {"table": "votes", "why": "log_lost", "outcome": "failed"}
        )
        or 0.0,
    )
    reader = _KeyedL3(list(l3.values()))
    folds = DeltaFolds(tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="keep", workers=workers)
    assert await folds.start(
        reader, _Generations({"votes": f"inc:{len(writer.files)}"}), changes=_Log(), version=16
    ) == ("votes",), "recovered despite the damaged old file"
    assert _recoveries("log_lost") == before + 1
    assert (
        REGISTRY.get_sample_value(
            "delta_fold_recoveries_total", {"table": "votes", "why": "log_lost", "outcome": "failed"}
        )
        or 0.0
    ) == failed
    expected = {
        (change.row["state"], str(change.row["geo_id"]))
        for file in [*unread, died]
        for change in read_delta_file(tmp_path / file).changes
    }
    (by_key,) = reader.statements
    assert sorted(_bound_keys(by_key)) == sorted(expected), (
        "exactly the keys of the files the kept full does not cover, and of the one never told"
    )
    assert _held(tmp_path, "votes") == reader.held(), "the recovered full is what L3 holds"
    assert all((tmp_path / file).exists() for file in writer.files), "kept: no delta file deleted"
    recovered = current_full_manifest(tmp_path)
    assert recovered is not None and recovered.tables["votes"].folded_below == 16
    assert recovered.tables["votes"].covers(died), "the recovery's full covers the file it read"
    await folds.close()


async def test_a_keys_only_file_is_recovered_by_key_and_never_folded_as_rows(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a restarted writer folds a keys-only file (lost-write recovery's: keys without their rows) as rows, a
    row of nulls a key, or reads L3 for more than its keys: the record naming it is recovered by key (decision 28's
    path), the keys' current rows read from L3 by key, a key gone from L3 a delete, an unchanged key read back as it
    was. Counted ``keys_only_file``; the full equals L3; no whole read."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    l3: dict[tuple[str, int], dict[str, Any]] = {}
    log = _Log()
    rows: list[dict[str, Any]] = [{"state": "TX", "geo_id": g, "votes": g, "note": f"n{g}"} for g in range(50)]
    first = await writer.commit(rows)
    log.append("votes", "inc:1", first)
    l3.update({(row["state"], row["geo_id"]): dict(row) for row in rows})
    # a dead writer's commit: L3 holds it, its advance was lost; recovery names its keys (one more than moved)
    l3[("TX", 3)] = {**l3[("TX", 3)], "votes": 333}
    l3.pop(("TX", 4))
    # the keys-only file as its one writer makes it: the table's owner, writing an owed file of listed keys
    named = await keys_only_file(tmp_path, FollowedTable.of(schema), [("TX", "3"), ("TX", "4"), ("TX", "5")])
    log.records[("votes", "inc:2")] = EpochChange(
        table="votes", token="inc:2", keys_unknown=True, delta_file=named, delta_file_keys_only=True
    )
    await writer.folds.close()

    _no_whole_read(monkeypatch)
    before = _recoveries("keys_only_file")
    reader = _KeyedL3(list(l3.values()))
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    await folds.start(reader, _Generations({"votes": "inc:2"}), changes=log, version=6)
    await folds.wait()

    assert _recoveries("keys_only_file") == before + 1
    assert _held(tmp_path, "votes") == reader.held(), "the recovered full is what L3 holds"
    assert all(row["votes"] is not None and row["note"] is not None for row in _held(tmp_path, "votes"))
    (by_key,) = reader.statements
    assert sorted(_bound_keys(by_key)) == [("TX", "3"), ("TX", "4"), ("TX", "5")], "exactly its keys, by key"
    await folds.close()


async def test_a_new_incarnation_is_recovered_by_key_and_never_read_whole(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a commit of a new incarnation of a table's generation (its store replaced: the log lost) is refused by
    every round, or recovered other than by key (decision 28): the full kept, the unfolded delta of the old log read
    back by its keys, the parts current to the new incarnation, later commits folded onto them; and the same for a
    writer restarting onto a new incarnation."""
    _no_whole_read(monkeypatch)
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    rows = [
        {"state": "TX", "geo_id": g, "votes": g * 7919 % 100003, "note": f"note-{g * 31 % 997}"} for g in range(5000)
    ]
    await writer.commit(rows)
    pending = await writer.commit(_votes("TX", range(3), 3))
    assert writer.folds.unfolded == {pending}
    held = {(row["state"], row["geo_id"]): row for row in rows + _votes("TX", range(3), 3)}
    reader = _KeyedL3(list(held.values()))
    generations = _Generations({"votes": "new:1"})
    await writer.folds.close()
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    log = _Log()
    for index, file in enumerate(writer.files):
        log.append("votes", f"inc:{index + 1}", file)
    before = _recoveries("new_incarnation")
    # a writer restarting onto the new incarnation: the full's version names a log no record orders
    assert await folds.start(reader, generations, changes=log, version=6) == ("votes",)
    assert _recoveries("new_incarnation") == before + 1
    ((sql, params, answered),) = reader.statements
    assert sorted(bound_values(sql, params, 2)) == ["0", "1", "2"] and answered == 3, (
        "the leftover delta's three keys, read by key"
    )
    current = current_full_manifest(tmp_path)
    assert current is not None and current.tables["votes"].version == "new:1"
    assert all(part.version == "new:1" for part in current.tables["votes"].parts)
    assert _held(tmp_path, "votes") == reader.held()
    # deleted once the current and the previous full both cover them (decision 54): one later write's full
    await _a_full_later(writer, folds, version=6, token="new:2")
    reader.db.execute("INSERT INTO votes VALUES ('Z6', 0, 0, 'n')")  # L3 took that write too
    assert not (tmp_path / pending).exists()
    # a commit of yet another incarnation during the run: recovered the same way, before it is folded
    reader.db.execute("UPDATE votes SET votes = 77 WHERE geo_id = 4")
    generations.tokens["votes"] = "again:1"
    later = writer.save([{"state": "TX", "geo_id": 4, "votes": 77}], written=["votes"])
    folds.committed({"votes": later}, {"votes": "again:1"}, version=6, in_flight_from=None)
    await folds.wait()
    assert _recoveries("new_incarnation") == before + 2
    assert _bound_keys(reader.statements[-1]) == [("TX", "4")], "the new incarnation's delta read back by its one key"
    current = current_full_manifest(tmp_path)
    assert current is not None and current.tables["votes"].version == "again:1"
    assert _held(tmp_path, "votes") == reader.held()
    # a later commit of that incarnation folds onto the recovered parts with no read
    reads = len(reader.statements)
    folds.committed(
        {"votes": writer.save(_votes("NC", range(3, 400), 9))}, {"votes": "again:2"}, version=6, in_flight_from=None
    )
    await folds.wait()
    assert len(reader.statements) == reads
    assert {(row["state"], row["geo_id"]) for row in _held(tmp_path, "votes") if row["state"] == "NC"} == {
        ("NC", g) for g in range(3, 400)
    }
    await folds.close()


def _damage(root: Path, file: str) -> None:
    """flip a byte in the middle of ``file``: its checksum no longer holds. The damaged file is renamed over the good
    one, never written in place: a round's worker maps the file it reads, and a write in place cuts the file short
    under the map, which kills the worker (SIGBUS) and fails its round for a reason no damaged volume gives."""
    damaged = bytearray((root / file).read_bytes())
    damaged[len(damaged) // 2] ^= 0x5A
    beside = root / f"{file}.damaged"
    beside.write_bytes(bytes(damaged))
    beside.replace(root / file)


async def _damage_shared_out(folds: DeltaFolds, root: Path, file: str) -> None:
    """:func:`_damage` ``file`` once a restarted writer's rounds have shared it out (its share pending, below half its
    part), so no round reads it again: what the copy's ask hands the writer (decision 29) is the one way it learns of
    the damage. ``start`` answers before the round that shares it out runs (it waits on no round), so the rounds are
    waited for here. A round that reads a damaged file hands it over itself
    (test_a_round_s_unreadable_file_is_recovered_by_key_and_every_other_table_folds_in_the_same_round)."""
    await folds.wait()
    await asyncio.to_thread(_damage, root, file)


async def test_a_lost_file_handed_over_by_decision_29_is_recovered_once_with_every_part_current_past_its_epoch(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the writer's fold does not take decision 29's hand-off (DeltaFolds.recover_table, the
    LostDeltaRecovery the recreator calls for a commit too big to list whose file was lost): if two asks recover the
    table twice, if the recovery reads the damaged file or L3 whole, or if any part of the table (GA's too, which no
    change since its fold touched) ends below the lost file's epoch, which a copy waiting for that file needs before
    it takes the full; or if GA's untouched part loses its fingerprint on the way (a copy could no longer compare
    it, decision 32); or if the damaged file is left on the volume."""
    _no_whole_read(monkeypatch)
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    rows = [{"state": "TX", "geo_id": g, "votes": g % 97, "note": "n"} for g in range(5000)]
    await writer.commit(rows)
    await writer.commit(_votes("GA", range(1, 400), 7))
    await writer.commit([{"state": "NC", "geo_id": g, "votes": g % 89, "note": "n"} for g in range(5000)])
    ga = _part(tmp_path, "votes", "state:GA")
    assert ga is not None
    lost = await writer.commit(_votes("TX", range(1000, 1003), 2))
    other = await writer.commit(_votes("NC", range(5000, 5002), 3))
    assert writer.folds.unfolded == {lost, other}
    await writer.folds.close()
    held = {(row["state"], row["geo_id"]): row for row in [*rows, *_votes("GA", range(1, 400), 7)]}
    held.update(
        {
            (r["state"], r["geo_id"]): r
            for r in [
                *[{"state": "NC", "geo_id": g, "votes": g % 89, "note": "n"} for g in range(5000)],
                *_votes("NC", range(5000, 5002), 3),
            ]
        }
    )
    held.update({(r["state"], r["geo_id"]): r for r in _votes("TX", range(1000, 1003), 2)})
    reader = _KeyedL3(list(held.values()))
    log = _Log()
    for index, file in enumerate(writer.files):
        log.append("votes", f"inc:{index + 1}", file)
    epoch = f"inc:{writer.files.index(lost) + 1}"
    # the lost commit's record as a commit too big to list writes it: keys unknown, its states read off its delta's
    # rows and marked complete (decision 54 (c)); unmarked, every state would be recovered
    log.records[("votes", epoch)] = EpochChange(
        table="votes", token=epoch, keys_unknown=True, delta_file=lost, scopes=[EVERY_STATE_NAMED, "state:TX"]
    )
    token = f"inc:{len(writer.files)}"  # a commit since the lost one: the generation read is past its epoch
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    assert await folds.start(reader, _Generations({"votes": token}), changes=log, version=6) == ()
    await _damage_shared_out(folds, tmp_path, lost)
    before = (
        REGISTRY.get_sample_value(
            "delta_fold_recoveries_total", {"table": "votes", "why": "file_lost", "outcome": "recovered"}
        )
        or 0.0
    )

    await folds.recover_table("votes", epoch=epoch, file=lost)
    await folds.recover_table("votes", epoch=epoch, file=lost)  # a second copy's ask joins the first
    await folds.wait()

    after = REGISTRY.get_sample_value(
        "delta_fold_recoveries_total", {"table": "votes", "why": "file_lost", "outcome": "recovered"}
    )
    assert after == before + 1, "two asks, one recovery"
    current = current_full_manifest(tmp_path)
    assert current is not None
    entry = current.tables["votes"]
    assert {part.scope for part in entry.parts} == {"state:TX", "state:GA", "state:NC"}
    assert all(part.version == token for part in entry.parts), "every part, GA's untouched one too, is current"
    assert full_table_floor("votes", entry) == token
    gaps = [part for part in entry.parts if part.scope == "state:GA"]
    assert gaps[0].file == ga.file, "GA's rows are kept as they were, only its version moves"
    assert ga.fingerprint is not None
    assert gaps[0].fingerprint == ga.fingerprint, "GA's rows unchanged: its fingerprint moves with it (decision 32)"
    (statement, *by_state) = [statement for statement in reader.statements if '"votes"' in statement[0]]
    assert sorted(_bound_keys(statement)) == [("NC", "5000"), ("NC", "5001")], (
        "the leftover file's keys alone, never the damaged file's"
    )
    assert by_state and all(
        ["TX"] in [list(p) for p in params if isinstance(p, list | tuple)] for _, params, _ in by_state
    ), "then the lost commit's one marked state, by state"
    assert _held(tmp_path, "votes") == reader.held(), "the recovered full is what L3 holds"
    # deleted once the current and the previous full both cover them (decision 54): one later write's full
    await _a_full_later(writer, folds, version=6, token=f"inc:{len(writer.files) + 1}")
    assert not (tmp_path / lost).exists(), "the damaged file is deleted once the recovery is published"
    assert not folds.unfolded
    await folds.close()


# --- a recovery waits its turn behind a reset told and not yet folded (owner's ruling, 2026-12-09) ------------------
# A recovery reads every delta file the full does not cover; a reset's file told but not folded is one, and its clear
# of the whole table read as an empty prefix of L3 failed the recovery (ValueError: a key batch names at least one key
# column). The recovery waits until the round has applied the reset from its file, then recovers from there.


_RESET_ROWS = _votes("NC", range(4), 8)


async def _reset_told(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch, l3_rows: Sequence[Mapping[str, Any]]
) -> tuple[_Writer, _KeyedL3, _Generations, _Log]:
    """a running writer that folded TX's and GA's commits (inc:1, inc:2), then was told its own reset of votes (inc:3,
    its file the clear and then NC's rows) and started it fresh at its token: nothing of the reset folded yet. L3 holds
    ``l3_rows``, what it holds once every commit of the test has landed. Every whole read of L3 fails the test."""
    _no_whole_read(monkeypatch)
    schema = _votes_schema()
    _first_full(tmp_path, "votes")
    reader, generations, log = _KeyedL3(l3_rows), _Generations({"votes": "inc:0"}), _Log()
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    await folds.start(reader, generations, changes=log, version=5)
    writer = _Writer(tmp_path, schema, folds)
    await writer.commit(_votes("TX", range(5), 1))
    await writer.commit(_votes("GA", range(3), 2))
    writer.tell(writer.save(_RESET_ROWS, reset=True))
    folds.start_fresh("votes", why="reset", at="inc:3")
    return writer, reader, generations, log


def _no_whole_table_read(reader: _KeyedL3) -> None:
    """every statement the recovery made read by key or by state: none of the table whole, none under the reset's
    clear (an empty prefix binds no key column). The engine's version, asked before a read by state, reads no row."""
    reads = [(sql, params) for sql, params, _ in reader.statements if '"votes"' in sql]
    assert reads, "the recovery read what it owes"
    for sql, params in reads:
        assert "WHERE" in sql and params, sql


async def test_a_lost_file_asked_after_a_reset_is_told_is_recovered_once_the_reset_is_folded_from_its_file(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a recovery owed for a file lost after a reset that is told but not yet folded runs before the round
    applies the reset from its file (owner's ruling, 2026-12-09: it waits its turn): it then reads the reset's clear
    as an empty prefix of L3 and fails (ValueError: a key batch names at least one key column), or reads L3 whole, or
    the table is left without the reset's rows or the lost commit's. Once the reset is folded the same loop runs the
    recovery, reading by state only what the lost file's record names."""
    lost_rows = _votes("OH", range(2), 9)
    writer, reader, generations, log = await _reset_told(tmp_path, workers, monkeypatch, [*_RESET_ROWS, *lost_rows])
    lost = writer.save(lost_rows)
    writer.tell(lost)  # inc:4, past the reset
    # its record as a commit too big to list writes it: keys unknown, its states marked complete (decision 54 (c))
    log.records[("votes", "inc:4")] = EpochChange(
        table="votes", token="inc:4", keys_unknown=True, delta_file=lost, scopes=[EVERY_STATE_NAMED, "state:OH"]
    )
    await asyncio.to_thread(_damage, tmp_path, lost)
    generations.tokens["votes"] = "inc:4"
    before, failed = _recovered("votes", "file_lost"), _failed_recoveries()

    await writer.folds.recover_table("votes", epoch="inc:4", file=lost)
    await writer.folds.wait()

    assert _failed_recoveries() == failed, "the recovery ran under the reset's clear"
    assert _recovered("votes", "file_lost") == before + 1
    assert _held(tmp_path, "votes") == _sorted([*_RESET_ROWS, *lost_rows]), "the reset's rows and the lost commit's"
    _no_whole_table_read(reader)
    current = current_full_manifest(tmp_path)
    assert current is not None and all(part.version == "inc:4" for part in current.tables["votes"].parts)
    assert not writer.folds.unfolded
    await writer.folds.close()


async def test_a_log_lost_before_a_told_reset_is_folded_is_recovered_once_the_reset_is_folded_from_its_file(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the log lost while a reset is told but not yet folded (the next commit is of a new incarnation, so the
    table is owed a recovery) recovers before the round applies the reset from its file (owner's ruling, 2026-12-09:
    it waits its turn): it then reads the reset's clear as an empty prefix of L3 and fails (ValueError: a key batch
    names at least one key column), or reads L3 whole, or the table is left without the reset's rows or the commit
    after it. Once the reset is folded the same loop runs the recovery, reading by key the commit after it."""
    later_rows = _votes("OH", range(2), 9)
    writer, reader, generations, _ = await _reset_told(tmp_path, workers, monkeypatch, [*_RESET_ROWS, *later_rows])
    # the log is lost before the fold folds the reset: the next commit's generation is of a new incarnation
    later = writer.save(later_rows)
    writer.folds.committed({"votes": later}, {"votes": "new:1"}, version=5, in_flight_from=5)
    generations.tokens["votes"] = "new:1"
    before, failed = _recovered("votes", "new_incarnation"), _failed_recoveries()

    await writer.folds.wait()

    assert _failed_recoveries() == failed, "the recovery ran under the reset's clear"
    assert _recovered("votes", "new_incarnation") == before + 1
    assert _held(tmp_path, "votes") == _sorted([*_RESET_ROWS, *later_rows]), "the reset's rows and the commit after it"
    _no_whole_table_read(reader)
    current = current_full_manifest(tmp_path)
    assert current is not None and all(part.version == "new:1" for part in current.tables["votes"].parts)
    assert not writer.folds.unfolded
    await writer.folds.close()


def _shares_schema() -> TableSchema:
    """a table with ``NUMERIC(p, s)`` columns and an enum, as 14 of reports' 17 opted-in tables have: a column whose
    declaration needs more than its type tag."""
    return TableSchema(
        name="shares",
        primary_key=("state", "geo_id"),
        columns=[
            Column("state", STRING_TYPE),
            Column("geo_id", BIGINT_TYPE),
            Column("share", NUMERIC_TYPE, nullable=True, precision=7, scale=4),
            Column("margin", NUMERIC_TYPE, nullable=True, precision=14, scale=2),
            Column("status", ENUM_TYPE, nullable=True, enum_type=("final", "partial"), enum_name="race_status"),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
    )


def _shares(state: str, geo_ids: range, bump: int = 0) -> list[dict[str, Any]]:
    """rows as the rail answers them: a NUMERIC as its digits at its declared scale."""
    return [
        {
            "state": state,
            "geo_id": g,
            "share": f"{(g + bump) % 1000}.{(g * 37 + bump) % 10000:04d}",
            "margin": f"-{(g * 1234567 + bump) % 10**12}.{g % 100:02d}",
            "status": "final" if g % 2 else "partial",
        }
        for g in geo_ids
    ]


class _SharesL3(ThreadedDuckDB):
    """L3 holding ``shares`` as a DuckDB (its NUMERICs as the rail's text), keeping every statement it answers."""

    _COLUMNS = ("state", "geo_id", "share", "margin", "status")

    def __init__(self, rows: Sequence[Mapping[str, Any]]) -> None:
        conn = duckdb.connect()
        conn.execute(
            "CREATE TABLE shares (state VARCHAR, geo_id BIGINT, share VARCHAR, margin VARCHAR, status VARCHAR, "
            "PRIMARY KEY (state, geo_id))"
        )
        held = pa.Table.from_pylist(
            [{column: row.get(column) for column in self._COLUMNS} for row in rows],
            schema=pa.schema(
                [
                    ("state", pa.string()),
                    ("geo_id", pa.int64()),
                    ("share", pa.string()),
                    ("margin", pa.string()),
                    ("status", pa.string()),
                ]
            ),
        )
        conn.register("held", held)
        conn.execute("INSERT INTO shares SELECT * FROM held")
        conn.unregister("held")
        super().__init__(conn)
        self.db = conn
        self.statements: list[str] = []

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        self.statements.append(query)
        return await super().fetch(query, *params)

    async def fetch_arrow(
        self, query: str, /, *params: Any, types: Mapping[str, Any] | None, size: int | None = None
    ) -> Any:
        self.statements.append(query)
        return await super().fetch_arrow(query, *params, types=types, size=size)


async def test_a_table_with_numeric_and_enum_columns_folds_rebuilds_and_recovers_its_values_exactly(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the writer cannot rebuild or recover a table whose columns need more than their type tag to declare
    (a ``NUMERIC(p, s)`` needs its precision and scale, an enum its values): its start refused ("column_type=
    NUMERIC_TYPE requires both precision and scale") and no full ever published (decision 14), or if a NUMERIC's digits
    or an enum's value do not round-trip exactly through the fold, the rebuild from L3 and the recovery by key."""
    schema = _shares_schema()
    folded_root = tmp_path / "folded"
    folded_root.mkdir()
    writer = _writer(folded_root, schema, workers)
    l3 = {(row["state"], row["geo_id"]): row for row in _shares("TX", range(300)) + _shares("GA", range(40))}
    await writer.commit(list(l3.values()))
    assert _held(folded_root, "shares") == _sorted(list(l3.values())), "the fold keeps every digit and value"

    # the rebuild of a full from L3: no full on the volume
    rebuilt_root = tmp_path / "rebuilt"
    rebuilt_root.mkdir()
    rebuild = DeltaFolds(
        rebuilt_root, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    whole = _L3({"shares": list(l3.values())}, {"shares": ("state", "geo_id")})
    assert await rebuild.start(whole, _Generations({"shares": "inc:1"}), changes=_Log(), version=7) == ("shares",)
    assert whole.statements["shares"] == 1, "one whole read: the cold start"
    assert _held(rebuilt_root, "shares") == _sorted(list(l3.values())), "the rebuilt full holds L3's values exactly"
    await rebuild.close()

    # the recovery by key: the epoch log lost, an update and a commit that never landed left on the volume
    changed = _shares("TX", range(10, 14), bump=5)
    leftovers = [writer.save(changed)]
    l3.update({(row["state"], row["geo_id"]): row for row in changed})
    leftovers.append(writer.save(_shares("TX", range(9000, 9001))))  # its commit never landed: L3 never took it
    await writer.folds.close()
    _no_whole_read(monkeypatch)
    reader = _SharesL3(list(l3.values()))
    recovery = DeltaFolds(
        folded_root, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    labels = {"table": "shares", "why": "log_lost", "outcome": "recovered"}
    before = REGISTRY.get_sample_value("delta_fold_recoveries_total", labels) or 0.0
    token = f"inc:{len(writer.files)}"
    assert await recovery.start(reader, _Generations({"shares": token}), changes=_Log(), version=8) == ("shares",)
    assert REGISTRY.get_sample_value("delta_fold_recoveries_total", labels) == before + 1
    assert reader.statements, "recovered from L3 by key"
    assert _held(folded_root, "shares") == _sorted(list(l3.values())), "the recovered full holds L3's values exactly"
    # deleted once the current and the previous full both cover them (decision 54): one later write's full
    await _a_full_later(
        writer,
        recovery,
        version=8,
        token=f"inc:{len(writer.files) + 1}",
        rows=[{"state": "ZZ", "geo_id": 0, "share": None, "margin": None, "status": None}],
    )
    assert not any((folded_root / file).exists() for file in leftovers), "the leftovers are replaced"
    await recovery.close()


async def test_no_full_at_all_with_the_log_lost_is_still_the_one_cold_start_whole_read(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a writer that finds no full on the volume (decision 14: only L3 is left) recovers by key instead of
    reading each table whole once: with no full, no leftover file can say what the table holds."""
    l3, folds = _l3(), _folds(tmp_path, workers)
    (tmp_path / "votes").mkdir()
    orphan = TableDelta(name="votes", types=rail_arrow_types(_votes_schema().columns), key=("state", "geo_id"))
    orphan.rows(_votes("TX", range(2), 1), ["votes", "note"])
    write_delta_file(tmp_path, orphan, "left")
    before, rebuilt = _recoveries("log_lost"), _rebuilds("cold_start")
    assert await folds.start(l3, _Generations({"votes": "inc:7", "runs": "inc:3"}), changes=_Log(), version=12) == (
        "runs",
        "votes",
    )
    assert l3.statements == Counter({"votes": 1, "runs": 1}), "one whole read of each table"
    assert _recoveries("log_lost") == before and _rebuilds("cold_start") == rebuilt + 1
    assert _held(tmp_path, "votes") == _sorted(_VOTES_ROWS)
    # the volume's bytes per table from the parts the rebuild's worker wrote (delta_files_volume_bytes)
    assert _volume_bytes("votes") == _full_size(tmp_path, "votes")
    assert _volume_bytes("runs") == _full_size(tmp_path, "runs")
    await folds.close()


# --- a lost file of a commit too big to list (decision 31) ------------------------------------------------------------

_BRACKET = (
    datetime(2026, 11, 23, 3, 0, tzinfo=UTC),
    datetime(2026, 11, 23, 3, 0, 2, tzinfo=UTC),
)


class _NotedL3(_KeyedL3):
    """L3 as the rail's proxy is to the writer: it reads the change notes too (``l3.noted_keys``), naming ``noted``
    while the ring covers the bracket, and ``not_covered`` once it does not."""

    def __init__(self, rows: Sequence[Mapping[str, Any]], noted: Sequence[tuple[str, str]], *, covered: bool) -> None:
        super().__init__(rows)
        self.noted = tuple(noted)
        self.covered = covered
        self.asked: list[tuple[str, tuple[datetime, datetime]]] = []

    async def noted_keys(
        self,
        table: str,
        *,
        noted_between: tuple[datetime, datetime],
        cursor: NotedKeysCursor | None,
        limit: int,
        max_bytes: int,
    ) -> NotedKeysPage | str:
        self.asked.append((table, noted_between))
        if not self.covered:
            return "not_covered"
        # two pages, the second past the first's cursor, as the ring answers a bracket's keys
        half = len(self.noted) // 2
        if cursor is None:
            return NotedKeysPage(
                keys=self.noted[:half],
                whole_table=False,
                next=NotedKeysCursor(slot=0, schema="platform", after=_AT.isoformat()),
            )
        return NotedKeysPage(keys=self.noted[half:], whole_table=False, next=None)


_AT = _BRACKET[0]


def _lost_file_recoveries(why: str) -> float:
    labels = {"table": "votes", "why": why}
    return REGISTRY.get_sample_value("delta_fold_lost_file_recoveries_total", labels) or 0.0


async def _big_commit_lost(
    root: Path, workers: ProcessWorkers, *, marked: bool = True, also_ga: bool = False
) -> tuple[_Writer, str, str, dict[tuple[str, int], dict[str, Any]], _Log]:
    """a writer's history whose one commit too big to list (keys unknown: its record names its notes bracket, its
    states and its file) is to lose its file (:func:`_damage`, once the next writer's start has shared it out): TX, GA
    and NC folded; the big commit updated four TX rows, inserted one and
    deleted one, then NC took two rows in a commit of its own, unfolded. Returns the writer, the lost file and its
    epoch, what L3 holds, and the epoch log.

    ``marked``: the record marks its states complete (``EVERY_STATE_NAMED``, decision 54 (c)), as a writer reading
    them off its delta's rows names them. ``also_ga``: the big commit also updated two GA rows its record does not name
    (a strict subset, as a record named before the mark)."""
    schema = _votes_schema()
    writer = _writer(root, schema, workers)
    tx = [{"state": "TX", "geo_id": g, "votes": g % 97, "note": "n"} for g in range(5000)]
    nc = [{"state": "NC", "geo_id": g, "votes": g % 89, "note": "n"} for g in range(5000)]
    await writer.commit(tx)
    await writer.commit(_votes("GA", range(1, 400), 7))
    await writer.commit(nc)
    big = [*_votes("TX", range(1000, 1004), 2, "big"), *_votes("TX", range(9000, 9001), 5, "new")]
    if also_ga:
        big += _votes("GA", range(1, 3), 9, "big")
    lost = await writer.commit(big, deletes=[("TX", 7)])
    other = await writer.commit(_votes("NC", range(5000, 5002), 3))
    assert writer.folds.unfolded == {lost, other}
    await writer.folds.close()
    held = {(row["state"], row["geo_id"]): row for row in [*tx, *_votes("GA", range(1, 400), 7), *nc]}
    held.update({(row["state"], row["geo_id"]): row for row in [*big, *_votes("NC", range(5000, 5002), 3)]})
    del held[("TX", 7)]
    log = _Log()
    epoch = f"inc:{writer.files.index(lost) + 1}"
    for index, file in enumerate(writer.files):
        log.append("votes", f"inc:{index + 1}", file)
    log.records[("votes", epoch)] = EpochChange(
        table="votes",
        token=epoch,
        keys_unknown=True,
        noted_between=_BRACKET,
        delta_file=lost,
        scopes=[EVERY_STATE_NAMED, "state:TX"] if marked else ["state:TX"],
    )
    return writer, lost, epoch, held, log


#: the keys the big commit's notes name: its own four updates, its insert and its delete
_NOTED = (*(("TX", str(g)) for g in range(1000, 1004)), ("TX", "9000"), ("TX", "7"))


async def test_a_lost_big_file_within_the_notes_window_is_recovered_from_the_keys_its_notes_name(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the writer, handed a lost file of a commit too big to list whose notes bracket the ring still covers
    (decision 31 (a)), does not read that commit's keys from the change notes, reads any row from L3 but those keys and
    the leftover file's (one keyed statement, never a state or the table), or publishes a full that is not what L3
    holds (the big commit's updates, its insert and its delete included). On the code before decision 31 the
    recovery read only the leftover file's keys, and the full kept TX's old rows and the deleted one."""
    _no_whole_read(monkeypatch)
    writer, lost, epoch, held, log = await _big_commit_lost(tmp_path, workers)
    reader = _NotedL3(list(held.values()), _NOTED, covered=True)
    token = f"inc:{len(writer.files)}"
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(_votes_schema(), scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    assert await folds.start(reader, _Generations({"votes": token}), changes=log, version=6) == ()
    await _damage_shared_out(folds, tmp_path, lost)
    before = (_lost_file_recoveries("notes"), _lost_file_recoveries("states"))

    await folds.recover_table("votes", epoch=epoch, file=lost)
    await folds.wait()

    assert _held(tmp_path, "votes") == reader.held(), "the recovered full is what L3 holds"
    assert reader.asked == [("votes", _BRACKET)] * 2, "the record's bracket, both pages of its notes"
    ((sql, params, answered),) = reader.statements
    expected = sorted([("NC", "5000"), ("NC", "5001"), *_NOTED])
    assert sorted(_bound_keys((sql, params, answered))) == expected, (
        "one keyed statement naming the leftover file's keys and the noted keys, nothing else"
    )
    assert answered == len(expected) - 1, "only those rows: the deleted key is not in L3"
    assert '"votes"' in sql and "WHERE" in sql
    assert (_lost_file_recoveries("notes"), _lost_file_recoveries("states")) == (before[0] + 1, before[1])
    current = current_full_manifest(tmp_path)
    assert current is not None and all(part.version == token for part in current.tables["votes"].parts)
    # deleted once the current and the previous full both cover them (decision 54): one later write's full
    await _a_full_later(writer, folds, version=6, token=f"inc:{len(writer.files) + 1}")
    assert not (tmp_path / lost).exists()
    await folds.close()


async def test_a_lost_big_file_past_the_notes_window_is_recovered_by_reading_only_its_states(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the writer, handed a lost file of a commit too big to list whose notes the ring no longer covers
    (decision 31 (b)), reads anything from L3 but the leftover file's keys and the rows of the one state the record
    names (a keyset read led by the state, never GA's or NC's, never the table), or publishes a full that is not what
    L3 holds: TX's part is replaced whole by L3's rows (its deleted key gone, its insert there), GA's kept as it was.
    On the code before decision 31 the full kept TX's old rows and the deleted one."""
    _no_whole_read(monkeypatch)
    writer, lost, epoch, held, log = await _big_commit_lost(tmp_path, workers)
    ga = _part(tmp_path, "votes", "state:GA")
    assert ga is not None
    reader = _NotedL3(list(held.values()), _NOTED, covered=False)
    token = f"inc:{len(writer.files)}"
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(_votes_schema(), scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    assert await folds.start(reader, _Generations({"votes": token}), changes=log, version=6) == ()
    await _damage_shared_out(folds, tmp_path, lost)
    before = (_lost_file_recoveries("notes"), _lost_file_recoveries("states"))

    await folds.recover_table("votes", epoch=epoch, file=lost)
    await folds.wait()

    assert _held(tmp_path, "votes") == reader.held(), "the recovered full is what L3 holds"
    # a dialect probe (``SELECT version()``) reads no table
    (by_key, *by_state) = [statement for statement in reader.statements if '"votes"' in statement[0]]
    assert sorted(_bound_keys(by_key)) == [("NC", "5000"), ("NC", "5001")]
    assert by_state, "the named state is read"
    for sql, params, _ in by_state:
        assert "WHERE" in sql and ["TX"] in [list(p) for p in params if isinstance(p, list | tuple)], (
            f"each page a read of the named state alone, never another: {sql} {params}"
        )
        assert re.search(r'ORDER BY "state"', sql), f"led by the state: {sql}"
    tx_rows = sum(1 for key in held if key[0] == "TX")
    # each page asks one row past itself, to know whether another follows
    assert tx_rows <= sum(answered for _, _, answered in by_state) <= tx_rows + len(by_state), "TX's rows alone, once"
    assert (_lost_file_recoveries("notes"), _lost_file_recoveries("states")) == (before[0], before[1] + 1)
    assert _part(tmp_path, "votes", "state:GA") == FullPart("state:GA", ga.file, token, ga.rows, ga.fingerprint), (
        "GA's part kept, its fingerprint with it"
    )
    # deleted once the current and the previous full both cover them (decision 54): one later write's full
    await _a_full_later(writer, folds, version=6, token=f"inc:{len(writer.files) + 1}")
    assert not (tmp_path / lost).exists()
    await folds.close()


async def test_a_lost_big_files_states_not_marked_complete_are_never_trusted_every_state_is_recovered(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the writer trusts the states of a lost big file's record that does not mark them complete (decision 54
    (c)): the commit wrote TX and GA rows, its record names TX alone with no mark (a writer's touched states, a strict
    subset). Recovering only TX would keep GA's old rows; the recovery replaces every state the table holds (TX, GA
    and NC, by state from L3), counted ``every_state``, and the full is what L3 holds. On the code before, the
    recovery read TX alone and GA's part kept the two rows the commit changed."""
    _no_whole_read(monkeypatch)
    writer, lost, epoch, held, log = await _big_commit_lost(tmp_path, workers, marked=False, also_ga=True)
    reader = _NotedL3(list(held.values()), _NOTED, covered=False)
    token = f"inc:{len(writer.files)}"
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(_votes_schema(), scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    assert await folds.start(reader, _Generations({"votes": token}), changes=log, version=6) == ()
    await _damage_shared_out(folds, tmp_path, lost)
    before = (_lost_file_recoveries("states"), _lost_file_recoveries("every_state"))

    await folds.recover_table("votes", epoch=epoch, file=lost)
    await folds.wait()

    assert _held(tmp_path, "votes") == reader.held(), "the recovered full is what L3 holds, GA's changed rows too"
    read = {
        str(value)
        for sql, params, _ in reader.statements
        if '"votes"' in sql and 'ORDER BY "state"' in sql
        for param in params
        if isinstance(param, list | tuple)
        for value in param
    }
    assert {"TX", "GA", "NC"} <= read, f"every state read by state, not the named TX alone: {sorted(read)}"
    assert (_lost_file_recoveries("states"), _lost_file_recoveries("every_state")) == (before[0], before[1] + 1)
    await folds.close()


# --- the fold's bounds: a stop within its grace, a new term's start, a queue that never grows without end --------


class _SlowOnce(DeltaKeepRule):
    """keeps every row; the first round it runs in (no mark yet at the path its rows' note names) marks it, runs for
    30 s, then marks that it ran to its end (:func:`_ran_out`): a round long enough that waiting on it is what a test
    sees, by that mark and by no clock of its own."""

    @classmethod
    def keep(cls, rows: Any) -> Any:
        mark = Path(rows.column("note")[0].as_py())
        if not mark.exists():
            mark.touch()
            time.sleep(30)
            _ran_out(mark).touch()
        return rows


def _ran_out(mark: Path) -> Path:
    """the mark a :class:`_SlowOnce` round leaves once it ran to its end: there when something waited the round out,
    never when the round was cut (its worker is terminated inside its sleep)."""
    return mark.with_name(f"{mark.name}.ran-out")


def _rounds_cut(why: str) -> float:
    """how many rounds were cut short for ``why`` (``stop`` or ``new_term``)."""
    return REGISTRY.get_sample_value("delta_fold_rounds_cut_total", {"why": why}) or 0.0


async def _in_its_worker(mark: Path) -> None:
    """wait until the slow round is inside its worker's keep rule."""
    deadline = time.monotonic() + 30
    while not mark.exists():
        assert time.monotonic() < deadline, "the round never reached its worker"
        await asyncio.sleep(0.05)


async def test_close_within_a_bound_cuts_a_long_round_and_keeps_its_files_for_the_next_writer(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if ``close(within=)`` waits past its bound for a round in progress (a pod's stop held for as long as a
    fold runs), loses the round's files instead of keeping them queued and on the volume, leaves its own worker
    running, or publishes the cut round's part; and if the next writer cannot fold what the cut round held."""
    schema = _votes_schema(_SlowOnce)
    _first_full(tmp_path, "votes")
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES
    )  # its own worker
    writer = _Writer(tmp_path, schema, folds)
    mark = tmp_path / "slow.mark"
    file = writer.save(_votes("TX", range(3), 1, note=str(mark)))
    writer.tell(file)
    await _in_its_worker(mark)
    cut = _rounds_cut("stop")

    began = time.monotonic()
    await folds.close(within=0.5)
    took = time.monotonic() - began

    assert took < 1.5, f"close(within=0.5) took {took:.2f} s"
    assert _rounds_cut("stop") == cut + 1
    assert folds.unfolded == {file} and (tmp_path / file).exists(), "the cut round's file is kept, queued"
    assert _part(tmp_path, "votes", "state:TX") is None, "the cut round published nothing"
    # the next writer folds it (the mark is there: its keep rule runs at once)
    after = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    after.committed({"votes": file}, {"votes": "inc:1"}, version=6, in_flight_from=None)
    await after.wait()
    part = _part(tmp_path, "votes", "state:TX")
    assert part is not None and part.rows == 3
    await after.close()


async def test_a_newer_term_s_start_never_waits_on_this_process_s_round_of_an_older_term(tmp_path: Path) -> None:
    """Flips if a writer's start at a newer term (another writer wrote since this process's last holding) waits on
    this process's own round of the older term, which is stale (a session's first write held for as long as that fold
    runs); or if the cut round's file is lost instead of folded at the new term."""
    schema = _votes_schema(_SlowOnce)
    _first_full(tmp_path, "votes")
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES
    )  # its own worker
    writer = _Writer(tmp_path, schema, folds)
    mark = tmp_path / "slow.mark"
    file = writer.save(_votes("TX", range(3), 1, note=str(mark)))
    writer.tell(file)  # a round at term 5
    await _in_its_worker(mark)
    log = _Log()
    log.append("votes", "inc:1", file)

    cut = _rounds_cut("new_term")

    # a hang cap, never the claim: a loaded host took 11.1 s for this start with the older round cut at once
    # (brooks-14th-mbp, 2026-12-16), its new worker's start and imports waiting for a core
    async with asyncio.timeout(120):
        rebuilt = await folds.start(_l3(), _Generations({"votes": "inc:1"}), changes=log, version=9)

    assert rebuilt == ()
    assert not _ran_out(mark).exists(), "the start waited the older term's round out"
    assert _rounds_cut("new_term") == cut + 1, "the older term's round was cut"
    # the start is answered before the new term's round of the cut file, which runs right after it
    await folds.wait()
    part = _part(tmp_path, "votes", "state:TX")
    assert part is not None and part.rows == 3, "the cut round's file is folded at the new term"
    current = current_full_manifest(tmp_path)
    assert current is not None and current.term == 9
    await folds.close()


def _any_recovery() -> float:
    """every recovery of votes published, whatever its why."""
    return sum(_recoveries(why) for why in ("log_lost", "new_incarnation", "file_lost"))


def _failed_rounds() -> float:
    return REGISTRY.get_sample_value("delta_fold_rounds_total", {"outcome": "failed"}) or 0.0


class _RetryClock:
    """a fold's sleep for a failed round's wait (``DeltaFolds(retry_sleep=...)``): each wait asked is kept, in order,
    and runs until the test ends it."""

    def __init__(self) -> None:
        self.waits: list[float] = []
        self._ends: list[asyncio.Future[None]] = []

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        end: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._ends.append(end)
        await end

    def end(self) -> None:
        """end the oldest wait still running."""
        running = [end for end in self._ends if not end.done()]
        assert running, "no failed round's wait runs"
        running[0].set_result(None)


async def _until(done: Any, what: str, *, within: float = 10.0) -> None:
    """wait, a short sleep at a time, until ``done()``; fail the test past ``within`` seconds."""
    ends = time.monotonic() + within
    while not done():
        assert time.monotonic() < ends, f"not within {within} s: {what}"
        await asyncio.sleep(0.02)


async def test_straight_failed_rounds_keep_their_queue_and_fold_it_once_the_volume_takes_parts_never_a_recovery(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if straight failed fold rounds hand their queued tables to a recovery by key (an L3 read of every change
    since the full) or lose their changes: the queue keeps every commit's file (the gauge 1, 2, 3), no
    recovery runs, and once the volume takes parts again the same volume-only round, tried after its wait, folds them
    all into the full L3 holds, no publish of a rebuild or recovery."""
    _no_whole_read(monkeypatch)
    schema = _votes_schema()
    _first_full(tmp_path, "votes")
    # two states a commit: no delta can be named as a part, so each round must write one
    rows = [
        _votes("TX", range(3), 1) + _votes("GA", range(3), 1),
        _votes("GA", range(3), 2) + _votes("NC", range(2), 2),
        _votes("TX", range(2, 5), 3) + _votes("NC", range(1), 3),
        _votes("NC", range(2), 4) + _votes("TX", range(1), 4),
    ]
    held: dict[tuple[str, int], dict[str, Any]] = {}
    for chunk in rows:
        held.update({(row["state"], row["geo_id"]): row for row in chunk})
    l3 = _KeyedL3(list(held.values()))
    generations = _Generations({"votes": "inc:0"})
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(schema, scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        retry_sleep=(clock := _RetryClock()).sleep,  # each wait ended by the test
    )
    assert await folds.start(l3, generations, changes=_Log(), version=6) == ()
    writer = _Writer(tmp_path, schema, folds)
    writer.version = 6
    blocked = tmp_path / ".fulls" / "parts" / "votes"
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.write_bytes(b"not a directory")  # no part can be written: every round fails
    before = _any_recovery()
    failed = _failed_rounds()
    files = []
    for count, chunk in enumerate(rows[:3], start=1):
        file = writer.save(chunk)
        files.append(file)
        generations.tokens["votes"] = f"inc:{count}"
        writer.tell(file)
        await folds.wait()
        assert REGISTRY.get_sample_value("delta_fold_queued_files") == count
    assert _failed_rounds() == failed + 1, "the commits during the failed round's wait join it, never retry it"
    clock.end()
    await _until(lambda: _failed_rounds() == failed + 2, "the failed round tried again once its wait ended")
    await folds.wait()
    assert folds.unfolded == set(files), "straight failures keep every queued file"
    blocked.unlink()
    published = folds.published
    file = writer.save(rows[3])
    generations.tokens["votes"] = "inc:4"
    writer.tell(file)
    await folds.wait()
    assert clock.waits == [1.0, 2.0], "the wait doubles each failure in a row"
    clock.end()
    await _until(lambda: not folds.unfolded, "the round folded once the volume takes parts and its wait ended")
    await folds.wait()
    assert _any_recovery() == before, "a failed round is never swapped for a recovery by key"
    assert folds.published == published, "no rebuild or recovery published"
    assert not folds.unfolded
    assert _held(tmp_path, "votes") == l3.held(), "the volume round folded every queued change"
    await folds.close()


async def test_a_failed_round_waits_its_backoff_however_many_commits_come_and_logs_once_a_wait(
    tmp_path: Path, workers: ProcessWorkers, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a commit told during a failed round's wait ends the wait: every commit pokes the rounds, so under a
    steady flow of commits a failing round (a volume refusing parts) was tried again at once, commit after commit, each
    a worker round and an ERROR with its traceback, and the doubling did nothing. Here five commits come inside the
    first wait: no round is tried and no line logged; the wait's end tries one round, which takes every commit."""
    schema = _votes_schema()
    _first_full(tmp_path, "votes")
    clock = _RetryClock()
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(schema, scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        retry_waits=(1.0, 60.0),
        retry_sleep=clock.sleep,
    )
    writer = _Writer(tmp_path, schema, folds)
    blocked = tmp_path / ".fulls" / "parts" / "votes"
    blocked.parent.mkdir(parents=True)
    blocked.write_bytes(b"not a directory")  # no part can be written: every round fails
    failed = _failed_rounds()
    held: list[dict[str, Any]] = []

    def failures() -> int:
        return sum(1 for record in caplog.records if record.getMessage().startswith("a delta fold round failed"))

    async def commit(count: int) -> None:
        # two states a commit: no delta can be named as a part, so each round must write one
        rows = _votes("TX", range(count * 3, count * 3 + 3), count) + _votes(
            "GA", range(count * 3, count * 3 + 3), count
        )
        held.extend(rows)
        writer.tell(writer.save(rows))
        await folds.wait()

    with caplog.at_level(logging.ERROR, logger=delta_fold.__name__):
        await commit(0)
        assert _failed_rounds() == failed + 1 and failures() == 1 and clock.waits == [1.0]
        for count in range(1, 6):
            await commit(count)
        assert _failed_rounds() == failed + 1, "a commit inside the wait never tries the round"
        assert failures() == 1, "one line for the wait, not one a commit"
        clock.end()
        await _until(lambda: _failed_rounds() == failed + 2, "the round tried once its wait ended")
        await folds.wait()
        assert _failed_rounds() == failed + 2 and failures() == 2, "one round a wait"
        # the doubled wait is slept by a task the failed round starts as it ends, whose first step runs on the loop's
        # next turn: the round can end on the same turn the poll above wakes, the fold's wait then returning before
        # that task asked its sleep (2 of 30 on a loaded runner). Wait for it to be asked, then judge it exactly
        await _until(lambda: len(clock.waits) == 2, "the second wait asked")
        assert clock.waits == [1.0, 2.0], "the wait doubles"
        blocked.unlink()
        clock.end()
        await _until(lambda: not folds.unfolded, "the round after the second wait folds every commit")
        await folds.wait()
    assert _failed_rounds() == failed + 2
    assert _held(tmp_path, "votes") == _sorted(held)
    await folds.close()


def _failed_recoveries() -> float:
    return sum(
        REGISTRY.get_sample_value("delta_fold_recoveries_total", {"table": "votes", "why": why, "outcome": "failed"})
        or 0.0
        for why in ("log_lost", "new_incarnation", "file_lost")
    )


async def test_a_failed_recovery_waits_its_backoff_however_many_commits_come_and_logs_once_a_wait(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a recovery by key that fails (the volume answering EIO for the table's directory as its leftover files
    are listed) is tried again at a commit's poke: the failed-round wait gated fold rounds only, so under a steady
    flow of commits the recovery was tried again at once, commit after commit, each an ERROR with its traceback. Here
    five commits come inside the first wait: no recovery is tried and no line logged; each wait's end tries it once,
    the wait doubling; once the volume answers, it recovers and every commit is folded."""
    _no_whole_read(monkeypatch)
    writer = _writer(tmp_path, _votes_schema(), workers)
    held: dict[tuple[str, int], dict[str, Any]] = {}
    chunk = _votes("TX", range(40), 1) + _votes("GA", range(30), 1)
    await writer.commit(chunk)
    held.update({(row["state"], row["geo_id"]): row for row in chunk})
    leftover = _votes("TX", range(10, 15), 7)
    writer.save(leftover)  # left on the volume, never told: its log is lost, so it is recovered by key
    held.update({(row["state"], row["geo_id"]): row for row in leftover})
    await writer.folds.close()
    clock = _RetryClock()
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(_votes_schema(), scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        retry_waits=(1.0, 60.0),
        retry_sleep=clock.sleep,
    )
    writer.folds = folds
    outage = [True]
    looked_up = volume_lookup.directory_on_volume

    def directory(path: Path) -> bool:
        if outage[0] and path == tmp_path / "votes":
            raise OSError(errno.EIO, "Input/output error", os.fspath(path))
        return looked_up(path)

    monkeypatch.setattr(delta_fold, "directory_on_volume", directory)
    reader = _KeyedL3(list(held.values()))
    generations = _Generations({"votes": f"inc:{len(writer.files)}"})
    failed, recovered = _failed_recoveries(), _any_recovery()

    def failures() -> int:
        return sum(1 for record in caplog.records if record.getMessage().startswith("a recovery of a table's full"))

    with caplog.at_level(logging.ERROR, logger=delta_fold.__name__):
        assert await folds.start(reader, generations, changes=_Log(), version=6) == ()
        assert _failed_recoveries() == failed + 1 and failures() == 1 and clock.waits == [1.0]
        for count in range(5):
            rows = _votes("NC", range(count, count + 1), 9)
            for row in rows:  # the commit lands in L3, then its file is told
                reader.db.execute(
                    "INSERT OR REPLACE INTO votes VALUES (?, ?, ?, ?)",
                    [row["state"], row["geo_id"], row["votes"], row["note"]],
                )
            generations.tokens["votes"] = f"inc:{len(writer.files) + 1}"
            await writer.commit(rows)
        assert _failed_recoveries() == failed + 1, "a commit inside the wait never tries the recovery"
        assert failures() == 1, "one line for the wait, not one a commit"
        clock.end()
        await _until(lambda: _failed_recoveries() == failed + 2, "the recovery tried once its wait ended")
        await folds.wait()
        assert _failed_recoveries() == failed + 2 and failures() == 2, "one try a wait"
        # the doubled wait is slept by a task the failed round starts as it ends, whose first step runs on the loop's
        # next turn: the round can end on the same turn the poll above wakes, the fold's wait then returning before
        # that task asked its sleep (2 of 30 on a loaded runner). Wait for it to be asked, then judge it exactly
        await _until(lambda: len(clock.waits) == 2, "the second wait asked")
        assert clock.waits == [1.0, 2.0], "the wait doubles"
        outage[0] = False
        clock.end()
        await _until(lambda: _any_recovery() == recovered + 1, "the recovery once the volume answers")
        await folds.wait()
    assert _failed_recoveries() == failed + 2
    assert not folds.unfolded, "every commit told during the waits folded once the recovery published"
    assert _held(tmp_path, "votes") == reader.held()
    await folds.close()


async def test_a_failed_round_s_wait_never_holds_back_a_reset_s_rebuild(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a failed fold round's wait holds back a rebuild owed: a reset's rebuild of one table waited, up to a
    minute, behind a fold outage of another. Votes' rounds fail (no part can be written); runs is reset during the
    round's wait and rebuilt at once, the round's wait untouched; once the volume takes parts and the wait ends, votes
    folds."""
    _first_full(tmp_path, "votes", "runs")
    clock = _RetryClock()
    l3, folds = _l3(), _folds(tmp_path, workers, retry_sleep=clock.sleep)
    assert await folds.start(l3, _Generations({"votes": "inc:0", "runs": "inc:0"}), changes=_Log(), version=6) == ()
    assert not l3.statements, "the full holds both tables: nothing read"
    writer = _Writer(tmp_path, _votes_schema(), folds)
    writer.version = 6
    blocked = tmp_path / ".fulls" / "parts" / "votes"
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.write_bytes(b"not a directory")  # no part of votes can be written: its round fails
    failed = _failed_rounds()
    # two states a commit: no delta can be named as a part, so the round must write one
    rows = _votes("TX", range(3), 1) + _votes("GA", range(3), 1)
    writer.tell(writer.save(rows))
    await folds.wait()
    await _until(lambda: clock.waits == [1.0], "the failed round's wait")
    assert _failed_rounds() == failed + 1
    published = folds.published
    l3.tables["runs"] = _runs("OH", "gov", range(1, 2))
    folds.start_fresh("runs", why="reset")
    await folds.wait()
    assert l3.statements == Counter({"runs": 1}), "the reset's rebuild ran during the round's wait"
    assert folds.published == published + 1
    assert _held(tmp_path, "runs") == _sorted(_runs("OH", "gov", range(1, 2)))
    assert _failed_rounds() == failed + 1 and clock.waits == [1.0], "the round's wait runs on, untouched"
    assert folds.unfolded, "votes' commit waits for its round"
    blocked.unlink()
    clock.end()
    await _until(lambda: not folds.unfolded, "the round tried once its wait ended folds votes' commit")
    await folds.wait()
    assert _held(tmp_path, "votes") == _sorted(rows)
    await folds.close()


class _HeldRoundWorkers:
    """the fold's worker processes, the first fold round held until the test lets it go, then failed or run."""

    def __init__(self, inner: ProcessWorkers) -> None:
        self.inner = inner
        self.entered = asyncio.Event()
        self.release: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.rounds = 0

    async def run(self, job: Any, *args: Any, inline: bool = False) -> Any:
        if job is delta_fold.fold_round:
            self.rounds += 1
            if self.rounds == 1:
                self.entered.set()
                if await self.release:
                    raise RuntimeError("the worker died mid-round")
        return await self.inner.run(job, *args, inline=inline)

    async def close(self, *, wait: bool = True) -> None:
        await self.inner.close(wait=wait)


async def test_a_rebuild_whose_wait_ends_during_a_round_that_then_fails_runs_at_once(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a rebuild owed waits behind a failed round's wait when its own wait ended while that round ran: the
    wait's end only pokes the rounds, a no-op while one runs, and the round that then failed returned, so the rebuild
    waited up to a minute, or for the next commit. Runs' rebuild failed and its wait runs; votes' round is in the worker
    when that wait ends, then fails: runs is rebuilt at once, once, the round's wait untouched, and votes' round is
    tried after its own wait."""
    _first_full(tmp_path, "votes", "runs")
    clock = _RetryClock()
    held = _HeldRoundWorkers(workers)
    l3 = _l3()
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(_votes_schema(), scope=_SCOPE), FoldedTable.of(_runs_schema(_NewestRun), scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=held,  # type: ignore[arg-type]
        retry_sleep=clock.sleep,
    )
    assert await folds.start(l3, _Generations({"votes": "inc:0", "runs": "inc:0"}), changes=_Log(), version=6) == ()
    assert not l3.statements, "the full holds both tables: nothing read"
    published = folds.published
    _fails(l3, "runs", 1)
    l3.tables["runs"] = _runs("OH", "gov", range(1, 2))
    folds.start_fresh("runs", why="reset")
    await folds.wait()
    await _until(lambda: clock.waits == [1.0], "the failed rebuild's wait")
    assert l3.statements == Counter({"runs": 1}) and folds.published == published
    writer = _Writer(tmp_path, _votes_schema(), folds)
    writer.version = 6
    rows = _votes("TX", range(3), 1) + _votes("GA", range(3), 1)
    writer.tell(writer.save(rows))
    await asyncio.wait_for(held.entered.wait(), 10.0)
    clock.end()  # the rebuild's wait ends while votes' round is in the worker
    await asyncio.sleep(0.05)
    assert l3.statements == Counter({"runs": 1}), "no rebuild while the round runs"
    failed = _failed_rounds()
    held.release.set_result(True)
    await folds.wait()
    assert _failed_rounds() == failed + 1 and clock.waits == [1.0, 1.0], "the round failed, its wait runs"
    assert l3.statements == Counter({"runs": 2}), "the rebuild ran at once, not after the round's wait"
    assert folds.published == published + 1
    assert _held(tmp_path, "runs") == _sorted(_runs("OH", "gov", range(1, 2)))
    assert folds.unfolded and held.rounds == 1, "votes' round waits for its own wait"
    clock.end()
    await _until(lambda: not folds.unfolded, "the round tried once its wait ended folds votes' commit")
    await folds.wait()
    assert held.rounds == 2 and l3.statements == Counter({"runs": 2}), "the rebuild ran once"
    assert _held(tmp_path, "votes") == _sorted(rows)
    await folds.close()


async def test_a_quiet_fold_asked_during_a_failed_round_s_wait_answers_not_folded_and_folds_once_the_wait_ends(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if ``fold_open`` answers True while a failed round's wait runs: the rounds end at once during that wait,
    so nothing was folded, yet the writer's caller logged its full current to the head before letting go of the lease.
    It answers False (its asks queued, never forcing the round before its wait ends), and the round tried once the
    wait ends folds every commit; a quiet fold asked then answers True."""
    schema = _votes_schema()
    _first_full(tmp_path, "votes")
    clock = _RetryClock()
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(schema, scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        retry_waits=(1.0, 60.0),
        retry_sleep=clock.sleep,
    )
    writer = _Writer(tmp_path, schema, folds)
    blocked = tmp_path / ".fulls" / "parts" / "votes"
    blocked.parent.mkdir(parents=True)
    blocked.write_bytes(b"not a directory")  # no part can be written: the round fails
    # two states a commit: no delta can be named as a part, so the round must write one
    rows = _votes("TX", range(3), 1) + _votes("GA", range(3), 1)
    failed = _failed_rounds()
    writer.tell(writer.save(rows))
    await folds.wait()
    assert _failed_rounds() == failed + 1 and clock.waits == [1.0]
    assert await folds.fold_open() is False, "nothing folded while the wait runs"
    assert await folds.fold_open(within=5.0) is False
    assert _failed_rounds() == failed + 1 and clock.waits == [1.0], "the quiet fold never forces the round"
    assert folds.unfolded, "the commit is still open"
    blocked.unlink()
    clock.end()
    await _until(lambda: not folds.unfolded, "the round tried once the wait ended folds the commit")
    assert await folds.fold_open() is True
    assert _held(tmp_path, "votes") == _sorted(rows)
    await folds.close()


async def test_a_failed_round_is_tried_again_after_a_doubling_wait_with_no_commit_told(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a failed fold round waits for the next commit to be tried again (a writer whose loads stop leaves its
    files unfolded for ever), or is tried without a wait (a volume refusing parts spins the worker): with no commit
    told, the same round fails again and again, each counted, its files kept; once the volume takes parts it folds
    them, no recovery by key."""
    _no_whole_read(monkeypatch)
    schema = _votes_schema()
    _first_full(tmp_path, "votes")
    rows = [
        _votes("TX", range(3), 1) + _votes("GA", range(3), 1),
        _votes("GA", range(3), 2) + _votes("NC", range(2), 2),
    ]
    held: dict[tuple[str, int], dict[str, Any]] = {}
    for chunk in rows:
        held.update({(row["state"], row["geo_id"]): row for row in chunk})
    l3 = _KeyedL3(list(held.values()))
    generations = _Generations({"votes": "inc:0"})
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(schema, scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        retry_waits=(0.05, 0.2),
    )
    assert await folds.start(l3, generations, changes=_Log(), version=6) == ()
    writer = _Writer(tmp_path, schema, folds)
    writer.version = 6
    blocked = tmp_path / ".fulls" / "parts" / "votes"
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.write_bytes(b"not a directory")
    before = _any_recovery()
    failed = _failed_rounds()
    files = []
    for count, chunk in enumerate(rows, start=1):
        file = writer.save(chunk)
        files.append(file)
        generations.tokens["votes"] = f"inc:{count}"
        writer.tell(file)
    began = time.monotonic()
    await _until(lambda: _failed_rounds() >= failed + 4, "the failed round tried again with no commit told")
    # four rounds: the first, then waits of 0.05, 0.1 and 0.2 s at least, never back to back
    assert time.monotonic() - began >= 0.3
    assert folds.unfolded == set(files), "every retried round keeps its files"
    assert _any_recovery() == before
    blocked.unlink()
    await _until(lambda: not folds.unfolded, "the retried round folded once the volume takes parts")
    await folds.wait()
    assert _any_recovery() == before, "a failed round is never swapped for a recovery by key"
    assert _held(tmp_path, "votes") == l3.held()
    await folds.close()


async def test_a_failed_round_s_file_gone_from_the_volume_is_recovered_by_key_and_the_rest_folded(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a round that fails because a file it folds is gone from the volume is retried for ever (the volume
    can never answer it, and every table's fold stops behind it), or loses that file's change: the gone file is
    handed to a recovery by key as a lost file, its record's state read from L3 by state, after one failed round."""
    _no_whole_read(monkeypatch)
    schema = _votes_schema()
    _first_full(tmp_path, "votes")
    tx, ga = _votes("TX", range(3), 1), _votes("GA", range(3), 1)
    l3 = _KeyedL3([*tx, *ga])
    generations = _Generations({"votes": "inc:0"})
    log = _Log()
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(schema, scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        retry_waits=(30.0, 60.0),
    )
    assert await folds.start(l3, generations, changes=log, version=6) == ()
    writer = _Writer(tmp_path, schema, folds)
    writer.version = 6
    kept = writer.save(ga)
    gone = writer.save(tx)
    log.append("votes", "inc:1", kept)
    log.records[("votes", "inc:2")] = EpochChange(
        table="votes", token="inc:2", keys_unknown=True, delta_file=gone, scopes=[EVERY_STATE_NAMED, "state:TX"]
    )
    (tmp_path / gone).unlink()  # its commit landed; its file is gone from the volume
    generations.tokens["votes"] = "inc:2"
    failed = _failed_rounds()
    before = _recoveries("file_lost")
    writer.tell(kept)
    writer.tell(gone)
    await folds.wait()
    assert _failed_rounds() == failed + 1, "one failed round, never retried for ever"
    assert _recoveries("file_lost") == before + 1
    assert not folds.unfolded
    assert _held(tmp_path, "votes") == l3.held(), "the gone file's change read from L3, the rest kept"
    await folds.close()


async def test_a_failed_round_s_file_the_volume_cannot_stat_is_kept_and_the_round_retried_after_its_wait(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a failed round's file whose existence check meets a volume error (EIO: an outage, not an answer) is
    taken for gone and handed to a recovery by key, an L3 read for a file that is still there: only a stat answering
    "no such file" is gone. Here a round fails (no part can be written) while the volume answers EIO for one of its
    files: nothing is handed to a recovery, the round keeps both files and waits its backoff, and once the volume heals
    the same round, tried after the wait, folds both from the volume."""
    _no_whole_read(monkeypatch)
    schema = _votes_schema()
    _first_full(tmp_path, "votes")
    # two states a commit: no delta can be named as a part, so the round must write one (and fails to)
    first, second = (
        _votes("TX", range(3), 1) + _votes("GA", range(3), 1),
        _votes("GA", range(3), 2) + _votes("NC", range(2), 2),
    )
    held = {(row["state"], row["geo_id"]): row for row in [*first, *second]}
    l3 = _KeyedL3(list(held.values()))
    generations = _Generations({"votes": "inc:0"})
    log = _Log()
    clock = _RetryClock()
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(schema, scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        retry_waits=(1.0, 60.0),
        retry_sleep=clock.sleep,
    )
    assert await folds.start(l3, generations, changes=log, version=6) == ()
    writer = _Writer(tmp_path, schema, folds)
    writer.version = 6
    kept, outage = writer.save(first), writer.save(second)
    log.append("votes", "inc:1", kept)
    log.append("votes", "inc:2", outage)
    generations.tokens["votes"] = "inc:2"
    blocked = tmp_path / ".fulls" / "parts" / "votes"
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.write_bytes(b"not a directory")  # no part can be written: the round fails
    unreachable = str(tmp_path / outage)
    real_stat = os.stat

    def stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        # the writer's own existence check alone meets the outage: the round runs in a worker process
        if os.fspath(path) == unreachable:
            raise OSError(errno.EIO, "Input/output error", unreachable)
        return real_stat(path, *args, **kwargs)

    before, failed = _any_recovery(), _failed_rounds()
    with monkeypatch.context() as patched:
        patched.setattr(os, "stat", stat)
        writer.tell(kept)
        writer.tell(outage)
        await folds.wait()
        assert _failed_rounds() == failed + 1
        assert folds.unfolded == {kept, outage}, "a file the volume could not stat is kept, never taken for gone"
        assert clock.waits == [1.0], "the round waits its backoff: nothing was handed to a recovery"
        assert _any_recovery() == before
    blocked.unlink()
    clock.end()
    await _until(lambda: not folds.unfolded, "the same round, tried after its wait, folds both files")
    await folds.wait()
    assert _any_recovery() == before, "no recovery by key for a volume outage"
    assert _held(tmp_path, "votes") == l3.held()
    await folds.close()


def _unreadable_files(table: str) -> float:
    return REGISTRY.get_sample_value("delta_fold_unreadable_files_total", {"table": table}) or 0.0


async def test_a_round_s_unreadable_file_is_recovered_by_key_and_every_other_table_folds_in_the_same_round(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a round that fails on a delta file on the volume whose bytes are damaged (its checksum does not hold)
    is retried for ever: every retry reads the same bytes, and one round folds every table, so every opted-in table's
    fold stops behind that one file. The damaged file is handed to a recovery by key as a lost file (its record's
    state read from L3 by state, never the file), counted once, and the other table's commit folds in the same round;
    nothing of either table is missing."""
    _no_whole_read(monkeypatch)
    votes_schema, runs_schema = _votes_schema(), _runs_schema(_NewestRun)
    _first_full(tmp_path, "votes", "runs")
    tx, ga = _votes("TX", range(3), 1), _votes("GA", range(3), 1)
    l3 = _KeyedL3([*tx, *ga])
    generations = _Generations({"votes": "inc:0", "runs": "inc:0"})
    log = _Log()
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(votes_schema, scope=_SCOPE), FoldedTable.of(runs_schema, scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        retry_waits=(30.0, 60.0),  # no retry inside the test: only the hand-over gets past the damaged file
    )
    assert await folds.start(l3, generations, changes=log, version=6) == ()
    votes, runs = _Writer(tmp_path, votes_schema, folds), _Writer(tmp_path, runs_schema, folds)
    votes.version = runs.version = 6
    kept = votes.save(ga)
    damaged = votes.save(tx)
    runs_rows = _runs("TX", "pres", range(3, 4)) + _runs("GA", "sen", range(2, 3))
    other = runs.save(runs_rows)
    log.append("votes", "inc:1", kept)
    log.records[("votes", "inc:2")] = EpochChange(
        table="votes", token="inc:2", keys_unknown=True, delta_file=damaged, scopes=[EVERY_STATE_NAMED, "state:TX"]
    )
    log.append("runs", "inc:1", other)
    body = bytearray(await asyncio.to_thread((tmp_path / damaged).read_bytes))
    body[len(body) // 2] ^= 0xFF  # one flipped byte: its checksum no longer holds
    (tmp_path / damaged).write_bytes(bytes(body))
    generations.tokens.update({"votes": "inc:2", "runs": "inc:1"})
    failed = _failed_rounds()
    before = _recoveries("file_lost")
    unreadable = _unreadable_files("votes")
    votes.tell(kept)
    votes.tell(damaged)
    runs.tell(other)
    await folds.wait()
    assert not folds.unfolded, "every other file folded, the other table's too"
    assert _held(tmp_path, "runs") == _sorted(runs_rows), "the other table's fold advanced in the same round"
    assert _held(tmp_path, "votes") == l3.held(), "the damaged file's change read from L3, the rest kept"
    assert _failed_rounds() == failed + 1, "one failed round, never retried for ever"
    assert _recoveries("file_lost") == before + 1, "the damaged file's change recovered by key"
    assert _unreadable_files("votes") == unreadable + 1, "counted once"
    await folds.close()


async def test_a_full_naming_a_missing_part_is_repaired_by_key_for_that_table_and_every_other_table_folds(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a current full naming a part whose file is gone stalls the fold of every table: each round stats every
    part of a committed table's full before any fold, so the round failed for every table, for ever, and nothing handed
    it on (cobalt dev 2026-12-11, two writers at one term: the first to finish deleted a part the second then
    published, ``FileNotFoundError`` in ``fold_bytes``, six failed rounds, the waiting files growing 1, 8, 14). The
    table whose part is missing is handed to the existing recovery by key (why ``part_lost``): the missing state's rows
    read from L3 by a state-led read, the table's changed keys by key, nothing of its other states or of any other
    table; the other table's commit folds in the same round, no round fails, and nothing is missing."""
    _no_whole_read(monkeypatch)
    votes_schema, runs_schema = _votes_schema(), _runs_schema(_NewestRun)
    _first_full(tmp_path, "votes", "runs")
    tx, ga, nc = _votes("TX", range(3), 1), _votes("GA", range(200), 1), _votes("NC", range(2000), 1)
    tx_now = _votes("TX", range(3), 2)
    l3 = _KeyedL3([*tx_now, *ga, *nc])
    generations = _Generations({"votes": "inc:0", "runs": "inc:0"})
    log = _Log()
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(votes_schema, scope=_SCOPE), FoldedTable.of(runs_schema, scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        retry_waits=(30.0, 60.0),  # no retry inside the test: a round retried could never get past the missing part
    )
    assert await folds.start(l3, generations, changes=log, version=6) == ()
    votes, runs = _Writer(tmp_path, votes_schema, folds), _Writer(tmp_path, runs_schema, folds)
    # three states in one commit: no delta can be named as a part, so the round writes each state's part file
    votes.version, votes.write_open = 5, False
    first = votes.save([*tx, *ga, *nc])
    log.append("votes", "inc:1", first)
    generations.tokens["votes"] = "inc:1"
    votes.tell(first)
    await folds.wait()
    lost = _part(tmp_path, "votes", "state:GA")
    assert lost is not None and lost.whole_file.startswith(".fulls/"), "GA's rows in a part file of the full's own"
    nc_part = _part(tmp_path, "votes", "state:NC")
    assert nc_part is not None
    (tmp_path / lost.whole_file).unlink()  # deleted by another holding's cleanup; the full still names it
    votes.version = runs.version = 6
    update = votes.save(tx_now)
    runs_rows = _runs("TX", "pres", range(3, 4)) + _runs("GA", "sen", range(2, 3))
    other = runs.save(runs_rows)
    log.append("votes", "inc:2", update)
    log.append("runs", "inc:1", other)
    generations.tokens.update({"votes": "inc:2", "runs": "inc:1"})
    failed, before, read_before = _failed_rounds(), _recoveries("part_lost"), len(l3.statements)
    votes.tell(update)
    runs.tell(other)
    await folds.wait()
    assert _failed_rounds() == failed, "no round fails on the missing part, so none is retried for ever"
    assert _held(tmp_path, "runs") == _sorted(runs_rows), "the other table's fold advanced in the same round"
    assert not folds.unfolded
    assert _recoveries("part_lost") == before + 1, "the table recovered by key, counted with its why"
    assert _held(tmp_path, "votes") == l3.held(), "the missing state's rows and the update read from L3"
    repaired = _part(tmp_path, "votes", "state:GA")
    assert repaired is not None and repaired.file != lost.file and (tmp_path / repaired.whole_file).exists()
    assert _part(tmp_path, "votes", "state:NC") == dataclasses.replace(nc_part, version=repaired.version), (
        "a state the repair does not reach keeps its part file as it was"
    )
    # the change-cost bound: the repair's reads are the one table's, its missing state and its changed keys alone
    # every statement reading a table (the engine's version probe reads none)
    reads = [statement for statement in l3.statements[read_before:] if "FROM " in statement[0]]
    assert reads and not any('"runs"' in sql for sql, _, _ in reads), "nothing of the other table read"
    assert all('"votes"' in sql and "WHERE" in sql for sql, _, _ in reads), "keyed reads of votes alone"
    (state_read,) = [statement for statement in reads if statement[1][:1] == (["GA"],)]
    assert state_read[2] == len(ga), "the gone state read by a state-led read: its rows alone"
    assert sum(rows for _, _, rows in reads) == len(ga) + len(tx_now), (
        "rows read: the missing state's and the changed keys', never NC's nor any other table's"
    )
    await folds.close()


async def test_a_recovery_builds_its_delta_in_a_worker_and_writes_l3_s_pages_beside_the_fulls(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a recovery (decision 28) builds, compresses or writes its recovery delta in the serving process (its
    own file writer refuses here), or holds L3's pages in memory rather than writing each beside the fulls as it is
    read (a pages file is open beside every keyed read), or leaves its scratch files; the recovered full is what L3
    holds."""
    _no_whole_read(monkeypatch)
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    held: dict[tuple[str, int], dict[str, Any]] = {}
    for chunk in (_votes("TX", range(400), 1) + _votes("GA", range(300), 1), _votes("NC", range(200), 1)):
        await writer.commit(chunk)
        held.update({(row["state"], row["geo_id"]): row for row in chunk})
    # left on the volume, never told: an update of TX, a delete of GA, and a commit that never landed
    leftovers = [writer.save(_votes("TX", range(100, 150), 7)), writer.save(deletes=[("GA", 5)])]
    held.update({(row["state"], row["geo_id"]): row for row in _votes("TX", range(100, 150), 7)})
    held.pop(("GA", 5))
    leftovers.append(writer.save(_votes("NC", range(900, 905), 9)))
    await writer.folds.close()

    def refused(*_: Any, **__: Any) -> None:
        raise AssertionError("a delta file was written in the serving process")

    monkeypatch.setattr(delta_files, "write_volume_file", refused)
    spilled: list[bool] = []

    async def beside(*args: Any, **kwargs: Any) -> Any:
        spilled.append(any((tmp_path / ".fulls" / "rebuild" / "votes").glob("*.pages.arrow")))
        return await read_keyed_arrow(*args, **kwargs)

    monkeypatch.setattr(delta_fold, "read_keyed_arrow", beside)
    reader = _KeyedL3(list(held.values()))
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    token = f"inc:{len(writer.files)}"
    assert await folds.start(reader, _Generations({"votes": token}), changes=_Log(), version=6) == ("votes",)

    assert spilled and all(spilled), "every keyed read's pages go to a file beside the fulls"
    assert _held(tmp_path, "votes") == reader.held(), "the recovered full is what L3 holds"
    assert not any((tmp_path / ".fulls" / "rebuild").rglob("*.arrow")), "the recovery's own files are removed"
    # deleted once the current and the previous full both cover them (decision 54): one later write's full, its file
    # saved by the test (the recovery's own writes were the worker's, checked above)
    monkeypatch.undo()
    await _a_full_later(writer, folds, version=6, token=f"inc:{len(writer.files) + 1}")
    assert not any((tmp_path / file).exists() for file in leftovers)
    await folds.close()


# --- one owner of the fold's bookkeeping (decision 37): callers post, the round holder applies in order ---------------


class _CountingWorkers:
    """the fold's worker processes, keeping the files each fold round was handed, in order (a seam the fold takes)."""

    def __init__(self, inner: ProcessWorkers) -> None:
        self.inner = inner
        self.folded: list[str] = []

    async def run(self, job: Any, *args: Any, inline: bool = False) -> Any:
        if job is delta_fold.fold_round:
            self.folded.extend(file for _, file, _ in args[3])
        return await self.inner.run(job, *args, inline=inline)

    async def close(self, *, wait: bool = True) -> None:
        await self.inner.close(wait=wait)


async def test_a_lost_file_asked_during_a_rebuild_s_read_is_recovered_after_the_rebuild(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a recovery asked (DeltaFolds.recover_table, decision 29) after a rebuild of the same table read its
    generation is dropped when the rebuild publishes: the rebuild's rows are current only to the generation it read,
    which may be older than the lost file's epoch, so a copy waiting for that epoch would wait forever."""
    schema = _votes_schema()
    l3 = _KeyedL3(_votes("TX", range(5), 3))
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    asked: list[asyncio.Task[None]] = []

    class _AskedDuringTheRead(_Generations):
        async def current(self, table_name: str) -> str:
            token = await super().current(table_name)
            if not asked:
                # a copy's ask lands once the rebuild has read its generation, while it reads the rows
                asked.append(
                    asyncio.get_running_loop().create_task(
                        folds.recover_table("votes", epoch="inc:9", file="votes/lost.arrow")
                    )
                )
            return token

    before, rebuilt = _recoveries("file_lost"), _rebuilds("cold_start")
    await folds.start(l3, _AskedDuringTheRead({"votes": "inc:7"}), changes=_Log(), version=5)
    await folds.wait()
    assert asked and asked[0].done()
    assert _rebuilds("cold_start") == rebuilt + 1, "no full: the table is rebuilt from L3 first"
    assert _recoveries("file_lost") == before + 1, "the ask that came during the rebuild is recovered after it"
    await folds.close()


async def test_a_commit_told_while_a_restarted_writer_relearns_is_folded_once_in_commit_order(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a commit told (DeltaFolds.committed) while a restarted writer walks its epoch log is queued twice or
    ahead of the older deltas the walk re-learns: a fold of it before them would apply an older write over a newer one,
    and twice its bytes would fold early."""
    schema = _votes_schema()
    _first_full(tmp_path, "votes")
    counting = _CountingWorkers(workers)
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(schema, scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=counting,  # type: ignore[arg-type]
    )
    writer = _Writer(tmp_path, schema, folds)
    log = _Log()
    for step in range(4):
        file = writer.save(_votes("TX", range(step * 3, step * 3 + 3), step))
        log.append("votes", f"inc:{step + 1}", file)
    walking, release = asyncio.Event(), asyncio.Event()

    class _SlowLog(_Log):
        async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
            walking.set()
            await release.wait()
            return await walk_by_count(self, table_name, after, upto)

    slow = _SlowLog()
    slow.records = log.records
    started = asyncio.get_running_loop().create_task(
        folds.start(
            _L3({"votes": []}, {"votes": ("state", "geo_id")}),
            _Generations({"votes": "inc:4"}),
            changes=slow,
            version=6,
        )
    )
    await walking.wait()
    # the newest commit lands and is told while the walk that also names it runs
    folds.committed({"votes": writer.files[3]}, {"votes": "inc:4"}, version=6, in_flight_from=None)
    await asyncio.sleep(0)
    release.set()
    await started
    await folds.wait()
    assert counting.folded == writer.files, "each delta folded once, in commit order"
    await folds.close()


async def test_a_copys_ask_for_a_full_has_a_started_fold_rebuild_it_with_no_commit_told(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a copy's ask for a table's full (``DeltaFolds.full_owed``, through the writer's recreate request) does
    not have a started fold rebuild every table the lost full held from L3, once each, and publish them at its term
    with no commit told (a writer whose load has nothing new to write never begins: Pace's ruling of 2026-11-24); if an
    ask the full can answer reads L3 at all; or if a fold not started reads anything (its writer's start rebuilds)."""
    l3, folds = _l3(), _folds(tmp_path, workers)
    generations = _Generations({"votes": "inc:7", "runs": "inc:3"})
    assert await folds.start(l3, generations, changes=_Log(), version=12) == ("runs", "votes")
    read = Counter(l3.statements)
    # the volume holds its fulls: an ask costs one manifest read, nothing from L3
    assert await folds.lacking() == ()
    assert await folds.full_owed("votes") is False
    await folds.wait()
    assert l3.statements == read
    # the volume lost its fulls (emptied): no write begins, the copy asks
    shutil.rmtree(tmp_path / ".fulls")
    assert await folds.lacking() == ("runs", "votes")
    assert await folds.full_owed("votes") is True
    await folds.wait()
    assert folds.unfolded == frozenset(), "no commit was told"
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None and manifest.term == 12 and set(manifest.tables) == {"votes", "runs"}
    assert _held(tmp_path, "votes") == _sorted(_VOTES_ROWS)
    assert l3.statements - read == Counter({"votes": 1, "runs": 1}), "each lost table read once, as a cold start"
    assert await folds.full_owed("runs") is False
    with pytest.raises(KeyError):
        await folds.full_owed("elsewhere")
    await folds.close()
    # a fold no writer started knows neither L3 nor its term: the ask is owed, and nothing is read
    unstarted = _folds(tmp_path / "other", workers)
    (tmp_path / "other").mkdir()
    assert not unstarted.started
    assert await unstarted.full_owed("votes") is True
    await unstarted.wait()
    assert current_full_manifest(tmp_path / "other") is None
    await unstarted.close()


# --- a full stamped where the epoch log can vouch from (2026-11-28) -------------------------------------------------
# A table whose every epoch aged out of the log's 24 h retention read ``:0``, like one never written; the writer's
# rebuild stamped its full there, and every copy loading it was judged aged_out and waited for ever for a recovered
# full no rebuild made (local replay: three static geography tables unsettled after a pod start > 24 h on).


async def _aged_out_log(retention: timedelta | None = None) -> tuple[FakeNatsClient, EpochGenerationSource]:
    """votes and runs each written once, another table after them, then retention takes every record but the newest:
    neither folded table has an epoch left in the log. ``retention`` declares the log's (its quiet pass interval)."""
    bus = FakeNatsClient()
    source = (
        EpochGenerationSource(bus)
        if retention is None
        else EpochGenerationSource(bus, change_retention=EpochChangeRetention(max_age=retention))
    )
    await source.advance_with_change("votes", [ChangedRow(ids=["TX", "0"])])
    await source.advance_with_change("runs", [ChangedRow(ids=["TX", "pres", "1"])])
    for each in range(3):
        await source.advance_with_change("elsewhere", [ChangedRow(ids=[f"k{each}"])])
    log = bus.change_log(EPOCH_CHANGES_BUCKET)
    state = await log.state()
    assert state is not None
    log.age_out(state.last_seq - 1)
    return bus, source


async def _head(bus: FakeNatsClient) -> str:
    state = await bus.change_log(EPOCH_CHANGES_BUCKET).state()
    assert state is not None
    return f"{state.incarnation}:{state.last_seq}"


async def _copy_current_from_full(bus: FakeNatsClient, root: Path, table: str) -> CollectionRegistry:
    """a copy starting from the full: its mark the full's floor (as ``CopyFollower._load_full`` adopts it), then the
    first catch-up; it must be current, never behind."""
    reader = EpochGenerationReader(bus)
    manifest = current_full_manifest(root)
    assert manifest is not None
    registry = CollectionRegistry()
    registry.follow_generation(table)
    registry.generation_marks.adopt_generation(table, full_table_floor(table, manifest.tables[table]))
    await registry.catch_up_generation(table, await reader.read(table), changes=reader)
    assert not registry.behind_on(table), "a copy loading the full is current, never aged_out"
    return registry


async def test_a_table_whose_epochs_aged_out_is_rebuilt_at_the_logs_newest_and_its_copies_follow_it(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a cold start's rebuild stamps a table whose epochs aged out at ``:0`` (every copy loading it then
    falls behind for ever), or if a copy marked at the stamp skips the table's next write."""
    bus, source = await _aged_out_log()
    l3, folds = _l3(), _folds(tmp_path, workers)
    assert await folds.start(l3, source, changes=EpochGenerationReader(bus), version=12) == ("runs", "votes")
    assert l3.statements == Counter({"votes": 1, "runs": 1}), "one read of each table, as before"
    head = await _head(bus)
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None
    for name in ("votes", "runs"):
        entry = manifest.tables[name]
        assert {entry.version, *(part.version for part in entry.parts)} == {head}, "stamped where the log vouches"
    registry = await _copy_current_from_full(bus, tmp_path, "votes")
    written = await source.advance_with_change("votes", [ChangedRow(ids=["TX", "9"])])
    await registry.catch_up_generation("votes", await EpochGenerationReader(bus).read("votes"), changes=source)
    assert not registry.behind_on("votes")
    assert registry.generation_marks.recorded("votes") == written, "the next write walked and applied"
    await folds.close()


async def test_a_full_left_stamped_before_the_logs_oldest_record_is_recovered_at_the_writers_start(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a full already on the volume stamped ``:0`` (the old rebuild's) stays as it is at the writer's next
    start: every copy loading it waits for a recovered full for ever. The writer recovers it by key (no leftover file:
    nothing read from L3) and publishes it at the log's newest."""
    bus, source = await _aged_out_log()
    incarnation = (await _head(bus)).rpartition(":")[0]
    stale = f"{incarnation}:0"
    rows = pa.table({"state": ["TX"], "geo_id": [0], "votes": [3], "note": ["n"]})
    part = write_full_part(tmp_path, "votes", "state:TX", rows, stale)
    runs = pa.table({"state": ["TX"], "race": ["pres"], "run": [1], "votes": [10]})
    publish_full_manifest(
        tmp_path,
        term=11,
        tables={
            "votes": FullTable(version=stale, parts=(part,)),
            "runs": FullTable(version=stale, parts=(write_full_part(tmp_path, "runs", "state:TX", runs, stale),)),
        },
    )
    l3, folds = _l3(), _folds(tmp_path, workers)
    # the start is answered once it re-learned; the quiet pass its rounds run right after recovers both stamped fulls
    assert await folds.start(l3, source, changes=EpochGenerationReader(bus), version=12) == ()
    await folds.wait()
    assert l3.statements == Counter(), "no leftover file names a key: nothing read from L3"
    head = await _head(bus)
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None
    assert manifest.tables["runs"].version == head, "runs recovered too, at the log's newest"
    entry = manifest.tables["votes"]
    assert {entry.version, *(held.version for held in entry.parts)} == {head}
    assert [held.file for held in entry.parts] == [part.file], "the part kept as it was"
    await _copy_current_from_full(bus, tmp_path, "votes")
    await folds.close()


# --- a quiet table's full moves with the log (Pace, 2026-11-28, option A) -------------------------------------------
# A full's versions are where a copy loading it walks the log from: a table nothing writes kept the version it was
# published at, and a copy started after the log's retention passed it was judged aged_out and waited for ever.


def _quiet_passes() -> float:
    """the writer's quiet passes so far, every outcome."""
    return sum(
        REGISTRY.get_sample_value("delta_fold_quiet_rounds_total", {"outcome": outcome}) or 0.0
        for outcome in ("advanced", "quiet", "stale", "no_full", "unreadable", "failed")
    )


async def _versions(root: Path, table: str) -> set[str]:
    manifest = current_full_manifest(root)
    assert manifest is not None
    entry = manifest.tables[table]
    return {entry.version, *(part.version for part in entry.parts)}


async def _commit_runs(
    writer: _Writer, folds: DeltaFolds, source: EpochGenerationSource, rows: Sequence[Mapping[str, Any]]
) -> str:
    """a commit of runs: its delta file saved, its epoch appended naming it, the fold told, its round waited for."""
    file = writer.save(rows)
    token = await source.advance_with_change("runs", [ChangedRow(ids=["TX", "pres", "9"])], delta_file=file)
    folds.committed({"runs": file}, {"runs": token}, version=writer.version, in_flight_from=None)
    await folds.wait()
    return token


async def _elsewhere(source: EpochGenerationSource) -> None:
    """other tables written (another app on the shared log): the log moves on, nothing of the folded tables."""
    for each in range(3):
        await source.advance_with_change("elsewhere", [ChangedRow(ids=[f"later{each}"])])


async def _retention_passes(bus: FakeNatsClient, stamp: str) -> None:
    """retention takes every record but the newest, past ``stamp``."""
    log = bus.change_log(EPOCH_CHANGES_BUCKET)
    state = await log.state()
    assert state is not None
    log.age_out(state.last_seq - 1)
    state = await log.state()
    assert state is not None and state.first_seq > int(stamp.rpartition(":")[2]) + 1, "the stamp aged out"


async def test_a_quiet_tables_full_moves_with_the_log_so_a_copy_started_past_the_retention_is_current(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a table rebuilt at the writer's start keeps its start's version while another folded table's rounds run
    and the log moves on: once retention passes that version, a new copy loading the full is judged aged_out and waits
    for ever. Each burst of rounds moves the quiet table's full to the log's head, the manifest alone."""
    bus, source = await _aged_out_log()
    l3, folds = _l3(), _folds(tmp_path, workers)
    await folds.start(l3, source, changes=EpochGenerationReader(bus), version=12)
    stamp = await _head(bus)
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None
    parts = {part.file for part in manifest.tables["votes"].parts}
    writer = _Writer(tmp_path, _runs_schema(_NewestRun), folds)
    writer.version = 13
    # three retention windows: other tables written, a commit of runs (its round's quiet pass), then retention takes
    # what the window passed -- votes' start stamp first
    for window in range(3):
        await _elsewhere(source)
        await _commit_runs(writer, folds, source, _runs("TX", "pres", range(10 + window, 11 + window)))
        head = await _head(bus)
        assert await _versions(tmp_path, "votes") == {head}, "moved to the log's head by the round's quiet pass"
        await _retention_passes(bus, stamp)
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None
    assert {part.file for part in manifest.tables["votes"].parts} == parts, "the manifest alone: no part rewritten"
    assert l3.statements == Counter({"votes": 1, "runs": 1}), "the start's reads alone: the pass reads no L3"
    await _copy_current_from_full(bus, tmp_path, "votes")
    await folds.close()


async def test_a_write_after_the_quiet_move_is_applied_by_every_copy(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if a write of a table landing after its full moved to the log's head is skipped by a copy loading that
    full: it lies past the head, so every copy walks it from there."""
    bus, source = await _aged_out_log()
    l3, folds = _l3(), _folds(tmp_path, workers)
    await folds.start(l3, source, changes=EpochGenerationReader(bus), version=12)
    writer = _Writer(tmp_path, _runs_schema(_NewestRun), folds)
    writer.version = 13
    await _elsewhere(source)
    await _commit_runs(writer, folds, source, _runs("TX", "pres", range(9, 10)))
    head = await _head(bus)
    assert await _versions(tmp_path, "votes") == {head}
    copies = [await _copy_current_from_full(bus, tmp_path, "votes") for _ in range(2)]
    written = await source.advance_with_change("votes", [ChangedRow(ids=["TX", "7"])])
    reader = EpochGenerationReader(bus)
    for copy in copies:
        await copy.catch_up_generation("votes", await reader.read("votes"), changes=reader)
        assert not copy.behind_on("votes")
        assert copy.generation_marks.recorded("votes") == written, "every copy walked and applied the write"
    await folds.close()


async def test_a_table_with_a_write_open_is_never_moved_until_it_ends(tmp_path: Path, workers: ProcessWorkers) -> None:
    """Flips if the quiet pass moves the full of a table this writer has a save in flight of (a write begun, its commit
    not ended, of any lane): its change is not in the full, so the full is never moved past it."""
    bus, source = await _aged_out_log()
    l3, folds = _l3(), _folds(tmp_path, workers)
    await folds.start(l3, source, changes=EpochGenerationReader(bus), version=12)
    before = await _versions(tmp_path, "votes")
    writer = _Writer(tmp_path, _runs_schema(_NewestRun), folds)
    writer.version = 13
    open_write = OWN_DELTA_SAVES.saving(["votes"], versioned_write_id(13, "open"))
    try:
        await source.advance_with_change("elsewhere", [ChangedRow(ids=["e1"])])
        passes = _quiet_passes()
        await _commit_runs(writer, folds, source, _runs("TX", "pres", range(9, 10)))
        assert _quiet_passes() == passes + 1, "the round's quiet pass ran"
        assert await _versions(tmp_path, "votes") == before, "a write of votes is open: its full stays"
    finally:
        OWN_DELTA_SAVES.settled(open_write, landed=False)
    await _commit_runs(writer, folds, source, _runs("GA", "sen", range(9, 10)))
    assert await _versions(tmp_path, "votes") == {await _head(bus)}, "moved once the write ended"
    await folds.close()


async def test_a_table_whose_rebuild_keeps_failing_waits_alone_while_every_other_table_folds_and_passes_quiet(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a failed rebuild's wait gates the fold rounds: one table's rebuild failing for as long as L3 errs on it
    stopped every table's rounds, and the quiet passes, for that whole time. Votes is reset and every read of it fails:
    runs' commits fold during votes' wait, each round's quiet pass runs, and votes is tried once a wait, the wait
    doubling; once L3 answers, votes is rebuilt."""
    bus, source = await _aged_out_log()
    clock = _RetryClock()
    l3, folds = _l3(), _folds(tmp_path, workers, retry_sleep=clock.sleep)
    await folds.start(l3, source, changes=EpochGenerationReader(bus), version=12)
    assert l3.statements == Counter({"votes": 1, "runs": 1})
    writer = _Writer(tmp_path, _runs_schema(_NewestRun), folds)
    writer.version = 13
    _fails(l3, "votes", 1000)
    l3.tables["votes"] = _votes("OH", range(3), 5)
    published = folds.published
    folds.start_fresh("votes", why="reset")
    await folds.wait()
    await _until(lambda: clock.waits == [1.0], "the failed rebuild's wait")
    assert l3.statements["votes"] == 2, "the reset's rebuild tried and failed"
    for window in range(3):
        passes = _quiet_passes()
        await _commit_runs(writer, folds, source, _runs("TX", "pres", range(10 + window, 11 + window)))
        assert not folds.unfolded, "runs' commit folds during votes' wait"
        assert _quiet_passes() == passes + 1, "the round's quiet pass ran"
    assert _runs("TX", "pres", range(12, 13))[0] in _held(tmp_path, "runs")
    assert l3.statements["votes"] == 2 and clock.waits == [1.0], "no commit tries votes' rebuild during its wait"
    clock.end()
    await _until(lambda: clock.waits == [1.0, 2.0], "votes tried once its wait ended, failed, and waits again")
    assert l3.statements["votes"] == 3, "one try a wait"
    await _commit_runs(writer, folds, source, _runs("TX", "pres", range(20, 21)))
    assert not folds.unfolded and l3.statements["votes"] == 3
    clock.end()
    await _until(lambda: clock.waits == [1.0, 2.0, 4.0], "the wait doubles")
    assert l3.statements["votes"] == 4, "one try a wait"
    assert folds.published == published
    l3.on_read = None
    clock.end()
    await _until(lambda: folds.published == published + 1, "votes rebuilt once L3 answers")
    await folds.wait()
    assert l3.statements["votes"] == 5 and clock.waits == [1.0, 2.0, 4.0]
    assert _held(tmp_path, "votes") == _sorted(_votes("OH", range(3), 5))
    await folds.close()


async def test_an_idle_writer_keeps_its_quiet_fulls_inside_the_retention_on_the_quiet_pass_interval(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a writer whose loads write nothing (no commit, no round) leaves its fulls at their start's versions
    while other tables' writes move the shared log past its retention: a new copy is then judged aged_out. The quiet
    pass interval (a quarter of the log's declared retention, the follower's) moves them with no commit told."""
    retention = timedelta(seconds=0.4)
    bus, source = await _aged_out_log(retention)
    l3, folds = _l3(), _folds(tmp_path, workers)
    await folds.start(l3, source, changes=EpochGenerationReader(bus), version=12)
    stamp = await _head(bus)
    await _elsewhere(source)
    head = await _head(bus)
    for _ in range(200):  # the interval is 0.1 s: a few passes at most
        if await _versions(tmp_path, "votes") == {head}:
            break
        await asyncio.sleep(0.02)
    assert await _versions(tmp_path, "votes") == {head}, "moved by the interval's pass, no commit told"
    assert await _versions(tmp_path, "runs") == {head}
    assert l3.statements == Counter({"votes": 1, "runs": 1}), "the pass reads no L3"
    await _retention_passes(bus, stamp)
    await _copy_current_from_full(bus, tmp_path, "votes")
    await folds.close()


# --- a copy starting past the retention never waits for the writer's quiet pass (dev 2026-12-02) --------------------
# A copy started from the volume while a running writer's full of a quiet table had a floor the log's retention had
# passed (mark 140180, log aged past it): the registry judged it aged_out, CopyFollower._wait_for_recovery waited for a
# recovered full, and the writer recovered the table only at its next quiet pass (DeltaFolds._quiet_passes, every
# quiet_pass_interval = retention / 4). Calls opened about 19 minutes after the pod started; prod 0.96.1 logs show the
# same aged_out.


async def test_a_copy_started_after_the_log_aged_past_a_running_writers_full_is_current_without_a_quiet_pass(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a copy starting from the volume, while a running writer's full of a quiet table has a floor the epoch
    log's retention already passed, has to wait for the writer's next quiet pass before the table is current.

    Arranged: the writer started and stamped its fulls at the log's head; then other tables' writes moved the log on
    and retention took every record past that stamp, with no fold round and no quiet pass between (the interval is
    10 s). A copy then starts: it loads the full (its mark the full's floor, as CopyFollower._load_full adopts it) and
    catches up; judged aged_out, it asks the writer once for the table's full (CopyFollower._ask_for_recovery, served
    by DeltaFolds.full_owed) and waits for a full it can walk from, as CopyFollower._wait_for_recovery does. The
    contract: the table is current, and answers, within a bound far under the quiet pass interval."""
    retention = timedelta(seconds=40)
    bus, source = await _aged_out_log(retention)
    l3, folds = _l3(), _folds(tmp_path, workers)
    await folds.start(l3, source, changes=EpochGenerationReader(bus), version=12)
    await folds.wait()
    stamp = await _head(bus)
    assert await _versions(tmp_path, "votes") == {stamp}, "the writer's start stamped its full at the log's head"
    state = await bus.change_log(EPOCH_CHANGES_BUCKET).state()
    interval = quiet_pass_interval(state).total_seconds()
    assert interval == 10.0, "the writer's next quiet pass is a full interval away"
    # other tables written, then retention passes the full's floor: no round of votes or runs, no quiet pass yet
    await _elsewhere(source)
    await _retention_passes(bus, stamp)
    passes = _quiet_passes()

    reader = EpochGenerationReader(bus)
    bound = 2.0
    began = time.monotonic()
    registry: CollectionRegistry | None = None
    judged: list[str] = []
    while True:
        manifest = current_full_manifest(tmp_path)
        assert manifest is not None
        candidate = CollectionRegistry()
        candidate.follow_generation("votes")
        candidate.generation_marks.adopt_generation("votes", full_table_floor("votes", manifest.tables["votes"]))
        await candidate.catch_up_generation("votes", await reader.read("votes"), changes=reader)
        if not candidate.behind_on("votes"):
            registry = candidate
            break
        judged.append(f"{manifest.name}: floor {full_table_floor('votes', manifest.tables['votes'])}")
        if len(judged) == 1:
            # the copy's one ask a wait (CopyFollower._ask_for_recovery), as the writer's recreate server answers it
            assert await folds.full_owed("votes") is False, "the full holds the table: answered present"
        if time.monotonic() - began > bound:
            break
        await asyncio.sleep(0.05)
    waited = time.monotonic() - began
    assert registry is not None, (
        f"a copy started from the volume was still aged_out on 'votes' after {waited:.1f} s: the writer's full keeps a "
        f"floor the log aged past, and the copy waits for the writer's next quiet pass (DeltaFolds._quiet_passes, every "
        f"{interval:.0f} s = retention / 4; in prod ~19 min) to recover it (CopyFollower._wait_for_recovery). Quiet "
        f"passes run meanwhile: {_quiet_passes() - passes:.0f}. Fulls judged: {judged[:1]} .. {judged[-1:]}"
    )
    assert registry.generation_marks.recorded("votes") is not None
    # and it answers: the full it loaded holds the table's rows
    assert _held(tmp_path, "votes") == _sorted(_VOTES_ROWS)
    await folds.close()


async def test_a_quiet_tables_full_of_a_lost_log_is_recovered_by_key_when_a_copy_asks_while_the_writer_runs(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a running writer leaves a quiet table's full of the lost log's incarnation as it is once NATS lost the
    log and the keeper put it back under a new one: no commit of the table since, so no round renews it, and the quiet
    pass a copy's ask runs left it alone. Every copy that cannot walk the new log from that full then waited without
    bound. Arranged in the prod state: the writer started and stamped its fulls, the log vanished, the keeper declared
    its restore, appended a restored record of votes (naming no delta file) and labelled it covering none of the lost
    log (unvouched: every follower behind); nothing of votes or runs was committed after. A copy loading the full is behind and asks once (CopyFollower._ask_for_recovery, served by
    DeltaFolds.full_owed). The contract: that ask's quiet pass owes each such table a recovery by key, the same rounds
    run it, nothing unfolded means no L3 read at all, and a copy loading the recovered full is current at or past the
    restored record."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.advance_with_change("votes", [ChangedRow(ids=["TX", "0"])])
    await source.advance_with_change("runs", [ChangedRow(ids=["TX", "pres", "1"])])
    l3, folds = _l3(), _folds(tmp_path, workers)
    await folds.start(l3, source, changes=EpochGenerationReader(bus), version=12)
    await folds.wait()
    stamp = await _head(bus)
    lost = stamp.rpartition(":")[0]
    assert await _versions(tmp_path, "votes") == {stamp}
    _no_whole_read(monkeypatch)
    read_before = Counter(l3.statements)
    # NATS loses the log; the keeper declares its restore, appends what the tables say changed, then labels it
    # the keeper held no mark it could vouch from: labelled covering none of the lost log, every follower behind
    bus.change_log(EPOCH_CHANGES_BUCKET).vanish()
    restored = await source.begin_restore(lost)
    assert restored is not None and restored != lost
    await source.finish_restore(
        [NotedChange(table="votes", rows=(ChangedRow(ids=["TX", "0"]),))],
        incarnation=restored,
        lost=lost,
        covered_from=None,
    )
    record = await EpochGenerationReader(bus).read("votes")
    assert record is not None and record.startswith(f"{restored}:")

    reader = EpochGenerationReader(bus)

    async def copy_from_full() -> CollectionRegistry:
        manifest = current_full_manifest(tmp_path)
        assert manifest is not None
        registry = CollectionRegistry()
        registry.follow_generation("votes")
        registry.generation_marks.adopt_generation("votes", full_table_floor("votes", manifest.tables["votes"]))
        await registry.catch_up_generation("votes", await reader.read("votes"), changes=reader)
        return registry

    assert (await copy_from_full()).behind_on("votes"), "a copy loading the lost log's full cannot walk the new log"
    votes_before, runs_before = (
        _recoveries("new_incarnation"),
        REGISTRY.get_sample_value(
            "delta_fold_recoveries_total", {"table": "runs", "why": "new_incarnation", "outcome": "recovered"}
        )
        or 0.0,
    )
    # the copy's one ask a wait, as the writer's recreate server answers it
    assert await folds.full_owed("votes") is False, "the full holds the table: answered present"
    await folds.wait()
    assert _recoveries("new_incarnation") == votes_before + 1, "the ask's quiet pass owed votes a recovery by key"
    assert (
        REGISTRY.get_sample_value(
            "delta_fold_recoveries_total", {"table": "runs", "why": "new_incarnation", "outcome": "recovered"}
        )
        or 0.0
    ) == runs_before + 1, "every quiet table of the lost log in the same pass"
    assert l3.statements == read_before, "nothing unfolded: no row read from L3"
    for name in ("votes", "runs"):
        versions = await _versions(tmp_path, name)
        parsed = {split_generation_token(version) for version in versions}
        assert {each[0] for each in parsed if each is not None} == {restored}, (name, versions)
    record_seq = int(record.rpartition(":")[2])
    assert all(int(version.rpartition(":")[2]) >= record_seq for version in await _versions(tmp_path, "votes")), (
        "the recovered full is at or past the restored record"
    )
    registry = await copy_from_full()
    assert not registry.behind_on("votes"), "a copy loading the recovered full is current: its wait ends"
    assert _held(tmp_path, "votes") == _sorted(_VOTES_ROWS)
    await folds.close()


# --- a restored record reaches the writer through the quiet pass ---------------------------------------------------
# A copy hearing a restored record reads nothing from L3: it waits for the writer's full at or past it
# (FullWait(token=E, inclusive=True, incarnation=E's)), and asks once (full_owed, which runs the quiet pass).

_BRACKET = (datetime(2026, 12, 5, 12, 0, tzinfo=UTC), datetime(2026, 12, 5, 12, 10, tzinfo=UTC))


async def _fileless(bus: FakeNatsClient, table: str, *, restored: bool) -> str:
    """append a keys-unknown record of ``table`` naming no file: a restore's (``restored``) or a lost write's."""
    log = bus.change_log(EPOCH_CHANGES_BUCKET)
    body = epoch_change_body(table, None, keys_unknown=True, noted_between=_BRACKET, restored=restored)
    seq = await log.append(epoch_change_key(table, None), body, msg_id=f"{table}-{restored}-{time.monotonic_ns()}")
    state = await log.state()
    assert state is not None
    return f"{state.incarnation}:{seq}"


def _restored_wait(token: str) -> FullWait:
    """what a copy hearing the restored record at ``token`` waits for (CopyFollower's restored wait)."""
    return FullWait(why="lost epoch log", token=token, inclusive=True, incarnation=token.rpartition(":")[0])


def _recovered(table: str, why: str) -> float:
    labels = {"table": table, "why": why, "outcome": "recovered"}
    return REGISTRY.get_sample_value("delta_fold_recoveries_total", labels) or 0.0


async def _writer_after_a_lost_log(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> tuple[FakeNatsClient, _L3, DeltaFolds]:
    """the prod state: the writer started and stamped both tables' fulls, then NATS lost the log and the keeper
    declared its restore (a new incarnation, nothing appended yet); nothing of votes or runs committed since. Every
    whole read of L3 fails the test from here on."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.advance_with_change("votes", [ChangedRow(ids=["TX", "0"])])
    await source.advance_with_change("runs", [ChangedRow(ids=["TX", "pres", "1"])])
    l3, folds = _l3(), _folds(tmp_path, workers)
    await folds.start(l3, source, changes=EpochGenerationReader(bus), version=12)
    await folds.wait()
    lost = (await _head(bus)).rpartition(":")[0]
    _no_whole_read(monkeypatch)
    bus.change_log(EPOCH_CHANGES_BUCKET).vanish()
    assert await source.begin_restore(lost) is not None
    return bus, l3, folds


async def _ask(folds: DeltaFolds, table: str) -> None:
    """a waiting copy's one ask (CopyFollower._ask_for_recovery), as the writer's recreate server answers it."""
    assert await folds.full_owed(table) is False
    await folds.wait()


async def test_a_restored_record_after_the_writer_recovered_moves_its_full_past_it_with_no_row_read(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a restored record appended after the writer already recovered the table under the restored log leaves
    the full below it: the copy waiting for a full at or past it (its FullWait, judged by the real short_of) then waits
    for the next write of the table. The copy's ask runs the quiet pass, which walks the table's records past its full,
    finds the restored one and recovers by key: nothing unfolded, so no L3 read; every part at or past the record."""
    bus, l3, folds = await _writer_after_a_lost_log(tmp_path, workers, monkeypatch)
    await _ask(folds, "votes")  # the new-log recovery, before the restore appended anything of votes
    below = await _versions(tmp_path, "votes")
    reads = Counter(l3.statements)
    restored = await _fileless(bus, "votes", restored=True)
    wait = _restored_wait(restored)
    assert wait.short_of("votes", current_full_manifest(tmp_path)) is not None, f"the full is below it: {below}"
    before = _recovered("votes", "log_lost")
    await _ask(folds, "votes")
    assert wait.short_of("votes", current_full_manifest(tmp_path)) is None, await _versions(tmp_path, "votes")
    assert _recovered("votes", "log_lost") == before + 1
    assert l3.statements == reads, "nothing unfolded: no row read from L3"
    assert _held(tmp_path, "votes") == _sorted(_VOTES_ROWS)
    await folds.close()


async def test_a_restored_record_before_the_writer_recovered_is_covered_by_its_one_recovery(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the restored record landing before the writer's new-log recovery leaves a full below it, or costs a
    second recovery: the one recovery reads the table's newest epoch, the record's, and stamps every part there."""
    bus, l3, folds = await _writer_after_a_lost_log(tmp_path, workers, monkeypatch)
    restored = await _fileless(bus, "votes", restored=True)
    reads = Counter(l3.statements)
    renewed, walked = _recovered("votes", "new_incarnation"), _recovered("votes", "log_lost")
    await _ask(folds, "votes")
    assert _restored_wait(restored).short_of("votes", current_full_manifest(tmp_path)) is None
    assert (_recovered("votes", "new_incarnation"), _recovered("votes", "log_lost")) == (renewed + 1, walked)
    assert l3.statements == reads
    await _ask(folds, "votes")  # asked again: nothing past the full, nothing owed
    assert _recovered("votes", "log_lost") == walked
    await folds.close()


async def test_a_record_naming_no_file_that_no_restore_wrote_never_moves_the_full_past_it(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a lost write's keys-unknown record (no file, not restored) moves the writer's full past it: today's
    reading, kept (its rows may be in no delta file, so the full would claim rows it never read). Beside a restored
    record it holds the recovery back too. Counted once, where the running writer first hears it: its list walk holds
    the table (delta_fold_unread_writes_held_total; owner, 2026-12-14), so the restored record's guard never needs to
    (a record landing after that walk is the guard's: test_a_record_naming_no_file_landing_after_the_pass_s_walk_...)."""
    bus, l3, folds = await _writer_after_a_lost_log(tmp_path, workers, monkeypatch)
    await _ask(folds, "votes")
    held = await _versions(tmp_path, "votes")
    recoveries = _recovered("votes", "log_lost")
    unread = _unread_held()
    lost_write = await _fileless(bus, "votes", restored=False)
    await _ask(folds, "votes")
    assert await _versions(tmp_path, "votes") == held, "never past a lost write's record"
    assert _unread_held() == unread + 1, "held where the running writer heard it"
    restored = await _fileless(bus, "votes", restored=True)
    await _ask(folds, "votes")
    assert await _versions(tmp_path, "votes") == held, f"held below {lost_write} beside {restored}"
    assert _recovered("votes", "log_lost") == recoveries
    assert _unread_held() == unread + 1, "said and counted once a holding"
    await folds.close()


class _AppendsBeforeRead:
    """the writer's generation source, which appends a lost write's fileless record of ``armed`` just before the
    recovery reads that table's generation: a record landing after the quiet pass's walk."""

    def __init__(self, source: EpochGenerationSource, bus: FakeNatsClient) -> None:
        self.source, self.bus = source, bus
        self.armed: str | None = None
        self.appended: str | None = None

    async def current(self, table_name: str) -> str:
        return await self.source.current(table_name)

    async def advance(self, table_name: str) -> str | None:
        return await self.source.advance(table_name)

    async def current_vouched(self, table_name: str) -> str:
        if table_name == self.armed:
            self.armed = None
            self.appended = await _fileless(self.bus, table_name, restored=False)
        return await self.source.current_vouched(table_name)


async def test_a_record_naming_no_file_landing_after_the_pass_s_walk_holds_the_recovery_back(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a restored record's recovery vouches past a lost write's fileless record appended after the quiet
    pass walked the table and before the recovery read its generation: the recovery walks again from the pass's
    start to that generation, and is held back (counted), the full left where it was."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    generations = _AppendsBeforeRead(source, bus)
    await source.advance_with_change("votes", [ChangedRow(ids=["TX", "0"])])
    await source.advance_with_change("runs", [ChangedRow(ids=["TX", "pres", "1"])])
    l3, folds = _l3(), _folds(tmp_path, workers)
    await folds.start(l3, generations, changes=EpochGenerationReader(bus), version=12)
    await folds.wait()
    lost = (await _head(bus)).rpartition(":")[0]
    _no_whole_read(monkeypatch)
    bus.change_log(EPOCH_CHANGES_BUCKET).vanish()
    assert await source.begin_restore(lost) is not None
    await _ask(folds, "votes")  # the new-log recovery, before the restore appended anything of votes
    held = await _versions(tmp_path, "votes")
    recoveries = _recovered("votes", "log_lost")
    guarded = REGISTRY.get_sample_value("delta_fold_restored_held_total", {"table": "votes"}) or 0.0
    await _fileless(bus, "votes", restored=True)
    generations.armed = "votes"
    await _ask(folds, "votes")
    assert generations.appended is not None, "the recovery read its generation after the pass's walk"
    assert await _versions(tmp_path, "votes") == held, f"never past {generations.appended}"
    assert _recovered("votes", "log_lost") == recoveries
    assert (REGISTRY.get_sample_value("delta_fold_restored_held_total", {"table": "votes"}) or 0.0) > guarded
    await folds.close()


# --- quiet-time cleanup's own records past the full are no lost log ------------------------------------------------
# Cleanup's delete commits name no file by design (EpochChange.cleanup_floor) and move no row any reader sees: the
# copies' catch-up marks one applied and reads nothing, so the writer's start, its quiet pass and a restored record's
# guard read it the same way (EpochChange.fileless_write). Cobalt dev 2026-12-14, lsf_projections: a writer started after
# a frozen, quiet stretch with cleanup running said "a folded table's epoch log was lost" for five cleanup records past
# its full, and ran a recovery that read 0 keys and republished the same content.

_CLEANUP_FLOOR = 7


def _cleanup_record(table: str, token: str, *, keys_unknown: bool = False) -> EpochChange:
    """quiet-time cleanup's own delete of ``table`` at ``token``: no file, its floor set; its keys named, or (a batch too
    big to list) its keys unknown with the notes' bracket."""
    if keys_unknown:
        return EpochChange(
            table=table, token=token, keys_unknown=True, noted_between=_BRACKET, cleanup_floor=_CLEANUP_FLOOR
        )
    return EpochChange(table=table, token=token, rows=[ChangedRow(ids=["TX", "0"])], cleanup_floor=_CLEANUP_FLOOR)


def _restored_record(table: str, token: str) -> EpochChange:
    """a log restore's own record of ``table`` at ``token``: keys unknown with the notes' bracket, naming no file by
    design, which owes the writer's start the lost-log recovery."""
    return EpochChange(table=table, token=token, keys_unknown=True, noted_between=_BRACKET, restored=True)


def _lost_write(table: str, token: str, *, keys_unknown: bool = False) -> EpochChange:
    """a write of ``table`` at ``token`` naming no file and not cleanup's: the same forms as :func:`_cleanup_record`."""
    if keys_unknown:
        return EpochChange(table=table, token=token, keys_unknown=True, noted_between=_BRACKET)
    return EpochChange(table=table, token=token, rows=[ChangedRow(ids=["TX", "0"])])


def _lost_log_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if "epoch log was lost" in record.getMessage()]


async def _restart_past(
    tmp_path: Path, workers: ProcessWorkers, record: EpochChange, *, l3_rows: Sequence[Mapping[str, Any]] | None = None
) -> tuple[tuple[str, ...], _KeyedL3, DeltaFolds, _Log]:
    """a writer that folded one commit (the log's ``inc:1``, naming its file) restarted with ``record`` past its full,
    at ``inc:2``: what its start recovered, its L3 (``l3_rows``, else the commit's rows), its folds and the log."""
    schema = _votes_schema()
    writer = _writer(tmp_path, schema, workers)
    writer.write_open = False
    rows = _votes("TX", range(5), 3)
    log = _Log()
    log.append("votes", "inc:1", await writer.commit(rows))
    log.records[("votes", "inc:2")] = record
    await writer.folds.close()
    reader = _KeyedL3(rows if l3_rows is None else l3_rows)
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    recovered = await folds.start(reader, _Generations({"votes": "inc:2"}), changes=log, version=6)
    return recovered, reader, folds, log


async def test_a_writer_started_with_cleanup_s_own_record_past_its_full_owes_no_recovery(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a writer's start (_relearn) reads quiet-time cleanup's own delete past its full, which names no file by
    design, as a lost log: it then says "a folded table's epoch log was lost", counts ``log_lost`` and runs a recovery
    that reads nothing and republishes the same full (cobalt dev 2026-12-14). Nothing is owed, said or read."""
    _no_whole_read(monkeypatch)
    before = _recoveries("log_lost")
    with caplog.at_level(logging.WARNING, logger=delta_fold.__name__):
        recovered, reader, folds, _ = await _restart_past(tmp_path, workers, _cleanup_record("votes", "inc:2"))
    assert recovered == (), "no recovery is owed for cleanup's record"
    assert _recoveries("log_lost") == before
    assert _lost_log_lines(caplog) == [], "no lost log is said"
    assert reader.statements == [], "nothing read from L3"
    assert _held(tmp_path, "votes") == _sorted(_votes("TX", range(5), 3))
    await folds.close()


def _unread_held(table: str = "votes") -> float:
    return REGISTRY.get_sample_value("delta_fold_unread_writes_held_total", {"table": table}) or 0.0


def _unread_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if "the writer has not read" in record.getMessage()]


@pytest.mark.parametrize("keys_unknown", [False, True], ids=["keys_named", "keys_unknown"])
async def test_a_write_naming_no_file_past_the_full_holds_the_full_where_it_is_loudly(
    tmp_path: Path,
    workers: ProcessWorkers,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    keys_unknown: bool,
) -> None:
    """Flips if a writer's start (_relearn) meeting a real write naming no file (not cleanup's, not a restore's) past
    its full owes the ``log_lost`` recovery: that recovery reads only what the delta files name, so it publishes past
    the record without its rows (owner, 2026-12-14). The full stays at its position, held: counted
    (delta_fold_unread_writes_held_total), said once at ERROR naming the table and the record, no recovery, no lost-log
    line, no L3 statement."""
    _no_whole_read(monkeypatch)
    before, held = _recoveries("log_lost"), _unread_held()
    with caplog.at_level(logging.WARNING, logger=delta_fold.__name__):
        recovered, reader, folds, _ = await _restart_past(
            tmp_path, workers, _lost_write("votes", "inc:2", keys_unknown=keys_unknown)
        )
    assert recovered == (), "nothing recovered past the record"
    assert _recoveries("log_lost") == before
    assert _unread_held() == held + 1
    assert _lost_log_lines(caplog) == [], "no recovery owed, so no lost log said"
    lines = _unread_lines(caplog)
    assert [line.levelno for line in lines] == [logging.ERROR], "said once, at ERROR"
    said = getattr(lines[0], "extra_data", {})
    assert said["table"] == "votes" and said["record"] == "inc:2", said
    assert reader.statements == [], "nothing read from L3"
    assert await _versions(tmp_path, "votes") == {"inc:1"}, "the full stays at its position"
    await folds.close()


async def test_a_write_naming_no_file_that_changed_a_row_never_has_the_old_value_published_past_it(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the wrong-data case comes back (diagnosis 2026-12-14): a fold at ``inc:1``, then a write naming no file
    (a hub load stopped past its prefix bound: keys unknown) changes a row in L3 at ``inc:2``, then the writer restarts.
    The old start owed a ``log_lost`` recovery that read no row (no leftover file names one) and published the part at
    ``inc:2`` holding the old value, so a copy that had refused the record loaded it as current. The published full is
    never at or past the record: a copy waiting for it stays waiting (late), and nothing is read from L3."""
    _no_whole_read(monkeypatch)
    old = _votes("TX", range(5), 3)
    changed = [{**row, "votes": 99} if row["geo_id"] == 0 else row for row in old]
    recovered, reader, folds, _ = await _restart_past(
        tmp_path, workers, _lost_write("votes", "inc:2", keys_unknown=True), l3_rows=changed
    )
    assert reader.held() == _sorted(changed), "L3 holds the write's new value"
    versions = await _versions(tmp_path, "votes")
    assert all(int(version.rpartition(":")[2]) < 2 for version in versions), f"published at or past inc:2: {versions}"
    wait = FullWait(why="file_lost", token="inc:2", inclusive=True)
    assert wait.short_of("votes", current_full_manifest(tmp_path)) is not None, "a copy waiting on it keeps waiting"
    assert _held(tmp_path, "votes") == _sorted(old), "the full holds what it held at inc:1, as of inc:1"
    assert recovered == () and reader.statements == []
    await folds.close()


async def test_a_running_writer_never_folds_past_a_write_naming_no_file_it_hears_on_its_list_walk(
    tmp_path: Path, workers: ProcessWorkers, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a running writer folds a commit told after a write naming no file (not cleanup's, not a restore's) its
    list walk already heard: the fold marks the commit's part current to the commit's token, past the record, never
    having read the record's rows. The walk (run by a copy's ask, as by every burst's end) holds the table: counted,
    said once at ERROR; the later commit is not folded and the full stays below the record. Other tables fold on."""
    bus, source = await _aged_out_log()
    l3, folds = _l3(), _folds(tmp_path, workers)
    await folds.start(l3, source, changes=EpochGenerationReader(bus), version=12)
    writer = _Writer(tmp_path, _runs_schema(_NewestRun), folds)
    writer.version = 13
    await _commit_runs(writer, folds, source, _runs("TX", "pres", range(9, 10)))
    held = _unread_held("runs")
    unread = await _fileless(bus, "runs", restored=False)
    with caplog.at_level(logging.WARNING, logger=delta_fold.__name__):
        await _ask(folds, "runs")  # the ask's pass walks the list past the record
        later = await _commit_runs(writer, folds, source, _runs("TX", "pres", range(10, 11)))
    assert int(later.rpartition(":")[2]) > int(unread.rpartition(":")[2])
    versions = await _versions(tmp_path, "runs")
    assert all(int(version.rpartition(":")[2]) < int(unread.rpartition(":")[2]) for version in versions), (
        f"folded past {unread}: {versions}"
    )
    assert _unread_held("runs") == held + 1
    lines = _unread_lines(caplog)
    assert [line.levelno for line in lines] == [logging.ERROR], "said once, at ERROR"
    assert getattr(lines[0], "extra_data", {})["record"] == unread
    await folds.close()


class _PagedNotes:
    """the change notes as a copy's catch-up pages them: one key a page; counts each page asked for."""

    def __init__(self) -> None:
        self.pages = 0

    async def noted_keys(self, table: str, **_: Any) -> NotedKeysPage:
        self.pages += 1
        return NotedKeysPage(keys=(("TX", "0"),), whole_table=False, next=None)


@pytest.mark.parametrize("cleanup", [True, False], ids=["cleanup", "lost_write"])
async def test_the_copies_reader_and_the_writer_s_start_read_one_fileless_record_alike(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch, cleanup: bool
) -> None:
    """Flips if the copies' catch-up (CollectionRegistry) and the writer's start (DeltaFolds._relearn), handed the same
    log, read one keys-unknown record naming no file differently: cleanup's own delete is marked applied by the copies,
    reading nothing, and the writer neither owes nor holds anything for it; a lost write's is paged from the notes by
    the copies and holds the writer's full where it is (owner, 2026-12-14; it once owed the lost-log recovery). The two
    once disagreed on cleanup's (cobalt dev 2026-12-14)."""
    _no_whole_read(monkeypatch)
    record = (_cleanup_record if cleanup else _lost_write)("votes", "inc:2", keys_unknown=True)
    held = _unread_held()
    recovered, _, folds, log = await _restart_past(tmp_path, workers, record)
    await folds.close()
    writer_held = _unread_held() > held

    registry = CollectionRegistry()
    registry.follow_generation("votes")
    notes = _PagedNotes()
    registry.set_noted_keys_reader(notes)
    await registry.catch_up_generation("votes", "inc:1", changes=log)
    await registry.catch_up_generation("votes", "inc:2", changes=log)
    assert registry.generation_marks.recorded("votes") == "inc:2" and registry.behind_reason("votes") is None

    copies_read_nothing = notes.pages == 0
    writer_does_nothing = recovered == () and not writer_held
    assert copies_read_nothing == writer_does_nothing, (notes.pages, recovered, writer_held)
    assert copies_read_nothing is cleanup


class _CleanupBeforeRead(_AppendsBeforeRead):
    """as :class:`_AppendsBeforeRead`, but what lands after the pass's walk is quiet-time cleanup's own delete."""

    async def current_vouched(self, table_name: str) -> str:
        if table_name == self.armed:
            self.armed = None
            self.appended = await _cleanup_appended(self.bus, table_name)
        return await self.source.current_vouched(table_name)


async def test_cleanup_s_own_record_landing_after_the_pass_s_walk_never_holds_the_recovery_back(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a restored record's recovery, walking again from the pass's start to the generation it read
    (_held_past), is held back by cleanup's own delete appended after the pass's walk: the copy waiting on the restored
    record then stays stale. The recovery runs (counted), every part at or past the restored record, nothing held back.
    A lost write's record there still holds it back
    (test_a_record_naming_no_file_landing_after_the_pass_s_walk_holds_the_recovery_back)."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    generations = _CleanupBeforeRead(source, bus)
    await source.advance_with_change("votes", [ChangedRow(ids=["TX", "0"])])
    await source.advance_with_change("runs", [ChangedRow(ids=["TX", "pres", "1"])])
    l3, folds = _l3(), _folds(tmp_path, workers)
    await folds.start(l3, generations, changes=EpochGenerationReader(bus), version=12)
    await folds.wait()
    lost = (await _head(bus)).rpartition(":")[0]
    _no_whole_read(monkeypatch)
    bus.change_log(EPOCH_CHANGES_BUCKET).vanish()
    assert await source.begin_restore(lost) is not None
    await _ask(folds, "votes")  # the new-log recovery, before the restore appended anything of votes
    recoveries = _recovered("votes", "log_lost")
    held = REGISTRY.get_sample_value("delta_fold_restored_held_total", {"table": "votes"}) or 0.0
    wait = _restored_wait(await _fileless(bus, "votes", restored=True))
    generations.armed = "votes"
    await _ask(folds, "votes")
    assert generations.appended is not None, "the recovery read its generation after the pass's walk"
    assert wait.short_of("votes", current_full_manifest(tmp_path)) is None, await _versions(tmp_path, "votes")
    assert _recovered("votes", "log_lost") == recoveries + 1
    assert (REGISTRY.get_sample_value("delta_fold_restored_held_total", {"table": "votes"}) or 0.0) == held
    await folds.close()


async def _cleanup_appended(bus: FakeNatsClient, table: str) -> str:
    """append quiet-time cleanup's own delete of ``table`` to the log, as the hub's broker records it: no file."""
    log = bus.change_log(EPOCH_CHANGES_BUCKET)
    body = epoch_change_body(table, [ChangedRow(ids=["TX", "0"])], cleanup_floor=_CLEANUP_FLOOR)
    seq = await log.append(epoch_change_key(table, None), body, msg_id=f"{table}-cleanup-{time.monotonic_ns()}")
    state = await log.state()
    assert state is not None
    return f"{state.incarnation}:{seq}"


async def test_cleanup_s_own_record_past_the_full_never_holds_a_restored_record_s_recovery_back(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the quiet pass's walk past the full (_restored_past) holds a restored record's recovery back for
    cleanup's own delete beside it: the copy waiting on the restored record then waits for the next write of the table.
    The recovery runs by key from the unfolded files (none here, so no L3 read), every part at or past the record."""
    bus, l3, folds = await _writer_after_a_lost_log(tmp_path, workers, monkeypatch)
    await _ask(folds, "votes")  # the new-log recovery, before the restore appended anything of votes
    reads = Counter(l3.statements)
    recoveries = _recovered("votes", "log_lost")
    held = REGISTRY.get_sample_value("delta_fold_restored_held_total", {"table": "votes"}) or 0.0
    await _cleanup_appended(bus, "votes")
    wait = _restored_wait(await _fileless(bus, "votes", restored=True))
    await _ask(folds, "votes")
    assert wait.short_of("votes", current_full_manifest(tmp_path)) is None, await _versions(tmp_path, "votes")
    assert _recovered("votes", "log_lost") == recoveries + 1
    assert (REGISTRY.get_sample_value("delta_fold_restored_held_total", {"table": "votes"}) or 0.0) == held
    assert l3.statements == reads, "nothing unfolded: no row read from L3"
    assert _held(tmp_path, "votes") == _sorted(_VOTES_ROWS)
    await folds.close()


class _WalkFailsOnce:
    """the writer's epoch log reader, whose ``fail_at``-th walk of ``table``'s records fails as an unreadable log does
    (``GenerationUnavailableError``); every other read answered by the real reader."""

    def __init__(self, reader: EpochGenerationReader, table: str, fail_at: int) -> None:
        self.reader, self.table, self.fail_at = reader, table, fail_at
        self.walks = 0

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return await self.reader.change(table_name, token)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        if table_name == self.table:
            self.walks += 1
            if self.walks == self.fail_at:
                raise GenerationUnavailableError(f"the log could not be read for {table_name!r}")
        return await self.reader.changes_after(table_name, after, upto)

    async def newest_epochs(self, tables: Sequence[str]) -> Any:
        return await self.reader.newest_epochs(tables)


async def _no_wait(_seconds: float) -> None:
    """a failed recheck's wait, ended at once."""


async def test_a_restored_record_s_recovery_whose_second_walk_fails_walks_again_on_its_retry(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a restored record's recovery whose walk after its generation read fails (the log unreadable once)
    loses the walk's start, so its retry vouches past a lost write's fileless record that landed after the pass's walk:
    the full would claim rows no delta file holds. The retry walks again from the pass's start and is held back."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    generations = _AppendsBeforeRead(source, bus)
    await source.advance_with_change("votes", [ChangedRow(ids=["TX", "0"])])
    await source.advance_with_change("runs", [ChangedRow(ids=["TX", "pres", "1"])])
    l3 = _l3()
    folds = _folds(tmp_path, workers, retry_sleep=_no_wait)
    changes = _WalkFailsOnce(EpochGenerationReader(bus), "votes", fail_at=0)
    await folds.start(l3, generations, changes=changes, version=12)
    await folds.wait()
    lost = (await _head(bus)).rpartition(":")[0]
    _no_whole_read(monkeypatch)
    bus.change_log(EPOCH_CHANGES_BUCKET).vanish()
    assert await source.begin_restore(lost) is not None
    await _ask(folds, "votes")  # the new-log recovery, before the restore appended anything of votes
    held = await _versions(tmp_path, "votes")
    recoveries = _recovered("votes", "log_lost")
    guarded = REGISTRY.get_sample_value("delta_fold_restored_held_total", {"table": "votes"}) or 0.0
    await _fileless(bus, "votes", restored=True)
    generations.armed = "votes"
    # the pass's walk is the next; the recovery's walk after its generation read, the one after it, fails once
    changes.fail_at = changes.walks + 2
    await _ask(folds, "votes")

    def _held_back() -> float:
        return REGISTRY.get_sample_value("delta_fold_restored_held_total", {"table": "votes"}) or 0.0

    await _until(lambda: _held_back() > guarded or _recovered("votes", "log_lost") > recoveries, "the retry acted")
    await folds.wait()
    assert generations.appended is not None, "the recovery read its generation after the pass's walk"
    assert changes.walks >= changes.fail_at + 1, "the failed walk was retried"
    assert _recovered("votes", "log_lost") == recoveries, "the retry vouched past the lost write's record"
    assert _held_back() > guarded, "the retry walked again and held the recovery back"
    assert await _versions(tmp_path, "votes") == held, f"never past {generations.appended}"
    await folds.close()


class _ResetBeforeRead:
    """the writer's generation source, which (once armed) has the table reset just as a restored record's recovery
    reads its generation: the writer's own reset committed (its file the clear, then its rows; its record naming the
    file; the fold told it) and started fresh at its token, and the read failing, so the recovery is left owed and the
    reset ends it."""

    def __init__(self, source: EpochGenerationSource, folds: DeltaFolds, root: Path, *, version: int) -> None:
        self.source, self.folds, self.root, self.version = source, folds, root, version
        self.armed: str | None = None
        self.reset: str | None = None

    async def current(self, table_name: str) -> str:
        return await self.source.current(table_name)

    async def advance(self, table_name: str) -> str | None:
        return await self.source.advance(table_name)

    async def current_vouched(self, table_name: str) -> str:
        if table_name == self.armed:
            self.armed = None
            # the reset commits as the writer commits one: its file saved, its record naming it, the fold told the file
            # at the reset's token, then the writer's own fresh start there
            writer = _Writer(self.root, _votes_schema(), self.folds)
            writer.version = self.version
            file = writer.save(_votes("NC", range(4), 8), reset=True)
            self.reset = await self.source.advance_with_change(table_name, None, reason=RESET_REASON, delta_file=file)
            assert self.reset is not None
            self.folds.committed(
                {table_name: file}, {table_name: self.reset}, version=self.version, in_flight_from=self.version
            )
            self.folds.start_fresh(table_name, why="reset", at=self.reset)
            raise GenerationUnavailableError(f"no generation of {table_name!r} yet")
        return await self.source.current_vouched(table_name)


async def test_a_restored_record_s_recovery_ended_by_a_reset_leaves_no_walk_start_for_a_later_recovery(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a restored record's owed recovery, ended by the table's reset before it ran, leaves its walk start
    behind: a later recovery owed for another cause (the log's retention passing the full) then walks the log from that
    stale start, finds a record naming no file past it and is dropped, the full kept on an aged-out floor."""
    bus, l3, folds = await _writer_after_a_lost_log(tmp_path, workers, monkeypatch)
    generations = _ResetBeforeRead(EpochGenerationSource(bus), folds, tmp_path, version=13)
    await folds.close()
    folds = _folds(tmp_path, workers)
    await folds.start(l3, generations, changes=EpochGenerationReader(bus), version=13)
    generations.folds = folds
    await folds.wait()
    await _ask(folds, "votes")  # the new-log recovery, before the restore appended anything of votes
    await _fileless(bus, "votes", restored=True)
    generations.armed = "votes"
    await _ask(folds, "votes")
    await folds.wait()
    assert generations.reset is not None, "the restored record's recovery read its generation as the table was reset"
    # past the reset's full: another table's record, then a lost write's record naming no file; the log's retention
    # then passes the first, so the epoch after the full's floor is gone (aged out) and the lost write's is held
    await EpochGenerationSource(bus).advance_with_change("runs", [ChangedRow(ids=["TX", "pres", "2"])])
    lost_write = await _fileless(bus, "votes", restored=False)
    log = bus.change_log(EPOCH_CHANGES_BUCKET)
    state = await log.state()
    assert state is not None
    log.age_out(state.last_seq - 1)
    recoveries = _recovered("votes", "log_lost")
    guarded = REGISTRY.get_sample_value("delta_fold_restored_held_total", {"table": "votes"}) or 0.0
    unread = _unread_held()
    await _ask(folds, "votes")
    await folds.wait()
    assert (REGISTRY.get_sample_value("delta_fold_restored_held_total", {"table": "votes"}) or 0.0) == guarded, (
        f"the aged-out recovery walked from a stale restored start and was held back at {lost_write}"
    )
    # the lost write past the reset's full holds the table where it is (owner, 2026-12-14): the aged-out recovery
    # would read only what the delta files name and publish past it, so none runs; it once ran here
    assert _recovered("votes", "log_lost") == recoveries, "no recovery vouches past the lost write"
    assert _unread_held() == unread + 1, f"held at {lost_write}"
    await folds.close()


async def test_many_tables_restored_at_once_each_recover_once_by_key_with_no_row_read(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a restore naming every folded table needs a copy's ask per table, reads any row from L3 when nothing
    is unfolded, or recovers a table more than once. One ask's pass walks each table past its full (one keyed read of
    the log each) and owes each one recovery; each lands at or past its restored record."""
    bus, l3, folds = await _writer_after_a_lost_log(tmp_path, workers, monkeypatch)
    await _ask(folds, "votes")
    reads = Counter(l3.statements)
    tokens = {name: await _fileless(bus, name, restored=True) for name in ("votes", "runs")}
    before = {name: _recovered(name, "log_lost") for name in tokens}
    await _ask(folds, "votes")  # one copy's ask, of one table
    for name, token in tokens.items():
        assert _restored_wait(token).short_of(name, current_full_manifest(tmp_path)) is None, name
        assert _recovered(name, "log_lost") == before[name] + 1, name
    assert l3.statements == reads, "nothing unfolded: 0 statements for every table"
    await folds.close()


# --- a trickle-written state's part keeps up with the log (Pace 2026-12-02, option A, fold side) ---------------------
# A fold round folds a state only once its deltas reach half its part (decision 10), and the quiet pass moved a full
# only when nothing of the table was written after its floor. A state written a row at a time never reached half, its
# table always had a write after the floor, so its part kept a version the log's retention passed: every copy starting
# from that full was judged aged_out (dev 2026-12-02).


def _floor_seq(root: Path, table: str) -> int:
    manifest = current_full_manifest(root)
    assert manifest is not None
    entry = manifest.tables[table]
    return min(int(version.rpartition(":")[2]) for version in (entry.version, *(part.version for part in entry.parts)))


async def test_a_trickle_written_states_part_never_falls_behind_the_logs_retention(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a state written below half its part each commit (decision 10 never folds it) keeps its part's version
    while the log moves on and its retention passes that version: the table's floor ages out, and a copy starting from
    the full waits for a recovery. The quiet pass folds such a state from the volume once its part is in the older half
    of the log's window, so the table's lowest part version stays inside the log."""
    bus, source = await _aged_out_log()
    l3, folds = _l3(), _folds(tmp_path, workers)
    await folds.start(l3, source, changes=EpochGenerationReader(bus), version=12)
    writer = _Writer(tmp_path, _votes_schema(), folds)
    writer.version = 13
    log = bus.change_log(EPOCH_CHANGES_BUCKET)

    async def commit(rows: Sequence[Mapping[str, Any]]) -> str:
        file = writer.save(rows)
        first = rows[0]
        token = await source.advance_with_change(
            "votes", [ChangedRow(ids=[first["state"], str(first["geo_id"])])], delta_file=file
        )
        folds.committed({"votes": file}, {"votes": token}, version=writer.version, in_flight_from=None)
        await folds.wait()
        return token

    # state B grown to 2,000 rows (folded: past half its part), so a row's commit is far under half of it
    await commit(_votes("GA", range(2000), 4))
    # state A written past half its part: folded at its round
    written = await commit(_votes("TX", range(5), 9))
    tx = _part(tmp_path, "votes", "state:TX")
    assert tx is not None and tx.version == written, "state A folded"
    ga = _part(tmp_path, "votes", "state:GA")
    assert ga is not None
    for window in range(4):
        for each in range(6):
            await source.advance_with_change("elsewhere", [ChangedRow(ids=[f"w{window}e{each}"])])
        # state B: one row, far under half its part's 2,000
        await commit(_votes("GA", range(window, window + 1), 50 + window))
        state = await log.state()
        assert state is not None
        log.age_out(state.last_seq - 4)  # retention takes the window's older records
        state = await log.state()
        assert state is not None
        floor = _floor_seq(tmp_path, "votes")
        assert floor >= state.first_seq, (
            f"window {window}: the full's lowest part version {floor} fell behind the log's oldest epoch "
            f"{state.first_seq}: a copy starting from it is judged aged_out"
        )
    assert l3.statements == Counter({"votes": 1, "runs": 1}), "the start's reads alone: the pass reads no L3"
    held = {(row["state"], row["geo_id"]): row["votes"] for row in _held(tmp_path, "votes")}
    assert [held[("GA", geo)] for geo in range(4)] == [50, 51, 52, 53], "state B's trickle folded into its part"
    await folds.close()


# --- an owed file: the owner writes it as its start walks its tables' records; no rebuild owed ----------------------


class TestOwedFiles:
    """a reset the platform made itself (or restored) names a file its owner owes (``EpochChange.delta_file_owed``):
    the owner's start writes it and folds it as the reset it is; with no one to write it, the table waits holding what
    it held. Never a fresh rebuild from L3, never a recovery of the table."""

    @staticmethod
    async def _past_an_owed_reset(tmp_path: Path, workers: ProcessWorkers) -> tuple[_Writer, _Log, str, Any]:
        schema = _votes_schema()
        writer = _writer(tmp_path, schema, workers)
        log = _Log()
        await writer.commit(_votes("TX", range(500), 1))
        log.append("votes", "inc:1", writer.files[-1])
        await writer.commit(_votes("TX", range(3), 2))
        log.append("votes", "inc:2", writer.files[-1])
        await writer.folds.close()
        owed = "votes/0123456789abcdef0123456789abcdef.arrow"
        log.records[("votes", "inc:3")] = EpochChange(
            table="votes",
            token="inc:3",
            whole_table=True,
            reason=RESET_REASON,
            delta_file=owed,
            delta_file_unconfirmed=True,
            delta_file_owed="cleared",
        )
        # the reset took the table's generation inc:3: the writer's next commit is inc:4
        writer.files.append(owed)
        return writer, log, owed, schema

    async def test_the_first_writer_up_writes_an_owed_reset_and_folds_it_reading_nothing(
        self, tmp_path: Path, workers: ProcessWorkers
    ) -> None:
        """Flips if a writer starting past an owed reset (no owner ran when the platform reset the table) starts the
        table fresh from L3 or recovers it, instead of writing the clear itself and folding it as the reset: the full
        then holds nothing of before the reset, and later rows on it, L3 never read."""
        writer, log, owed, schema = await self._past_an_owed_reset(tmp_path, workers)
        held = _held(tmp_path, "votes")
        assert held, "the full holds the table before the reset"
        l3 = _L3({"votes": []}, {"votes": ("state", "geo_id")})
        fresh, recovered = _rebuilds("reset"), _recoveries("log_lost")
        writer.folds = DeltaFolds(
            tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
        )
        writer.folds.confirm_owed_by(
            DeltaRecreator([FollowedTable.of(schema)], l3, log, root=tmp_path, folds=writer.folds)
        )
        await writer.folds.start(l3, _Generations({"votes": "inc:3"}), changes=log, version=6)
        await writer.folds.wait()
        assert read_delta_file_keys(tmp_path / owed, table="votes").confirmed
        assert _held(tmp_path, "votes") == []
        after = _votes("OH", range(1), 9)
        writer.version = 6
        writer.tell(writer.save(after))
        await writer.folds.wait()
        await writer.folds.close()
        assert _rebuilds("reset") == fresh and _recoveries("log_lost") == recovered
        assert l3.statements == Counter()
        assert _held(tmp_path, "votes") == _sorted(after)

    async def test_with_no_one_to_write_it_the_table_waits_holding_what_it_held_then_folds_it_once_written(
        self, tmp_path: Path, workers: ProcessWorkers
    ) -> None:
        """Flips if a writer that does not write owed files (none wired) owes the table a rebuild or a recovery at an
        owed reset, or publishes past it: its full keeps the table as it was, complete, and once the owner has written
        the file (a copy's ask reaching the recreator) the fold applies it by itself."""
        writer, log, owed, schema = await self._past_an_owed_reset(tmp_path, workers)
        before = _held(tmp_path, "votes")
        l3 = _L3({"votes": []}, {"votes": ("state", "geo_id")})
        fresh, recovered = _rebuilds("reset"), _recoveries("log_lost")
        writer.folds = DeltaFolds(
            tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
        )
        await writer.folds.start(l3, _Generations({"votes": "inc:3"}), changes=log, version=6)
        await writer.folds.wait()
        assert not (tmp_path / owed).exists()
        assert _held(tmp_path, "votes") == before, "waiting: the pre-reset table, complete"
        assert _rebuilds("reset") == fresh and _recoveries("log_lost") == recovered

        recreator = DeltaRecreator([FollowedTable.of(schema)], l3, log, root=tmp_path, folds=writer.folds)
        assert await recreator.recreate("votes", owed, "inc:3") == "recreated"
        await writer.folds.wait()
        await writer.folds.close()
        assert _held(tmp_path, "votes") == []
        assert l3.statements == Counter()

    async def test_an_owed_keys_file_met_at_the_start_is_written_and_its_keys_read_by_key(
        self, tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flips if a writer starting past an owed ``keys`` record (lost-write recovery's) folds it as rows, owes a
        rebuild, or reads L3 for more than its keys: it writes the keys-only file from the record and recovers by
        key, exactly those keys, as for any keys-only file."""
        schema = _votes_schema()
        writer = _writer(tmp_path, schema, workers)
        log = _Log()
        rows: list[dict[str, Any]] = [{"state": "TX", "geo_id": g, "votes": g, "note": f"n{g}"} for g in range(50)]
        log.append("votes", "inc:1", await writer.commit(rows))
        l3 = {(row["state"], row["geo_id"]): dict(row) for row in rows}
        l3[("TX", 3)] = {**l3[("TX", 3)], "votes": 333}
        l3.pop(("TX", 4))
        owed = "votes/0123456789abcdef0123456789abcdef.arrow"
        log.records[("votes", "inc:2")] = EpochChange(
            table="votes",
            token="inc:2",
            rows=[ChangedRow(ids=["TX", str(g)]) for g in (3, 4, 5)],
            delta_file=owed,
            delta_file_unconfirmed=True,
            delta_file_owed="keys",
            delta_file_keys_only=True,
            part=(0, 1),
        )
        await writer.folds.close()

        _no_whole_read(monkeypatch)
        before, fresh = _recoveries("keys_only_file"), _rebuilds("reset")
        reader = _KeyedL3(list(l3.values()))
        folds = DeltaFolds(
            tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
        )
        folds.confirm_owed_by(DeltaRecreator([FollowedTable.of(schema)], reader, log, root=tmp_path, folds=folds))
        await folds.start(reader, _Generations({"votes": "inc:2"}), changes=log, version=6)
        await folds.wait()

        assert read_delta_file_keys(tmp_path / owed, table="votes").keys_only
        assert _recoveries("keys_only_file") == before + 1 and _rebuilds("reset") == fresh
        assert _held(tmp_path, "votes") == reader.held(), "the recovered full is what L3 holds"
        (by_key,) = reader.statements
        assert sorted(_bound_keys(by_key)) == [("TX", "3"), ("TX", "4"), ("TX", "5")], "exactly its keys, by key"
        await folds.close()


async def test_a_file_open_of_one_state_never_lets_the_other_states_parts_fall_behind_the_logs_retention(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a file outside the fold's round (a save whose commit has not ended, or a failed load's file waiting to
    be confirmed) of one state stops the quiet pass's refold of every state of its table: the other
    states' parts keep their versions while the log moves on, the table's floor ages past the retention, and a
    recovery by key is owed. Those states are refolded and marked current; the open file stays open, never claimed."""
    bus, source = await _aged_out_log()
    l3, folds = _l3(), _folds(tmp_path, workers)
    await folds.start(l3, source, changes=EpochGenerationReader(bus), version=12)
    writer = _Writer(tmp_path, _votes_schema(), folds)
    writer.version = 13
    log = bus.change_log(EPOCH_CHANGES_BUCKET)

    async def commit(rows: Sequence[Mapping[str, Any]]) -> str:
        file = writer.save(rows)
        first = rows[0]
        token = await source.advance_with_change(
            "votes", [ChangedRow(ids=[first["state"], str(first["geo_id"])])], delta_file=file
        )
        folds.committed({"votes": file}, {"votes": token}, version=writer.version, in_flight_from=None)
        await folds.wait()
        return token

    await commit(_votes("GA", range(2000), 4))
    await commit(_votes("TX", range(5), 9))
    # a save of NC, its commit not ended for the whole test: a file outside every round
    opened = writer.save(_votes("NC", range(3), 1))
    assert OWN_DELTA_SAVES.saving(["votes"], Path(opened).stem) == [opened]
    recovered = _any_recovery()
    try:
        for window in range(4):
            for each in range(6):
                await source.advance_with_change("elsewhere", [ChangedRow(ids=[f"w{window}e{each}"])])
            await commit(_votes("GA", range(window, window + 1), 50 + window))
            state = await log.state()
            assert state is not None
            log.age_out(state.last_seq - 4)
            state = await log.state()
            assert state is not None
            floor = _floor_seq(tmp_path, "votes")
            assert floor >= state.first_seq, (
                f"window {window}: the full's lowest part version {floor} fell behind the log's oldest epoch "
                f"{state.first_seq} while one file of NC was open"
            )
        manifest = current_full_manifest(tmp_path)
        assert manifest is not None
        assert not manifest.tables["votes"].covers(opened), "the open file is never claimed folded"
        assert _part(tmp_path, "votes", "state:NC") is None, "the open file is never folded"
    finally:
        OWN_DELTA_SAVES.settled([opened], landed=False)
    assert _any_recovery() == recovered, "no recovery by key owed"
    held = {(row["state"], row["geo_id"]): row["votes"] for row in _held(tmp_path, "votes")}
    assert [held[("GA", geo)] for geo in range(4)] == [50, 51, 52, 53]
    await folds.close()


# --- the copy's columns, written in the fold's worker (FoldedTable.store, FoldedTable.computed) -----------------------


def _stored_votes() -> FoldedTable:
    """the votes as a copy holds them: votes a decimal, a computed label, the hooks named for the worker."""
    return FoldedTable.of(
        _votes_schema(), scope=_SCOPE, store=VOTES_STORE, computed=f"{copy_computed.__name__}:VOTES_COLUMNS"
    )


def _stored_folds(root: Path, workers: ProcessWorkers) -> DeltaFolds:
    return DeltaFolds(root, [_stored_votes()], retention="delete", copies=NO_COPIES, workers=workers)


def _assert_stored(root: Path, states: set[str], logged: str) -> None:
    """each state's part of the current full carries one piece in the copy's columns, its label computed; ``logged``
    (the fold's log) said when not."""
    manifest = current_full_manifest(root)
    assert manifest is not None and "votes" in manifest.tables, f"no full of votes was published: {logged}"
    parts = manifest.tables["votes"].parts
    assert {part.scope for part in parts} == {f"state:{state}" for state in states}, f"no part published: {logged}"
    for part in parts:
        assert part.layout == "pieces-1" and len(part.pieces) == 1, part
        piece = read_volume_file(root / part.pieces[0].file)
        assert piece.schema.equals(VOTES_STORE)
        expected = pc.binary_join_element_wise(piece["state"], pc.cast(piece["geo_id"], pa.string()), "-")
        assert piece[LABEL].equals(expected)


async def test_a_fold_round_writes_the_copys_columns_in_its_worker(
    tmp_path: Path, workers: ProcessWorkers, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a fold round of a table with a store schema and named hooks hands its worker anything but plain data
    (a Schema, a hooks object: ``require_plain`` refuses it and every round fails, so no full is ever published), or
    the worker does not write the copy's columns."""
    _first_full(tmp_path, "votes")
    folds = _stored_folds(tmp_path, workers)
    writer = _Writer(tmp_path, _votes_schema(), folds)
    await writer.commit(_votes("TX", range(5), 3) + _votes("GA", range(2), 4))
    await folds.close()
    _assert_stored(tmp_path, {"TX", "GA"}, caplog.text)


async def test_a_one_state_fold_round_writes_the_copys_columns_not_the_delta(
    tmp_path: Path, workers: ProcessWorkers, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a round whose delta holds one state's rows only, all of them the part's, names the delta file as the
    part (reused) for a table with a store schema: the delta is in fold columns, without the copy's pieces."""
    _first_full(tmp_path, "votes")
    folds = _stored_folds(tmp_path, workers)
    writer = _Writer(tmp_path, _votes_schema(), folds)
    await writer.commit(_votes("TX", range(5), 3))
    await folds.close()
    _assert_stored(tmp_path, {"TX"}, caplog.text)


async def test_a_rebuild_round_writes_the_copys_columns_in_its_worker(
    tmp_path: Path, workers: ProcessWorkers, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if the writer's rebuild of a table with a store schema and named hooks (no full on the volume) fails its
    worker's plain-data check, or publishes parts without the copy's columns."""
    l3 = _L3({"votes": _VOTES_ROWS}, {"votes": ("state", "geo_id")})
    folds = _stored_folds(tmp_path, workers)
    started = await folds.start(l3, _Generations({"votes": "inc:7"}), changes=_Log(), version=5)
    assert started == ("votes",), caplog.text
    await folds.close()
    _assert_stored(tmp_path, {"TX", "GA"}, caplog.text)


async def test_a_recovery_round_writes_the_copys_columns_in_its_worker(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a recovery (a lost log: the leftover files' keys read from L3) of a table with a store schema and named
    hooks fails its worker's plain-data check, or publishes parts without the copy's columns."""
    _no_whole_read(monkeypatch)
    writer = _writer(tmp_path, _votes_schema(), workers)
    held: dict[tuple[str, int], dict[str, Any]] = {}
    chunk = _votes("TX", range(40), 1) + _votes("GA", range(30), 1)
    await writer.commit(chunk)
    held.update({(row["state"], row["geo_id"]): row for row in chunk})
    writer.save(_votes("TX", range(10, 15), 7))  # left on the volume, never told
    held.update({(row["state"], row["geo_id"]): row for row in _votes("TX", range(10, 15), 7)})
    await writer.folds.close()
    folds = _stored_folds(tmp_path, workers)
    token = f"inc:{len(writer.files)}"
    reader = _KeyedL3(list(held.values()))
    started = await folds.start(reader, _Generations({"votes": token}), changes=_Log(), version=6)
    assert started == ("votes",), caplog.text
    await folds.close()
    _assert_stored(tmp_path, {"TX", "GA"}, caplog.text)


class _Pins(SetCopies):
    """copies' beats naming the full manifests they read now (``CopyBeat.fulls``): a copy's reload or start mid-read."""

    def __init__(self) -> None:
        super().__init__()
        self.pinned: tuple[str, ...] = ()

    async def positions(self) -> Any:
        self.reads += 1
        from_set = await super().positions()
        if from_set.refused is not None:
            return from_set
        return dataclasses.replace(
            from_set, beats=(*from_set.beats, CopyBeat(copy="reloading", fulls=self.pinned)) if self.pinned else ()
        )


async def test_a_fold_keeps_every_file_of_a_full_a_copy_reads_however_many_publish_and_drops_them_once_it_is_done(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the fold's sweep deletes a part of a manifest a live copy's beat says it is reading (``CopyBeat.fulls``):
    current and previous alone let a part go two publishes after it was replaced, and during the 2026-12-02 back fill
    (cobalt prod, 79 manifests in 7 minutes) three reloads of lsf_feed_why failed on a part swept under them. Flips too
    if the pinned files stay once the pin drops (the next round deletes them), or if a round whose read of the beats
    fails deletes any file of the fulls (when in doubt, keep)."""
    pins = _Pins()
    _first_full(tmp_path, "votes")
    writer = _Writer(
        tmp_path,
        _votes_schema(),
        DeltaFolds(
            tmp_path, [FoldedTable.of(_votes_schema(), scope=_SCOPE)], retention="keep", workers=workers, copies=pins
        ),
    )
    await writer.commit(_votes("GA", range(2000), 1))
    await writer.commit(_votes("TX", range(3), 1) + _votes("GA", range(3), 2))
    read = current_full_manifest(tmp_path)
    tx1 = _part(tmp_path, "votes", "state:TX")
    assert read is not None and tx1 is not None
    pins.pinned = (read.name,)
    for votes in (3, 4, 5, 6):
        await writer.commit(_votes("TX", range(3), votes))
    now = current_full_manifest(tmp_path)
    assert now is not None and now.name != read.name and now.previous != read.name, "the fold published past it"
    assert (tmp_path / tx1.whole_file).exists(), "a part of a manifest a copy reads was swept under it"
    assert (tmp_path / ".fulls" / "manifests" / read.name).exists()
    assert pins.reads >= 4, "the fold read the copies' pins once a round"

    pins.refuse("read_failed")
    await writer.commit(_votes("TX", range(3), 7))
    assert (tmp_path / tx1.whole_file).exists(), "a round whose read of the beats failed deleted a file of the fulls"

    pins.set({})
    pins.pinned = ()
    await writer.commit(_votes("TX", range(3), 8))
    assert not (tmp_path / tx1.whole_file).exists(), "the pin dropped and the next round left its part on the volume"
    assert not (tmp_path / ".fulls" / "manifests" / read.name).exists()
    await writer.folds.close()


# --- quiet-time cleanup's own records never make a table written (run 27) -------------------------------------------
# Cobalt dev 2026-12-15 (reports' diagnosis run 27): cleanup deleted superseded lsf_projections versions about 9.7 times
# a second, each delete a record of the table. The quiet pass judged a table written by its newest record, so
# lsf_projections, always with a cleanup record past its full, never moved, and each new writer holding asked a refold
# of its LA/US states for nothing. The pass now judges by the table's newest record that is not cleanup's, which the
# writer names on each cleanup record (epoch_body_naming_data) and the same keyed reads return.


async def test_a_table_whose_only_records_past_its_full_are_cleanup_s_is_quiet_at_a_writer_start(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the quiet pass after a writer's start counts quiet-time cleanup's own records as writes: votes, whose
    only records past its full's floor are cleanup's, must move to the log's head, and its states must not be asked a
    refold (``delta_fold_quiet_refolds_total``), though its parts lie in the older half of the log's window."""
    bus, source = await _aged_out_log()
    l3, folds = _l3(), _folds(tmp_path, workers)
    await folds.start(l3, source, changes=EpochGenerationReader(bus), version=12)
    await folds.wait()
    stamp = await _head(bus)
    assert await _versions(tmp_path, "votes") == {stamp}
    await folds.close()
    for _ in range(6):
        await source.advance_with_change("votes", [ChangedRow(ids=["TX", "0"])], cleanup_floor=_CLEANUP_FLOOR)
    head = await _head(bus)
    refolds = REGISTRY.get_sample_value("delta_fold_quiet_refolds_total", {"table": "votes"}) or 0.0
    reads = Counter(l3.statements)

    restarted = _folds(tmp_path, workers)
    await restarted.start(l3, source, changes=EpochGenerationReader(bus), version=13)
    await restarted.wait()
    assert await _versions(tmp_path, "votes") == {head}, "quiet: moved to the log's head past cleanup's records"
    assert (REGISTRY.get_sample_value("delta_fold_quiet_refolds_total", {"table": "votes"}) or 0.0) == refolds, (
        "no refold of a quiet table's states"
    )
    assert l3.statements == reads, "nothing read from L3"
    await restarted.close()


# --- an epoch log aged past a full's floor: the writer reads the durable list (2026-12-16) -------------------------
# Cobalt dev 2026-12-16, lsf_projections (county_data_centers, county_scores and report_settings the same): the full's
# parts at the table's version :942421; from 2026-12-15 ~00:33Z only quiet-time cleanup's records past it (38,180 of
# them in the durable list). Those written before the hub named ``newest_data`` read as data, and each later cleanup
# record of their key copies that forward, so the quiet pass never moved the floor. Then the log's retention passed it:
# the start owed a lost-log recovery, which could not place the hub's owed reset file (``owed-<hex>``, listed at
# :941718, below the floor) without the log and refused it every try, 7 refusals in 3 minutes, for ever. The writer now
# reads the list from the floor (delta_list_past) where the log no longer covers it.

#: cleanup records a hub built before ``newest_data`` wrote, then records of the same key a hub with the field wrote
#: (past one list block of 128 entries, so the list is read across blocks)
_PRE_FIELD_CLEANUPS = 3
_FIELD_CLEANUPS = 140


def _floor_rows() -> list[dict[str, Any]]:
    return _votes("TX", range(5), 3)


def _saved_write(root: Path, rows: Sequence[Mapping[str, Any]]) -> str:
    """a write's delta file on the volume, saved before its commit as a write under the lease saves it."""
    schema = _votes_schema()
    delta = TableDelta(
        name=schema.name,
        types=rail_arrow_types(schema.columns),
        key=tuple(schema.pk_columns),
        scope_column=schema.delta_scope,
    )
    delta.rows(list(rows), ["votes", "note"])
    return write_delta_file(root, delta, versioned_write_id(5, "w0001"))


async def _listed_by_the_writer(root: Path, bus: FakeNatsClient, table: str = "votes") -> None:
    """the writer's list round (``DeltaFolds._advance_list``) over every record of ``table`` the log holds past its
    list's newest entry, with the writer's own calls: the list begun at the log's front, entries made from the log's
    walk by key, written by the worker's job."""
    state = await bus.change_log(EPOCH_CHANGES_BUCKET).state()
    assert state is not None
    incarnation = state.incarnation
    front = f"{incarnation}:{max(state.held_from - 1, 0)}"
    begin_delta_list_job(str(root), (table,))
    head = as_the_pool(delta_list_head_job, str(root), table, incarnation)
    position, through = (0, front) if head is None else (head[0], head[1])
    now = await EpochGenerationSource(bus).current(table)
    walk = await EpochGenerationReader(bus).changes_after(table, through, now)
    assert walk.complete, walk
    as_the_pool(
        append_delta_list_job,
        str(root),
        table,
        incarnation,
        front,
        tuple(await delta_list_entries(position + 1, walk.changes)),
    )


async def _dev_state(
    root: Path, monkeypatch: pytest.MonkeyPatch, *, write_past: str | None = None, listed_to_floor: bool = False
) -> tuple[FakeNatsClient, str, str]:
    """2026-12-16 dev's state for votes: the hub's owed reset (its ``owed-<hex>`` clear on the volume), then a write,
    the full published at it (its parts at the table's version: the floor); past the floor only cleanup's records:
    ones a hub built before ``newest_data`` wrote, then ones of the same key a restarted hub wrote, which copy their
    newest data record forward (an inherited chain). ``write_past``: a write naming that file after the old cleanup
    records. ``listed_to_floor``: the writer listed every record through the floor, none after. Answers the bus, the
    floor and the owed file."""
    bus = FakeNatsClient()
    hub = EpochGenerationSource(bus)
    owed = _owed_clear(root, _votes_schema())
    await hub.advance_with_change("votes", None, reason=RESET_REASON, owed_delta_file=owed, owed_kind="cleared")
    floor = await hub.advance_with_change("votes", [ChangedRow(ids=["TX", "0"])])
    part = write_full_part(root, "votes", "state:TX", pa.Table.from_pylist(_floor_rows()), floor)
    publish_full_manifest(root, term=11, tables={"votes": FullTable(version=floor, parts=(part,))})
    if listed_to_floor:
        await _listed_by_the_writer(root, bus)
    with monkeypatch.context() as old_hub:
        # a hub built before the field: its cleanup records name no newest data record, and read as data
        old_hub.setattr(epoch_generation, "epoch_body_naming_data", lambda body, newest_data: body)
        for _ in range(_PRE_FIELD_CLEANUPS):
            await hub.advance_with_change("votes", [ChangedRow(ids=["TX", "0"])], cleanup_floor=_CLEANUP_FLOOR)
    # the hub restarted with the field: it reads each key's last record from the log, so it copies the old record's
    # newest data (that record itself) forward on every cleanup record after it
    restarted = EpochGenerationSource(bus)
    if write_past is not None:
        await restarted.advance_with_change("votes", [ChangedRow(ids=["NC", "0"])], delta_file=write_past)
    for _ in range(_FIELD_CLEANUPS):
        await restarted.advance_with_change("votes", [ChangedRow(ids=["TX", "0"])], cleanup_floor=_CLEANUP_FLOOR)
    _, newest = await EpochGenerationReader(bus).newest_data_epochs(("votes",))
    assert newest["votes"] > int(floor.rpartition(":")[2]), "the log's newest-data read puts data past the floor"
    return bus, floor, owed


async def _age_past_the_floor(bus: FakeNatsClient) -> str:
    """the log's retention passes the floor: every record but the newest (a cleanup record of votes) leaves it.
    Answers the head."""
    log = bus.change_log(EPOCH_CHANGES_BUCKET)
    state = await log.state()
    assert state is not None
    log.age_out(state.last_seq - 1)
    return await _head(bus)


def _votes_folds(root: Path, workers: ProcessWorkers, copies: SetCopies = NO_COPIES) -> DeltaFolds:
    return DeltaFolds(
        root,
        [FoldedTable.of(_votes_schema(), scope=_SCOPE)],
        retention="delete",
        copies=copies,
        workers=workers,
        retry_waits=(0.01, 0.01),
    )


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    """the fold's own ERROR lines."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR and record.name == delta_fold.__name__
    ]


async def test_a_log_aged_past_a_full_with_only_cleanup_listed_past_it_moves_the_full_and_recovers_nothing(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a writer started after the log's retention passed its full's floor, with only quiet-time cleanup's
    records listed past it (old ones naming no newest data record and the chain that copies them forward), owes a
    lost-log recovery: that recovery met the hub's owed reset file listed below the floor and refused it every try
    (cobalt dev 2026-12-16, lsf_projections at :942421, 7 refusals in 3 minutes). The list says nothing changed: no
    recovery, no ERROR, nothing read from L3, and the full moves to the log's head, the manifest alone."""
    bus, _, owed = await _dev_state(tmp_path, monkeypatch)
    await _listed_by_the_writer(tmp_path, bus)
    head = await _age_past_the_floor(bus)
    _no_whole_read(monkeypatch)
    before, failed = _recoveries("log_lost"), _failed_recoveries()
    reader = _KeyedL3(_floor_rows())
    folds = _votes_folds(tmp_path, workers)
    caplog.set_level(logging.INFO, logger=delta_fold.__name__)

    recovered = await folds.start(reader, EpochGenerationSource(bus), changes=EpochGenerationReader(bus), version=12)
    await folds.wait()

    assert recovered == (), "no recovery owed: the list says only cleanup's records are past the floor"
    assert _recoveries("log_lost") == before and _failed_recoveries() == failed
    assert _errors(caplog) == []
    assert await _versions(tmp_path, "votes") == {head}, "moved to the log's head by the list"
    assert _held(tmp_path, "votes") == _sorted(_floor_rows()), "every row the full held, nothing cleared"
    assert reader.statements == [], "nothing read from L3"
    assert (tmp_path / owed).exists(), "never met, never read"
    await folds.close()


async def test_a_full_whose_log_names_data_past_it_from_old_cleanup_records_moves_once_its_list_says_cleanup(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the quiet pass leaves a full at its floor while the log, which still holds every record past it, names
    data past it only because cleanup records written before ``newest_data`` read as data and each later cleanup
    record of their key copies that forward (the day before 2026-12-16 on cobalt dev: the floor never moved, so the
    log's retention later passed it). The list, read from the floor and then the log's tail, holds only cleanup's
    records: the full moves to the head, nothing read from L3, no recovery."""
    bus, floor, _ = await _dev_state(tmp_path, monkeypatch)
    head = await _head(bus)
    _no_whole_read(monkeypatch)
    before = _recoveries("log_lost")
    reader = _KeyedL3(_floor_rows())
    folds = _votes_folds(tmp_path, workers)

    assert await folds.start(reader, EpochGenerationSource(bus), changes=EpochGenerationReader(bus), version=12) == ()
    await folds.wait()

    assert await _versions(tmp_path, "votes") == {head}, f"left at its floor {floor}"
    assert _recoveries("log_lost") == before
    assert reader.statements == [], "nothing read from L3"
    await folds.close()


async def test_an_owed_reset_listed_below_the_floor_is_left_out_of_the_recovery_and_deleted_once_every_copy_is_past(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a recovery owed with the log aged past the full's floor (a write listed past it, among cleanup's
    records) refuses the hub's owed reset file (``owed-<hex>``, no version in its name) or applies its clear: the list
    read from the floor does not name it, so its record is at or below the floor and the full holds it (2026-12-16
    cobalt dev: listed at :941718 below :942421). Flips too if the owed file is never deleted (no full covers it by its
    name, so every later recovery met it), or is deleted while a copy is still behind its record."""
    write_rows = _votes("NC", range(1), 8)
    write = _saved_write(tmp_path, write_rows)
    bus, floor, owed = await _dev_state(tmp_path, monkeypatch, write_past=write)
    await _listed_by_the_writer(tmp_path, bus)
    head = await _age_past_the_floor(bus)
    incarnation = head.rpartition(":")[0]
    _no_whole_read(monkeypatch)
    failed = _failed_recoveries()
    reader = _KeyedL3([*_floor_rows(), *write_rows])
    copies = SetCopies({"behind": {"votes": f"{incarnation}:1"}})
    folds = _votes_folds(tmp_path, workers, copies)
    caplog.set_level(logging.ERROR, logger=delta_fold.__name__)

    recovered = await folds.start(reader, EpochGenerationSource(bus), changes=EpochGenerationReader(bus), version=12)
    await folds.wait()

    assert recovered == ("votes",), "a write is listed past the floor: recovered by key"
    assert _failed_recoveries() == failed and _errors(caplog) == [], "the owed clear was refused"
    assert _held(tmp_path, "votes") == _sorted([*_floor_rows(), *write_rows]), "no stale clear applied"
    _no_whole_table_read(reader)
    assert (tmp_path / owed).exists(), "a copy behind the owed record keeps it"

    copies.set({"past": {"votes": head}})
    later = write_delta_file(
        tmp_path,
        _one_row_delta(_votes("ZZ", range(1), 1)),
        versioned_write_id(12, "w0002"),
    )
    folds.committed(
        {"votes": later},
        {"votes": f"{incarnation}:{int(head.rpartition(':')[2]) + 1}"},
        version=12,
        in_flight_from=None,
    )
    await folds.wait()
    assert not (tmp_path / owed).exists(), "every copy past it and both fulls' floors past it: deleted"
    assert floor != head
    await folds.close()


def _one_row_delta(rows: Sequence[Mapping[str, Any]]) -> TableDelta:
    schema = _votes_schema()
    delta = TableDelta(
        name=schema.name,
        types=rail_arrow_types(schema.columns),
        key=tuple(schema.pk_columns),
        scope_column=schema.delta_scope,
    )
    delta.rows(list(rows), ["votes", "note"])
    return delta


async def test_a_list_that_does_not_cover_the_span_past_an_aged_floor_still_refuses_the_owed_clear_loudly(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if, with the log aged past the full's floor and the durable list ending at the floor (the cleanup records
    after it never listed), the writer moves the full, or applies or leaves out the hub's owed reset clear: nothing
    vouches for the span, so the recovery is owed, its clear refused at every try with one ERROR line counting the
    tries in a row, and the full left as it was. Late, never wrong."""
    bus, floor, owed = await _dev_state(tmp_path, monkeypatch, listed_to_floor=True)
    await _age_past_the_floor(bus)
    _no_whole_read(monkeypatch)
    failed = _failed_recoveries()
    folds = _votes_folds(tmp_path, workers)
    caplog.set_level(logging.ERROR, logger=delta_fold.__name__)

    await folds.start(
        _KeyedL3(_floor_rows()), EpochGenerationSource(bus), changes=EpochGenerationReader(bus), version=12
    )
    await _until(lambda: _failed_recoveries() >= failed + 3, "refused at each try, never applied")

    assert await _versions(tmp_path, "votes") == {floor}, "never moved on a list that cannot say"
    assert _held(tmp_path, "votes") == _sorted(_floor_rows()), "no stale clear applied"
    assert (tmp_path / owed).exists()
    said = [
        record
        for record in caplog.records
        if record.getMessage().startswith("a recovery of a table's full by key failed")
    ]
    assert [record.extra_data["failed_in_a_row"] for record in said[:3]] == [1, 2, 3]  # type: ignore[attr-defined]
    await folds.close()


async def _commit_later(root: Path, folds: DeltaFolds, head: str, write_id: str = "w0002") -> None:
    """a later write of votes, past ``head``, committed and folded, so the round's delete step runs."""
    incarnation, _, seq = head.rpartition(":")
    later = write_delta_file(root, _one_row_delta(_votes("ZZ", range(1), 1)), versioned_write_id(12, write_id))
    folds.committed({"votes": later}, {"votes": f"{incarnation}:{int(seq) + 1}"}, version=12, in_flight_from=None)
    await folds.wait()


async def test_an_owed_file_left_below_the_floor_with_no_recovery_is_placed_by_the_quiet_pass_and_deleted(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if an owed reset file (``owed-<hex>``, no version in its name) already on the volume with its record below
    the full's floor is never deleted once no recovery runs: only cleanup's records listed past the floor, the log aged
    past it, so the start owes nothing and the quiet pass moves the full by the list (2026-12-16 cobalt dev:
    ``lsf_projections/owed-01a2771256627783991d9eb66a3becd9.arrow``, record :941718, floor :942421, left for ever).
    Flips too if it is deleted while a copy is still behind its place."""
    bus, floor, owed = await _dev_state(tmp_path, monkeypatch)
    await _listed_by_the_writer(tmp_path, bus)
    head = await _age_past_the_floor(bus)
    incarnation = head.rpartition(":")[0]
    _no_whole_read(monkeypatch)
    before = _recoveries("log_lost")
    reader = _KeyedL3(_floor_rows())
    copies = SetCopies({"behind": {"votes": f"{incarnation}:1"}})
    folds = _votes_folds(tmp_path, workers, copies)

    assert await folds.start(reader, EpochGenerationSource(bus), changes=EpochGenerationReader(bus), version=12) == ()
    await folds.wait()
    assert _recoveries("log_lost") == before, "no recovery: only cleanup's records are listed past the floor"
    assert await _versions(tmp_path, "votes") == {head}, "moved to the log's head by the list"

    await _commit_later(tmp_path, folds, head)
    assert (tmp_path / owed).exists(), "a copy behind the floor keeps it"

    copies.set({"past": {"votes": head}})
    await _commit_later(tmp_path, folds, f"{incarnation}:{int(head.rpartition(':')[2]) + 1}", "w0003")
    assert not (tmp_path / owed).exists(), "both fulls' floors and every copy past it: deleted"
    assert reader.statements == [], "nothing read from L3 for it"
    assert floor != head
    await folds.close()


async def test_an_owed_file_left_below_the_floor_is_kept_when_the_list_cannot_say_it_is_held(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if the quiet pass places, and so the delete step deletes, an owed file on the volume that the walk past the
    full's floor cannot account for: the log aged past the floor and the durable list not answering for the owed file
    (here: its read naming files answers not complete). Nothing proves the full holds it, so it stays, whatever the
    copies say. Late, never wrong."""
    bus, _, owed = await _dev_state(tmp_path, monkeypatch)
    await _listed_by_the_writer(tmp_path, bus)
    head = await _age_past_the_floor(bus)
    _no_whole_read(monkeypatch)
    listed_past = delta_list_past

    async def _cannot_say_for_files(
        changes: Any, root: Path, name: str, floor: str, upto: str, *, files: Sequence[str] = (), workers: Any
    ) -> DeltaListPast:
        if files:
            return DeltaListPast(complete=False, reason="gap")
        return await listed_past(changes, root, name, floor, upto, files=files, workers=workers)

    monkeypatch.setattr(delta_fold, "delta_list_past", _cannot_say_for_files)
    folds = _votes_folds(tmp_path, workers, SetCopies({"past": {"votes": head}}))
    caplog.set_level(logging.INFO, logger=delta_fold.__name__)

    await folds.start(
        _KeyedL3(_floor_rows()), EpochGenerationSource(bus), changes=EpochGenerationReader(bus), version=12
    )
    await folds.wait()
    kept = [
        record.extra_data["kept"]  # type: ignore[attr-defined]
        for record in caplog.records
        if record.getMessage().startswith("owed delta files left on the volume placed")
    ]
    assert kept == [[owed]], "the quiet pass looked at it and placed nothing"
    await _commit_later(tmp_path, folds, head)

    assert (tmp_path / owed).exists(), "never deleted on a list that cannot say"
    await folds.close()
