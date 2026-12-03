"""The writer cuts one state's part by run when a copy asks (``docs/design-pod-delta-files.md`` decision 57).

A copy's start back fills a per-run table's older runs from the full's parts. When a newer full swept a part, the
copy took the missing runs from the current full's part of the same state; a part not cut by run (an older writer's
order, no run-range pieces) loaded whole, because no fold rewrites a state with no open deltas. The copy now asks the
writer (``DeltaRecreateRequester.ranged_part``); the writer's next fold round rewrites that one part cut by run, in its
worker process, its rows and version as they were, and every copy that asks shares that one rewrite.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from prometheus_client import REGISTRY

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

import numpy as np  # noqa: E402

from threetears.core.collections import delta_fold  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, versioned_write_id, write_delta_file  # noqa: E402
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable, fold_round  # noqa: E402
from threetears.core.collections.delta_recreate import DeltaRecreateRequester, DeltaRecreator  # noqa: E402
from threetears.nats.errors import RequestError  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    DATETIMETZ_TYPE,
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
    read_full_part,
    write_full_part,
)
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.delta_copies import NO_COPIES  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

_TABLE = "lsf"
_KEY = ("state", "run_id", "geo_id")
#: an older writer's order: its runs interleave, so no run is one range of the part, and it has no pieces
_OLDER_ORDER = ("state", "geo_id", "run_id")
_SCOPE = ("state", "state:")
_RUNS = ("run_id", "data_time")
_STATE = "state:S0"
_COLUMNS = [
    Column("state", STRING_TYPE),
    Column("run_id", BIGINT_TYPE),
    Column("geo_id", BIGINT_TYPE),
    Column("data_time", DATETIMETZ_TYPE),
    Column("votes", BIGINT_TYPE, nullable=True),
]


def _schema() -> TableSchema:
    return TableSchema(
        name=_TABLE,
        primary_key=_KEY,
        columns=_COLUMNS,
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
    )


def _arrow() -> Any:
    return pa.schema(list(rail_arrow_types(_COLUMNS).items()))


def _rows(state: str, runs: int = 8, geos: int = 400) -> Any:
    """a state's runs, each over every geo."""
    run = np.repeat(np.arange(1, runs + 1, dtype=np.int64), geos)
    geo = np.tile(np.arange(geos, dtype=np.int64), runs)
    stamps = [f"2026-11-03T20:{int(r):02d}:00.000000+00:00" for r in run]
    return pa.table(
        {
            "state": pa.array([state] * len(run)),
            "run_id": pa.array(run),
            "geo_id": pa.array(geo),
            "data_time": pa.array(stamps),
            "votes": pa.array(run * 1_000 + geo),
        }
    ).cast(_arrow())


def _sorted(rows: Any) -> Any:
    return rows.select([column.name for column in _COLUMNS]).sort_by([(column, "ascending") for column in _KEY])


def _unranged_full(root: Path) -> FullPart:
    """the current full: one state's part written in an older writer's order, no pieces. Blocking."""
    part = write_full_part(root, _TABLE, _STATE, _rows("S0"), "inc:1", key=_OLDER_ORDER)
    assert not part.cut_by_run
    publish_full_manifest(root, term=1, tables={_TABLE: FullTable(version="inc:1", parts=(part,))})
    return part


def _part(root: Path, scope: str = _STATE) -> FullPart:
    manifest = current_full_manifest(root)
    assert manifest is not None
    return next(part for part in manifest.tables[_TABLE].parts if part.scope == scope)


def _asks(outcome: str) -> float:
    return REGISTRY.get_sample_value("delta_part_range_requests_total", {"table": _TABLE, "outcome": outcome}) or 0.0


def _rewrites() -> float:
    return REGISTRY.get_sample_value("delta_fold_states_total", {"table": _TABLE, "how": "ranged"}) or 0.0


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test range part")
    try:
        yield made
    finally:
        await made.close()


def _folds(root: Path, workers: ProcessWorkers, *, runs: tuple[str, ...] | None = _RUNS) -> DeltaFolds:
    return DeltaFolds(
        root,
        [FoldedTable.of(_schema(), scope=_SCOPE, runs=runs)],
        retention="delete",
        workers=workers,
        copies=NO_COPIES,
    )


async def _commit_other_state(root: Path, folds: DeltaFolds) -> None:
    """one commit of another state: the fold holds the writer's term, as a writer that has written does."""
    delta = TableDelta(name=_TABLE, types=rail_arrow_types(_COLUMNS), key=_KEY)
    delta.rows(_rows("S9", runs=1, geos=3).to_pylist(), ["data_time", "votes"])
    file = write_delta_file(root, delta, versioned_write_id(5, "w0001"))
    folds.committed({_TABLE: file}, {_TABLE: "inc:2"}, version=5, in_flight_from=None)
    await folds.wait()


async def test_several_copies_asking_for_one_part_share_one_rewrite_cut_by_run_its_rows_and_version_as_they_were(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the writer has no ask to cut a part by run, rewrites it more than once for several copies' asks, or
    publishes it other than cut by run with exactly its rows at its version: five copies ask at once, one rewrite runs
    in the fold's round, and every ask after it is answered ``ranged`` with no other rewrite."""
    old = await asyncio.to_thread(_unranged_full, tmp_path)
    folds = _folds(tmp_path, workers)
    assert await folds.range_part(_TABLE, _STATE) == "unranged", "a fold with no term runs no round to cut it"
    await _commit_other_state(tmp_path, folds)
    rewrites, asked, shared = _rewrites(), _asks("rewrite"), _asks("shared")

    answers = await asyncio.gather(*(folds.range_part(_TABLE, _STATE) for _ in range(5)))
    await folds.wait()

    assert set(answers) == {"ranging"}, answers
    assert _rewrites() - rewrites == 1, "five copies' asks cost one rewrite"
    assert (_asks("rewrite") - asked) + (_asks("shared") - shared) == 5
    assert _asks("rewrite") - asked >= 1
    cut = await asyncio.to_thread(_part, tmp_path)
    # cut in run-range pieces (here one: a piece holds 2 MiB at least, volume_fulls.piece_bytes)
    assert cut.cut_by_run, "the part is cut in run-range pieces"
    assert cut.file != old.file and cut.version == old.version and cut.rows == old.rows
    assert _sorted(await asyncio.to_thread(read_full_part, tmp_path, cut)).equals(_sorted(_rows("S0")))

    later = await asyncio.gather(*(folds.range_part(_TABLE, _STATE) for _ in range(3)))
    await folds.wait()
    assert set(later) == {"ranged"}, "an ask after the rewrite shares its result"
    assert _rewrites() - rewrites == 1, "no other rewrite"
    assert _asks("shared") - shared >= 3
    await folds.close()


async def test_a_writer_that_cannot_cut_a_part_answers_unranged_and_publishes_nothing(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a writer whose table declares no runs rewrites a part or answers anything but ``unranged`` (the copy
    then loads the part whole, as before)."""
    old = await asyncio.to_thread(_unranged_full, tmp_path)
    folds = _folds(tmp_path, workers, runs=None)
    await _commit_other_state(tmp_path, folds)
    before = await asyncio.to_thread(current_full_manifest, tmp_path)

    assert await folds.range_part(_TABLE, _STATE) == "unranged"
    await folds.wait()

    after = await asyncio.to_thread(current_full_manifest, tmp_path)
    assert before is not None and after is not None and after.name == before.name
    assert (await asyncio.to_thread(_part, tmp_path)).file == old.file
    await folds.close()


def test_a_rewrite_holding_fewer_rows_than_the_part_is_never_published_and_answered_unranged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a round publishes a part cut by run that holds fewer rows than the part it replaces (stale is
    acceptable, missing never): the rewrite's files are deleted, the manifest is not published again, and the round
    answers the state ``unranged`` so the writer never asks a round for it again."""
    old = _unranged_full(tmp_path)
    before = current_full_manifest(tmp_path)
    assert before is not None
    real = write_full_part
    written: list[FullPart] = []

    def short(root: Path, table: str, scope: str | None, rows: Any, version: str, **kwargs: Any) -> FullPart:
        made = real(root, table, scope, rows.slice(1), version, **kwargs)  # one row lost
        written.append(made)
        return made

    monkeypatch.setattr(delta_fold, "write_full_part", short)
    plain = FoldedTable.of(_schema(), scope=_SCOPE, runs=_RUNS).plain()
    answer = fold_round(
        str(tmp_path), 1, (plain,), (), (), (), (), (), (), "keep", None, (), (), (), ((_TABLE, (_STATE,)),)
    )

    outcome, folded = answer[3], answer[4]
    assert outcome == "nothing_due"
    assert folded == ((_TABLE, _STATE, "unranged", old.rows),)
    after = current_full_manifest(tmp_path)
    assert after is not None and after.name == before.name, "nothing published"
    assert written and not any((tmp_path / file).exists() for file in written[0].own_files()), "its files deleted"


async def test_the_writer_answers_the_ask_through_its_recreator_and_an_older_writer_reads_it_as_a_full_s_ask() -> None:
    """Flips if the ask's body is not one a 0.96.5 writer reads as an ask for the table's full (``want: full``, no
    states, no file: it answers ``present``, which tells the copy the ask is not known), or if a 0.96.6 writer ever
    answers it ``present`` rather than through its fold."""

    class _Sent:
        """the copy's transport: keeps the body it sends, and answers as no transport would (the copy hears failed)."""

        def __init__(self) -> None:
            self.bodies: list[bytes] = []

        async def request_raw(self, *, subject: Any, payload: bytes, timeout: Any = None) -> bytes:
            self.bodies.append(payload)
            raise RequestError("kept, not sent")

    sent = _Sent()
    assert await DeltaRecreateRequester(sent, "deployment").ranged_part(_TABLE, _STATE) == "failed"
    [body] = sent.bodies
    # what a 0.96.5 writer decodes as an ask for the table's full: want full, no states, no file (it ignores range)
    assert json.loads(body) == {"table": _TABLE, "want": "full", "range": _STATE}

    class _Folds:
        def __init__(self) -> None:
            self.asked: list[tuple[str, str]] = []

        async def range_part(self, table: str, scope: str) -> str:
            self.asked.append((table, scope))
            return "ranging"

    table = FollowedTable(name=_TABLE, key=_KEY, columns=tuple(_COLUMNS), scope=_SCOPE, delta_files=True, runs=_RUNS)
    folds = _Folds()
    writer = DeltaRecreator([table], None, None, folds=folds)  # type: ignore[arg-type]
    assert await writer.answer(body) == b"ranging"
    assert folds.asked == [(_TABLE, _STATE)]
    unwired = DeltaRecreator([table], None, None)  # type: ignore[arg-type]
    assert await unwired.answer(body) == b"unranged", "a writer with no fold to cut answers unranged, never present"
