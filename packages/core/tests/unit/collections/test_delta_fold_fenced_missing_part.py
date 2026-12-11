"""A let-go writer's fold round that meets a file a later writer's clean-up deleted is the fenced round, not a failure.

Why (dev replay, two pods sharing one volume, 2026-12-11): four ERRORs "a delta fold round failed" in 40 minutes, each
a ``FileNotFoundError`` opening a full's part under ``.fulls/parts/``, each followed about a second later by the same
pod's WARNING that a later writer's full is current. The let-go writer's round read the full current at its own term,
the next holder then published fulls of the next term and deleted the parts they replaced, and the round's read of one
failed. The round is checked against the term at its start and at its publish, never between.

Each fold round here runs in the test process (``_HookedRounds``) with its fold of a state handed in (``fold_step``):
the step does what the later holder did meanwhile (publishes a full of a later term) and then fails as the part's read
failed. With no later full, the same failure stays the failed round it always was.

The same rule holds for the other reads between a round's term check and its publish: a commit's delta file a fold
round shares before its term check, a rebuild's staged rows file (the next holder's rebuild clears them), and a
recovery's held part. Each fenced answer names the file it found gone.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from prometheus_client import REGISTRY

pa = pytest.importorskip("pyarrow")

from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402
from threetears.core.collections import delta_fold  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, versioned_write_id, write_delta_file  # noqa: E402
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable, rebuild_round, recovery_round  # noqa: E402
from threetears.core.collections.delta_list import begin_delta_list_job  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullPart,
    FullTable,
    current_full_manifest,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.delta_copies import NO_COPIES  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

_SCOPE = ("state", "state:")
#: the writer's term: above the first full's (1), below the later holder's
_VERSION = 5
_LATER = 15
#: the part the round opens, as the replay's error named one
_GONE = ".fulls/parts/votes/0193d1e2.arrow"
_FENCED = "a later writer's full is current: this writer's lease was taken"
_FAILED = "a delta fold round failed"

_SCHEMA = TableSchema(
    name="votes",
    primary_key=("state", "geo_id"),
    columns=[Column("state", STRING_TYPE), Column("geo_id", BIGINT_TYPE), Column("votes", BIGINT_TYPE, nullable=True)],
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)


class _HookedRounds:
    """the fold's worker processes, but each fold round runs here, in the test process, with ``step`` as its fold of a
    state; every other job goes to the worker."""

    def __init__(self, inner: ProcessWorkers, step: Callable[..., tuple[FullPart, str]]) -> None:
        self.inner = inner
        self.step = step

    async def run(self, job: Any, *args: Any, inline: bool = False) -> Any:
        hooked = job is delta_fold.fold_round
        answer = as_the_pool(job, *args, fold_step=self.step) if hooked else await self.inner.run(job, *args)
        return answer

    async def close(self, *, wait: bool = True) -> None:
        await self.inner.close(wait=wait)


class _RetryClock:
    """a fold's sleep for a failed round's wait: each wait asked is kept, and runs until the test ends."""

    def __init__(self) -> None:
        self.waits: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        await asyncio.get_running_loop().create_future()


def _part_gone(root: Path, *, later_term: int | None) -> Callable[..., tuple[FullPart, str]]:
    """a fold of a state whose part's file is gone: first, with ``later_term``, the later holder's full of that term is
    published (its clean-up is what deleted the part); then the read fails as pyarrow's open of a gone file fails."""

    def step(base: Path, table: Any, scope: str | None, part: FullPart | None, shares: Any) -> tuple[FullPart, str]:
        if later_term is not None:
            ours = current_full_manifest(root)
            assert ours is not None
            publish_full_manifest(root, term=later_term, tables=dict(ours.tables))
        raise FileNotFoundError(2, f"Failed to open local file '{root / _GONE}'. Detail: [errno 2] No such file")

    return step


def _rounds(outcome: str) -> float:
    return REGISTRY.get_sample_value("delta_fold_rounds_total", {"outcome": outcome}) or 0.0


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test delta fold fenced missing part")
    try:
        yield made
    finally:
        await made.close()


def _never_folded(*args: Any) -> tuple[FullPart, str]:
    raise AssertionError("the round folded a state: its commit's file was gone before any fold")


def _later_holder_took(root: Path, file: str) -> None:
    """what the next holder did between the let-go writer's commit and its round: published its full of a later term,
    then deleted the commit's covered delta file."""
    ours = current_full_manifest(root)
    assert ours is not None
    publish_full_manifest(root, term=_LATER, tables=dict(ours.tables))
    (root / file).unlink()


async def _one_commit(
    root: Path, rounds: _HookedRounds, clock: _RetryClock, *, meanwhile: Callable[[Path, str], None] | None = None
) -> tuple[DeltaFolds, str]:
    """a writer at term ``_VERSION`` over the first full (term 1, no part yet), one commit of a state with no part:
    due at once, so the round folds it. ``meanwhile`` runs after the commit's file is saved, before it is told."""
    publish_full_manifest(root, term=1, tables={"votes": FullTable(version="inc:0")})
    folds = DeltaFolds(
        root,
        [FoldedTable.of(_SCHEMA, scope=_SCOPE)],
        retention="delete",
        copies=NO_COPIES,
        workers=rounds,  # type: ignore[arg-type]  # the pool's run and close, as _HeldFirstRound hands in
        retry_sleep=clock.sleep,
    )
    delta = TableDelta(
        name="votes", types=rail_arrow_types(_SCHEMA.columns), key=("state", "geo_id"), scope_column="state"
    )
    delta.rows([{"state": "TX", "geo_id": geo_id, "votes": 1} for geo_id in range(3)], ["votes"])
    file = write_delta_file(root, delta, versioned_write_id(_VERSION, "w0001"))
    if meanwhile is not None:
        meanwhile(root, file)
    folds.committed({"votes": file}, {"votes": "inc:1"}, version=_VERSION, in_flight_from=_VERSION)
    await folds.wait()
    return folds, file


async def test_a_round_whose_part_a_later_writer_deleted_is_fenced_not_failed(
    tmp_path: Path, workers: ProcessWorkers, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a round that fails on a gone file while a later writer's full is current is counted, logged or retried
    as a failed round (ERROR, ``failed``, a retry wait) rather than answered as the fenced round: the stale warning
    naming the later full, outcome ``stale``, the commit's file kept unfolded and nothing published."""
    failed, stale = _rounds("failed"), _rounds("stale")
    clock = _RetryClock()
    rounds = _HookedRounds(workers, _part_gone(tmp_path, later_term=_LATER))
    with caplog.at_level(logging.INFO, logger=delta_fold.__name__):
        folds, file = await _one_commit(tmp_path, rounds, clock)
    later = current_full_manifest(tmp_path)
    assert later is not None and later.term == _LATER, "the later holder's full is current"
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == [], "no ERROR: the fenced round is no failure"
    assert _rounds("failed") == failed, "never counted failed"
    assert _rounds("stale") == stale + 1, "counted as the fenced round it is"
    assert clock.waits == [], "no failed round's retry wait"
    fenced = [record for record in caplog.records if record.getMessage().startswith(_FENCED)]
    assert len(fenced) == 1 and fenced[0].levelno == logging.WARNING
    assert getattr(fenced[0], "extra_data")["manifest"] == later.name, "the warning names the later full"
    assert _GONE in getattr(fenced[0], "extra_data")["missing"], "the warning names the file the round found gone"
    assert folds.unfolded == {file}, "the round's file is kept, as every stale round keeps it"
    assert current_full_manifest(tmp_path) == later, "the fenced round publishes nothing"
    await folds.close()


async def test_a_round_whose_part_is_gone_under_its_own_full_still_fails(
    tmp_path: Path, workers: ProcessWorkers, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a gone file with no later writer's full current stops being the failed round it was: one ERROR, counted
    ``failed``, the retry's wait started, the file kept for the round tried after it, nothing published."""
    failed, stale = _rounds("failed"), _rounds("stale")
    clock = _RetryClock()
    rounds = _HookedRounds(workers, _part_gone(tmp_path, later_term=None))
    with caplog.at_level(logging.ERROR, logger=delta_fold.__name__):
        folds, file = await _one_commit(tmp_path, rounds, clock)
    failures = [record for record in caplog.records if record.getMessage().startswith(_FAILED)]
    assert len(failures) == 1 and failures[0].levelno == logging.ERROR
    assert "Failed to open local file" in getattr(failures[0], "extra_data")["error"]
    assert _rounds("failed") == failed + 1 and _rounds("stale") == stale
    assert clock.waits == [1.0], "the failed round's wait"
    assert folds.unfolded == {file}, "a failed round keeps its file"
    current = current_full_manifest(tmp_path)
    assert current is not None and current.term == 1, "nothing published"
    await folds.close()


async def test_a_round_whose_commit_s_file_a_later_writer_deleted_is_fenced_not_failed(
    tmp_path: Path, workers: ProcessWorkers, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a round whose commit's delta file is gone (the next holder folded it and deleted it as covered) while
    a later writer's full is current fails, as the read of the commit's file (its shares) comes before the round's term
    check: an ERROR, counted ``failed``, a retry wait. It is the fenced round: the stale warning naming the later full
    and the missing file, outcome ``stale``, nothing published."""
    failed, stale = _rounds("failed"), _rounds("stale")
    clock = _RetryClock()
    rounds = _HookedRounds(workers, _never_folded)
    with caplog.at_level(logging.INFO, logger=delta_fold.__name__):
        folds, file = await _one_commit(tmp_path, rounds, clock, meanwhile=_later_holder_took)
    later = current_full_manifest(tmp_path)
    assert later is not None and later.term == _LATER, "the later holder's full is current"
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == [], "no ERROR: the fenced round is no failure"
    assert _rounds("failed") == failed, "never counted failed"
    assert _rounds("stale") == stale + 1, "counted as the fenced round it is"
    assert clock.waits == [], "no failed round's retry wait"
    fenced = [record for record in caplog.records if record.getMessage().startswith(_FENCED)]
    assert len(fenced) == 1 and fenced[0].levelno == logging.WARNING
    assert getattr(fenced[0], "extra_data")["manifest"] == later.name, "the warning names the later full"
    assert file in getattr(fenced[0], "extra_data")["missing"], "the warning names the commit's file found gone"
    assert current_full_manifest(tmp_path) == later, "the fenced round publishes nothing"
    await folds.close()


def _rows_file(root: Path, name: str) -> str:
    """a rebuild's staged rows file of three rows of one state, as the writer's read writes it under .fulls/rebuild."""
    file = f".fulls/rebuild/votes/{name}.arrow"
    (root / file).parent.mkdir(parents=True, exist_ok=True)
    rows = pa.table(
        {"state": ["TX"] * 3, "geo_id": [0, 1, 2], "votes": [1, 1, 1]},
        schema=pa.schema([("state", pa.string()), ("geo_id", pa.int64()), ("votes", pa.int64())]),
    )
    with pa.OSFile(str(root / file), "wb") as sink, pa.ipc.new_file(sink, rows.schema) as writer:
        writer.write_table(rows)
    return file


def test_a_rebuild_whose_rows_a_later_writer_cleared_is_fenced_not_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a rebuild that finds its staged rows file gone (the next holder's rebuild clears .fulls/rebuild at its
    start) while a later writer's full is current raises, failing the rebuild, rather than answering ``stale`` as its
    publish's fence does, the later full and the missing file named, nothing published."""
    publish_full_manifest(tmp_path, term=1, tables={"votes": FullTable(version="inc:0")})
    file = _rows_file(tmp_path, "staged")

    def taken_meanwhile(root: str, tables: tuple[str, ...]) -> tuple[str, ...]:
        # after the rebuild's term check, before its read: the next holder published and cleared the rows
        _later_holder_took(tmp_path, file)
        return begin_delta_list_job(root, tables)

    monkeypatch.setattr(delta_fold, "begin_delta_list_job", taken_meanwhile)
    plain = FoldedTable.of(_SCHEMA, scope=_SCOPE).plain()
    staged = (("votes", (file,), "inc:1", 3),)
    answer = as_the_pool(rebuild_round, str(tmp_path), _VERSION, (plain,), staged, None, (), (), (), "keep", ())
    later = current_full_manifest(tmp_path)
    assert later is not None and later.term == _LATER
    assert answer[0] == "stale" and answer[1] == later.name, "the fenced rebuild names the later full"
    assert file in answer[-1], "the missing rows file is named"


def _recovery_over_a_part(root: Path) -> tuple[FullPart, str]:
    """the first full (term 1) holding one state's part, and a recovery delta of that state."""
    rows = pa.table(
        {"state": ["TX"] * 3, "geo_id": [0, 1, 2], "votes": [1, 1, 1]},
        schema=pa.schema([("state", pa.string()), ("geo_id", pa.int64()), ("votes", pa.int64())]),
    )
    part = write_full_part(root, "votes", "state:TX", rows, "inc:1", key=("state", "geo_id"), scope_column="state")
    publish_full_manifest(root, term=1, tables={"votes": FullTable(version="inc:1", parts=(part,))})
    delta = TableDelta(
        name="votes", types=rail_arrow_types(_SCHEMA.columns), key=("state", "geo_id"), scope_column="state"
    )
    delta.rows([{"state": "TX", "geo_id": 0, "votes": 2}], ["votes"])
    return part, write_delta_file(root, delta, versioned_write_id(_VERSION, "r0001"))


def _part_deleted(root: Path, part: FullPart, *, later: bool) -> Callable[..., list[Any]]:
    """the recovery's sharing, after which its held part is gone: the next holder (with ``later``, its full of a later
    term published first) folded the state and deleted the part it replaced."""

    def step(base: Path, table: Any, file: str, token: str, sizes: Any) -> list[Any]:
        if later:
            ours = current_full_manifest(root)
            assert ours is not None
            publish_full_manifest(root, term=_LATER, tables=dict(ours.tables))
        for own in part.own_files():
            (root / own).unlink()
        return [("votes", "state:TX", file, token, 1)]

    return step


def test_a_recovery_whose_part_a_later_writer_deleted_is_fenced_not_failed(tmp_path: Path) -> None:
    """Flips if a recovery that finds its held part gone while a later writer's full is current raises, failing the
    recovery, rather than answering ``stale`` as its publish's fence does: the later full and the missing part named,
    nothing published, no part it wrote left behind."""
    part, file = _recovery_over_a_part(tmp_path)
    plain = FoldedTable.of(_SCHEMA, scope=_SCOPE).plain()
    answer = as_the_pool(
        recovery_round,
        str(tmp_path),
        _VERSION,
        plain,
        file,
        "inc:2",
        (),
        (),
        "keep",
        None,
        (),
        share_step=_part_deleted(tmp_path, part, later=True),
    )
    later = current_full_manifest(tmp_path)
    assert later is not None and later.term == _LATER
    assert answer[0] == "stale" and answer[1] == later.name, "the fenced recovery names the later full"
    assert part.own_files()[0] in answer[-1], "the missing part is named"


def test_a_recovery_whose_part_is_gone_under_its_own_full_still_fails(tmp_path: Path) -> None:
    """Flips if a recovery's held part gone with no later writer's full current stops being the failure it was: the
    recovery raises, and nothing is published."""
    part, file = _recovery_over_a_part(tmp_path)
    plain = FoldedTable.of(_SCHEMA, scope=_SCOPE).plain()
    with pytest.raises(FileNotFoundError):
        as_the_pool(
            recovery_round,
            str(tmp_path),
            _VERSION,
            plain,
            file,
            "inc:2",
            (),
            (),
            "keep",
            None,
            (),
            share_step=_part_deleted(tmp_path, part, later=False),
        )
    current = current_full_manifest(tmp_path)
    assert current is not None and current.term == 1, "nothing published"
