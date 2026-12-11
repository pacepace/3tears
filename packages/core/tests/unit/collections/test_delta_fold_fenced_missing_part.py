"""A let-go writer's fold round that meets a file a later writer's clean-up deleted is the fenced round, not a failure.

Why (dev replay, two pods sharing one volume, 2026-12-11): four ERRORs "a delta fold round failed" in 40 minutes, each
a ``FileNotFoundError`` opening a full's part under ``.fulls/parts/``, each followed about a second later by the same
pod's WARNING that a later writer's full is current. The let-go writer's round read the full current at its own term,
the next holder then published fulls of the next term and deleted the parts they replaced, and the round's read of one
failed. The round is checked against the term at its start and at its publish, never between.

Each fold round here runs in the test process (``_HookedRounds``) with its fold of a state handed in (``fold_step``):
the step does what the later holder did meanwhile (publishes a full of a later term) and then fails as the part's read
failed. With no later full, the same failure stays the failed round it always was.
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
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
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


async def _one_commit(root: Path, rounds: _HookedRounds, clock: _RetryClock) -> tuple[DeltaFolds, str]:
    """a writer at term ``_VERSION`` over the first full (term 1, no part yet), one commit of a state with no part:
    due at once, so the round folds it."""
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
