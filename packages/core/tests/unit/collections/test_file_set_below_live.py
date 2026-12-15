"""a file-set write asked at a version below the cut's live one (:mod:`threetears.core.collections.file_set_files`):
refused as overtaken where it is asked, never answered from the old record of that number; a write at the live
version itself is still answered with its record, found.

WHY (dev, 2026-12-15, a reset and reload beside a finished set): a consumer numbered a cut's next version at 30145
while its listing stood at 30149 and 30151. The writer found the old ``versions/30145.json`` and answered it as the
write's; ``live.json`` did not move, and the caller's claim failed the cut far away ("the listing does not reach what
the advance answered").
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pytest

from threetears.core.collections.file_set_files import VersionOvertakenError
from threetears.core.collections.file_sets import FileSetSpec, FileSetTable, FileSetWriter
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import SharedArrowStore

_COUNTS = pa.schema(
    [
        pa.field("race_id", pa.string(), nullable=False),
        pa.field("votes", pa.int64()),
    ]
)
_SPEC = FileSetSpec(
    set_name="below-live",
    cut="TX",
    tables={"counts": FileSetTable(schema=_COUNTS, key=("race_id",), kind="newest")},
)
_T0 = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)


def _at(version: int) -> datetime:
    return _T0 + timedelta(minutes=version)


def _counts(votes: int) -> dict[str, pa.Table]:
    return {"counts": pa.table({"race_id": ["r1", "r2"], "votes": [votes, votes + 1]}, schema=_COUNTS)}


def _no_deletes() -> dict[str, pa.Table]:
    return {}


def _cut_files(root: Path) -> dict[Path, tuple[bytes, int]]:
    """every file of the cut with its bytes and write time: "nothing written" is that none is added, changed,
    touched or gone."""
    cut_dir = root / ".file-sets" / _SPEC.set_name / _SPEC.cut
    return {
        path.relative_to(cut_dir): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in cut_dir.rglob("*")
        if path.is_file()
    }


@pytest.fixture
def root(tmp_path: Path) -> Path:
    made = tmp_path / "volume"
    made.mkdir()
    return made


@pytest.fixture
async def writer(tmp_path: Path, root: Path) -> AsyncIterator[FileSetWriter]:
    workers = ProcessWorkers(workers=2, name="test file set below live")
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    try:
        yield FileSetWriter(root, workers=workers, handoff=store)
    finally:
        await workers.close()


async def _listed_past(writer: FileSetWriter) -> None:
    """the cut listed at 6: a full at 4, then deltas at 5 and 6, so ``versions/4.json`` and ``versions/5.json``
    stand below the live version."""
    await writer.write_full(_SPEC, 4, _counts(10), data_time=_at(4), reached={"results": "inc:10"})
    for version in (5, 6):
        await writer.write_version(
            _SPEC,
            version,
            _counts(version * 10),
            _no_deletes(),
            data_time=_at(version),
            start={"results": f"inc:{version + 5}"},
            reached={"results": f"inc:{version + 6}"},
        )


async def test_a_delta_asked_below_the_live_version_is_refused_not_answered_from_its_old_record(
    writer: FileSetWriter, root: Path
) -> None:
    """Flips if a delta asked at a version below the live one, whose old record stands, is answered with that record
    as "already there" (``live.json`` left where it is, the caller failing far away) instead of refused as overtaken
    naming both versions, with nothing written and the listing unchanged."""
    await _listed_past(writer)
    before = _cut_files(root)
    with pytest.raises(VersionOvertakenError) as refused:
        await writer.write_version(_SPEC, 5, _counts(99), _no_deletes(), data_time=_at(5))
    assert (refused.value.version, refused.value.live) == (5, 6), refused.value
    assert _cut_files(root) == before, "the refused write added, changed or touched a file of the cut"


async def test_a_full_asked_below_the_live_version_is_refused_not_answered_from_its_old_record(
    writer: FileSetWriter, root: Path
) -> None:
    """Flips if a full asked at a version below the live one, whose old full's record stands under the same
    definition, is answered with that record as found instead of refused as overtaken, with nothing written and the
    listing unchanged."""
    await _listed_past(writer)
    before = _cut_files(root)
    with pytest.raises(VersionOvertakenError) as refused:
        await writer.write_full(_SPEC, 4, _counts(10), data_time=_at(4), reached={"results": "inc:10"})
    assert type(refused.value) is VersionOvertakenError, "refused as listed otherwise, not as below the live version"
    assert (refused.value.version, refused.value.live) == (4, 6), refused.value
    assert _cut_files(root) == before, "the refused write added, changed or touched a file of the cut"


async def test_a_write_asked_at_the_live_version_is_still_answered_with_its_record(writer: FileSetWriter) -> None:
    """Flips if a delta retried at the very version the cut lists (a retry, or another replica's write of it) stops
    being answered with the listed record, found."""
    await _listed_past(writer)
    listed = await writer.record(_SPEC.set_name, _SPEC.cut, 6)
    again = await writer.write_version(_SPEC, 6, _counts(60), _no_deletes(), data_time=_at(6))
    assert again.already_existed is True
    assert listed is not None and again == listed
