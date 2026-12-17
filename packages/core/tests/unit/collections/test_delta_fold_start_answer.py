"""A writer's start (``DeltaFolds.start``) is answered as soon as its own part is done: the holding claimed, the log
re-learned and any full the volume lacks rebuilt. The due round, an asked round and the quiet pass run after it, behind
every commit, never with the start's caller waiting on them.

Why (dev replay, two pods, 2026-12-11): answered only once the rounds ended, a start waited for whatever was posted
while it ran. One took 28.3 s, against 1.0 to 2.3 s usually, because the pod's own let-go round of 142 states (26.8 s)
was posted 0.9 s after the start began, and the next holding's load then waited 19.5 s on that start.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from threetears.core.collections import delta_fold  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    TableDelta,
    read_volume_file,
    versioned_write_id,
    write_delta_file,
)
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    current_full_manifest,
    publish_full_manifest,
)
from threetears.core.exceptions import GenerationUnavailableError  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.delta_copies import NO_COPIES  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

_SCOPE = ("state", "state:")
#: how long, on the real clock, the test waits for the start's answer before calling it held behind the round
_ANSWER_WITHIN_SECONDS = 10.0
_VERSION = 5

_SCHEMA = TableSchema(
    name="votes",
    primary_key=("state", "geo_id"),
    columns=[Column("state", STRING_TYPE), Column("geo_id", BIGINT_TYPE), Column("votes", BIGINT_TYPE, nullable=True)],
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test delta fold start answer")
    try:
        yield made
    finally:
        await made.close()


class _HeldFirstRound:
    """the fold's worker processes, keeping the files each fold round took, the first round held in the worker until
    the test lets it go."""

    def __init__(self, inner: ProcessWorkers) -> None:
        self.inner = inner
        self.rounds: list[tuple[str, ...]] = []
        self.entered = asyncio.Event()
        self.release: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def run(self, job: Any, *args: Any, inline: bool = False) -> Any:
        if job is delta_fold.fold_round:
            self.rounds.append(tuple(file for _, file, _ in args[3]))
            if len(self.rounds) == 1:
                self.entered.set()
                await self.release
        return await self.inner.run(job, *args, inline=inline)

    async def close(self, *, wait: bool = True) -> None:
        await self.inner.close(wait=wait)


class _NoL3:
    """the writer's L3: never read, as the volume holds the table's full."""

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        raise AssertionError(f"the start read L3: {sql}")


class _Generations:
    def __init__(self, tokens: Mapping[str, str]) -> None:
        self.tokens = dict(tokens)

    async def current(self, table_name: str) -> str:
        return self.tokens[table_name]

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("a start advances nothing")


class _GatedLog:
    """the NATS epoch log: each commit's record naming its delta file; its walk held until the test lets it go, or
    failed when ``fails``."""

    def __init__(self, *, fails: bool = False) -> None:
        self.records: dict[tuple[str, str], EpochChange] = {}
        self.walking = asyncio.Event()
        self.go = asyncio.Event()
        self.fails = fails

    def append(self, table: str, token: str, delta_file: str) -> None:
        self.records[(table, token)] = EpochChange(
            table=table, token=token, rows=[ChangedRow(ids=["k"])], delta_file=delta_file
        )

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get((table_name, token))

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        self.walking.set()
        await self.go.wait()
        if self.fails:
            raise GenerationUnavailableError("the epoch log could not be read")
        return await walk_by_count(self, table_name, after, upto)


def _votes(state: str, geo_ids: range, votes: int) -> list[dict[str, Any]]:
    return [{"state": state, "geo_id": geo_id, "votes": votes} for geo_id in geo_ids]


def _save(root: Path, rows: Sequence[Mapping[str, Any]], number: int) -> str:
    delta = TableDelta(
        name="votes", types=rail_arrow_types(_SCHEMA.columns), key=tuple(_SCHEMA.pk_columns), scope_column=None
    )
    delta.rows(list(rows), ["votes"])
    return write_delta_file(root, delta, versioned_write_id(_VERSION, f"w{number:04d}"))


def _held(root: Path) -> list[dict[str, Any]]:
    manifest = current_full_manifest(root)
    assert manifest is not None
    return [
        {column: row[column] for column in ("state", "geo_id", "votes")}
        for part in manifest.tables["votes"].parts
        for row in read_volume_file(root / part.whole_file).to_pylist()
    ]


def _restarted(root: Path, workers: _HeldFirstRound, log: _GatedLog) -> tuple[DeltaFolds, list[str]]:
    """a volume whose full holds votes with nothing folded, and two commits the log names that a restarted writer
    re-learns."""
    publish_full_manifest(root, term=1, tables={"votes": FullTable(version="inc:0")})
    files = [_save(root, _votes("TX", range(3), 1), 1), _save(root, _votes("GA", range(2), 2), 2)]
    for number, file in enumerate(files, start=1):
        log.append("votes", f"inc:{number}", file)
    folds = DeltaFolds(
        root,
        [FoldedTable.of(_SCHEMA, scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,  # type: ignore[arg-type]
    )
    return folds, files


async def test_a_start_is_answered_while_the_asked_round_posted_during_it_is_still_in_the_worker(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a writer's start waits for a round posted while it ran (a let-go ``fold_open``) instead of answering
    once its walk of the log and its recheck are done; if that round, let go, does not publish what it folded; or if a
    commit told after the start returned is not folded exactly once, in the round after."""
    held, log = _HeldFirstRound(workers), _GatedLog()
    folds, files = _restarted(tmp_path, held, log)
    started = asyncio.get_running_loop().create_task(
        folds.start(_NoL3(), _Generations({"votes": "inc:2"}), changes=log, version=_VERSION)
    )
    await log.walking.wait()
    # the pod lets go while its start walks the log: the quiet fold is posted behind the start
    asked = asyncio.get_running_loop().create_task(folds.fold_open())
    await asyncio.sleep(0)  # the let-go posts its ask, then waits for the rounds
    log.go.set()
    await held.entered.wait()
    done, _ = await asyncio.wait({started}, timeout=_ANSWER_WITHIN_SECONDS)
    assert started in done, "the start is answered while the asked round is still in the worker"
    assert started.result() == (), "nothing rebuilt: the volume held the full"
    assert not asked.done() and held.rounds == [tuple(files)], "the asked round, re-learned files and all, is held"
    # a commit told after the start returned
    later = _save(tmp_path, _votes("OH", range(4), 3), 3)
    folds.committed({"votes": later}, {"votes": "inc:3"}, version=_VERSION, in_flight_from=None)
    held.release.set_result(None)
    assert await asked is True, "the asked round, let go, folds"
    await folds.wait()
    published = _held(tmp_path)
    assert all(row in published for row in _votes("TX", range(3), 1) + _votes("GA", range(2), 2)), (
        "the asked round published the re-learned commits"
    )
    taken = [file for files_of_round in held.rounds for file in files_of_round]
    assert taken.count(later) == 1 and later not in held.rounds[0], "the later commit folded once, after the held round"
    assert later in held.rounds[1], "in the round right after"
    await folds.close()


async def test_a_start_whose_walk_of_the_log_fails_still_fails_with_nothing_folded(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a start answered early swallows its walk's failure: the log that cannot be read must reach the start's
    caller, and no round fold anything of a writer whose start failed."""
    held, log = _HeldFirstRound(workers), _GatedLog(fails=True)
    folds, _files = _restarted(tmp_path, held, log)
    log.go.set()
    with pytest.raises(GenerationUnavailableError, match="could not be read"):
        await folds.start(_NoL3(), _Generations({"votes": "inc:2"}), changes=log, version=_VERSION)
    await folds.wait()
    assert held.rounds == [], "nothing folded"
    await folds.close()
