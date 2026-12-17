"""A start from the volume hashes each of a full's parts once: its plan's job verifies the part and hands its identity
along (``delta_files.CheckedFile``), each back fill step's page carries it, and the apply worker skips the hash while
the file on disk is still that one; a part replaced or rewritten between steps is verified in full again.

Why (2026-12-02, ``test_copy_start_newest_first_budget``): each back fill step re-read and hashed every part it
touched, and with runs ordered by time across states nearly every step touched every part: the 9,000,000-row table was
hashed about 36 times in one start.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import os
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

import numpy as np  # noqa: E402

import threetears.core.collections.delta_files as delta_files  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    DeltaFileUnreadableError,
    checked_volume_body,
    part_rows_of,
)
from threetears.core.collections.schema_backed import BIGINT_TYPE, DATETIMETZ_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.collections.shared_copy import (  # noqa: E402
    part_files_page,
    part_runs_job,
)
from threetears.core.collections.volume_fulls import (  # noqa: E402
    START_PLAN_ORDER,
    FullPart,
    VolumeFulls,
    take_segment,
    write_full_part,
)
from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402

_KEY = ("state", "run_id", "geo_id")
_RUNS = 6
_RUN_ROWS = 50
_TABLE = FollowedTable(
    name="projections",
    key=_KEY,
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="run_id", column_type=BIGINT_TYPE),
        Column(name="geo_id", column_type=STRING_TYPE),
        Column(name="estimate", column_type=STRING_TYPE),
        Column(name="at", column_type=DATETIMETZ_TYPE),
    ),
    scope=("state", "state:"),
    delta_files=True,
    runs=("run_id", "at"),
)


def _rows(state: str, estimate: str) -> Any:
    count = _RUNS * _RUN_ROWS
    at = np.arange(count, dtype=np.int64)
    run = at // _RUN_ROWS
    return pa.table(
        {
            "state": pa.array([state] * count),
            "run_id": pa.array(run),
            "geo_id": pa.array(np.char.add("g", np.char.zfill((at % _RUN_ROWS).astype("U3"), 3))),
            "estimate": pa.array([estimate] * count),
            "at": pa.array(1_700_000_000_000_000 + run * 60_000_000, pa.timestamp("us", "UTC")),
        }
    )


class _CountingHashlib:
    """``delta_files``' ``hashlib``, each sha256 of bytes given whole counted (their sizes): a volume file's checksum
    verified (the sink a writer hashes as it writes is built empty and fed, so it is not counted)."""

    def __init__(self, counted: list[int]) -> None:
        self._counted = counted

    def sha256(self, *data: Any) -> Any:
        if data:
            self._counted.append(memoryview(data[0]).nbytes)
        return hashlib.sha256(*data)

    def __getattr__(self, name: str) -> Any:
        return getattr(hashlib, name)


def _hashes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """each sha256 of a volume file's bytes, counted (their sizes), in this process."""
    counted: list[int] = []
    monkeypatch.setattr(delta_files, "hashlib", _CountingHashlib(counted))
    return counted


def _read(path: Path, rows: int, starts: Any, lengths: Any, checked: Any) -> Any:
    """one part's ranges read as the apply worker reads a page of part files: the file's bytes, its checksum verified
    unless ``checked`` says this start verified it and it is still that file (``delta_files.checked_volume_body``),
    its rows held to the manifest's count, each range a slice."""
    read = part_rows_of(checked_volume_body(path, checked))
    assert read.num_rows == rows
    if starts is None:
        return read
    return pa.concat_tables(
        [read.slice(int(start), int(length)) for start, length in zip(starts, lengths, strict=True)]
        or [read.schema.empty_table()]
    )


def _step(path: Path, rows: int, starts: Any, lengths: Any, checked: Any) -> Any:
    """a back fill step's page of one part's ranges (``shared_copy.part_files_page``), read as the apply worker
    reads it."""
    page = part_files_page(
        _TABLE.name, str(path), rows, path.stat().st_size, starts=starts, lengths=lengths, checked=checked
    )
    assert page.rows.num_rows == 1
    return _read(path, rows, starts, lengths, checked)


def test_a_start_hashes_each_part_once_and_reverifies_a_part_replaced_between_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a back fill step hashes a part its plan verified and that is still the same file, or if a step trusts a
    part replaced on disk since (a new file at its path, or its bytes rewritten in place with their write time put
    back), without verifying it in full."""
    part = write_full_part(tmp_path, _TABLE.name, "state:AK", _rows("AK", "1"), "inc:1", key=_KEY)
    path = tmp_path / part.whole_file
    hashed = _hashes(monkeypatch)
    plain, runs = as_the_pool(part_runs_job, str(path), part.rows, _KEY, "run_id", "at")
    assert plain is not None and runs is not None
    checked = delta_files.CheckedFile.from_plain(plain)
    assert len(hashed) == 1, f"the plan's job hashes the part once, not {len(hashed)} times"
    # every run a step (the back fill's shape): the same part, each step its own ranges
    for run in range(_RUNS):
        read = _step(path, part.rows, [run * _RUN_ROWS], [_RUN_ROWS], checked)
        assert read.num_rows == _RUN_ROWS
    assert len(hashed) == 1, f"{_RUNS} steps of a part verified once hashed it {len(hashed) - 1} more times"

    # replaced between steps: a new file renamed onto its path (a writer's rename, a new inode)
    other = write_full_part(tmp_path, _TABLE.name, "state:AK", _rows("AK", "2"), "inc:2", key=_KEY)
    os.replace(tmp_path / other.whole_file, path)
    read = _step(path, part.rows, [0], [_RUN_ROWS], checked)
    assert len(hashed) == 2, "a part replaced on disk since its plan verified it is verified again"
    assert read.column("estimate").to_pylist() == ["2"] * _RUN_ROWS, "the step reads the file on disk now"

    # rewritten in place, one byte damaged, its write time put back: still verified, and refused
    now = path.stat()
    with path.open("r+b") as file:
        file.seek(now.st_size // 2)
        byte = file.read(1)
        file.seek(now.st_size // 2)
        file.write(bytes([byte[0] ^ 0xFF]))
    os.utime(path, ns=(now.st_atime_ns, now.st_mtime_ns))
    with pytest.raises(DeltaFileUnreadableError):
        _step(path, part.rows, [0], [_RUN_ROWS], delta_files.CheckedFile.of(now, checked.digest))
    with pytest.raises(DeltaFileUnreadableError):
        _step(path, part.rows, [0], [_RUN_ROWS], checked)


class _Stages:
    """a copy's backend that stages a part by its file (``copy_stages.SharedCopyStages``'s shape): each part file
    staged kept, as its page names it."""

    def __init__(self) -> None:
        self.staged: list[tuple[Path, int, Any, Any, Any]] = []

    def drop_stage(self, *stages: str) -> None:
        return None

    def stage_rows(self, stage: str, table: str, rows: Any, key: Any) -> int:
        return int(rows.num_rows)

    def stage_part_file(
        self,
        stage: str,
        table: str,
        path: Path,
        *,
        rows: int,
        nbytes: int,
        starts: Any = None,
        lengths: Any = None,
        checked: Any = None,
    ) -> int:
        self.staged.append((path, rows, starts, lengths, checked))
        return int(np.asarray(lengths).sum()) if lengths is not None else rows


async def test_a_starts_plan_carries_each_parts_identity_to_every_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a start's plan (``VolumeFulls.part_plan``) does not carry the part as its job verified it to each step
    it stages (``VolumeFulls.stage_segment``), so the steps' reads hash every part again: over two states' parts and a
    step bound that cuts every part into several steps, the start hashes each part once."""
    # the writer's part files are written in a thread, off the loop the stall guard watches
    parts = await asyncio.to_thread(
        lambda: [
            write_full_part(tmp_path, _TABLE.name, f"state:{state}", _rows(state, "1"), "inc:1", key=_KEY)
            for state in ("AK", "AL")
        ]
    )
    fulls = VolumeFulls(tmp_path, [_TABLE], poll_seconds=0.05)
    hashed = _hashes(monkeypatch)

    async def part_runs(table: FollowedTable, part: FullPart, path: Path) -> tuple[Any, Any]:
        assert table.runs is not None
        plain, found = as_the_pool(part_runs_job, str(path), part.rows, tuple(table.key), *table.runs)
        checked = None if plain is None else delta_files.CheckedFile.from_plain(plain)
        return checked, None if found is None else pa.ipc.open_stream(found).read_all()

    plans = [await fulls.part_plan(_TABLE, part, part_runs) for part in parts]
    assert len(hashed) == len(parts)
    plan = pa.concat_tables([found for found in plans if found is not None]).sort_by(START_PLAN_ORDER)
    stages: Any = _Stages()  # the backend shape stage_segment hands a part by its file
    steps = 0
    while plan.num_rows:
        segment, plan = take_segment(plan, _RUN_ROWS * 2 - 7)
        await fulls.stage_segment(stages, _TABLE.name, segment)
        steps += 1
    assert steps > len(parts)
    read = sum(_read(*staged).num_rows for staged in stages.staged)
    assert read == sum(part.rows for part in parts)
    assert len(hashed) == len(parts), (
        f"{steps} steps over {len(parts)} parts hashed {len(hashed) - len(parts)} more times than once a part"
    )


async def test_a_starts_plan_carries_a_part_whose_inode_is_above_the_signed_range(tmp_path: Path) -> None:
    """Flips if a start's plan or a step's page types a part's inode or device as a signed number: a volume that
    numbers its files above 2**63 (EFS does) then fails every start's plan with ``OverflowError``, and no replica
    opens its copy (prod, 2026-12-03). The part's identity reaches its step whole."""
    part = write_full_part(tmp_path, _TABLE.name, "state:AK", _rows("AK", "1"), "inc:1", key=_KEY)
    fulls = VolumeFulls(tmp_path, [_TABLE], poll_seconds=0.05)
    high = 2**64 - 3

    async def part_runs(table: FollowedTable, part: FullPart, path: Path) -> tuple[Any, Any]:
        assert table.runs is not None
        plain, found = as_the_pool(part_runs_job, str(path), part.rows, tuple(table.key), *table.runs)
        assert plain is not None and found is not None
        checked = dataclasses.replace(delta_files.CheckedFile.from_plain(plain), inode=high, device=high - 1)
        return checked, pa.ipc.open_stream(found).read_all()

    plan = await fulls.part_plan(_TABLE, part, part_runs)
    assert plan is not None
    stages: Any = _Stages()
    await fulls.stage_segment(stages, _TABLE.name, plan.sort_by(START_PLAN_ORDER))
    identities = {(staged[4].inode, staged[4].device) for staged in stages.staged}
    assert identities == {(high, high - 1)}
