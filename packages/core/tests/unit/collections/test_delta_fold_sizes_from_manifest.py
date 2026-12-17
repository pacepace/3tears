"""The fold sizes a pieces-2 part from its manifest, never by ``stat`` (build plan "a full is the previous full plus
what was added", order 8d; sections B and D).

Decision 10 folds a state once its deltas' bytes reach half its part's bytes; a share of a cleared state is its
part's bytes; the volume gauge counts the full's parts. Each of those took a ``stat`` of the part's whole file. A
pieces-2 part has no whole file: its fold bytes are the sum of its pieces' side bytes and its store bytes the sum of
its pieces' store bytes, both in the manifest (``FullPart.fold_bytes``, ``FullPart.store_bytes``). An old-form part
keeps today's ``stat`` of its whole file.

The pieces-2 parts here are built by hand from the manifest types, and their files are never written: any ``stat`` of
one raises, and every ``stat`` is counted. Each round is judged at its front door: a fold of a state begins by reading
its shares' delta files, so a due state whose delta file is absent raises naming that file; a commit's shares are in
the round's answer; the gauge's bytes are in a round's answer. A round's fold of the pieces-2 state and a recovery's
sharing are the steps the caller passes in (``fold_step``, ``share_step``), so a part with no files can be folded and
the sizes a sharing receives seen.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, versioned_write_id, write_delta_file  # noqa: E402
from threetears.core.collections.delta_fold import FoldedTable, fold_round, recovery_round  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullManifest,
    FullPart,
    FullPiece,
    FullTable,
    current_full_manifest,
    publish_full_manifest,
)
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

_TABLE = "lsf"
_KEY = ("state", "run_id", "geo_id")
_SCOPE = ("state", "state:")
_RUNS = ("run_id", "run_id")
_PIECED = "state:OH"
_OLD = "state:TX"
#: two pieces' fingerprints over the same columns
_FP_A = "f2:0123abcd-2-00000000000000010000000000000002"
_FP_B = "f2:0123abcd-1-ffffffffffffffff0000000000000003"
#: the pieces-2 part's fold bytes (side files) and store bytes, as its manifest says
_SIDE_BYTES = (600_000, 400_000)
_STORE_BYTES = (300_000, 200_000)
#: the old-form part's whole file's bytes
_OLD_BYTES = 10_000


def _plain() -> tuple[Any, ...]:
    schema = TableSchema(
        name=_TABLE,
        primary_key=_KEY,
        columns=[Column("state", STRING_TYPE), Column("run_id", BIGINT_TYPE), Column("geo_id", BIGINT_TYPE)],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
    )
    return FoldedTable.of(schema, scope=_SCOPE, runs=_RUNS).plain()


def _pieced_part() -> FullPart:
    """a pieces-2 part of two pieces whose files (store, side, indexes) are not on the volume."""
    pieces = tuple(
        FullPiece(
            file=f".fulls/parts/lsf/s{n}.arrow",
            part=f"OH~1~{first}~{last}",
            rows=rows,
            first=first,
            last=last,
            newest=n == 1,
            side=f".fulls/parts/lsf/f{n}.arrow",
            bytes=store,
            side_bytes=side,
            fingerprint=fingerprint,
            at=1765000000.0 - n,
        )
        for n, first, last, rows, store, side, fingerprint in (
            (1, 5, 9, 2, _STORE_BYTES[0], _SIDE_BYTES[0], _FP_A),
            (2, 1, 4, 1, _STORE_BYTES[1], _SIDE_BYTES[1], _FP_B),
        )
    )
    return FullPart.of_pieces(
        scope=_PIECED,
        version="inc:1",
        part="OH",
        pieces=pieces,
        keep=".fulls/parts/lsf/keep-OH.arrow",
        newest_index=".fulls/parts/lsf/newest-OH.arrow",
    )


def _old_part(root: Path) -> FullPart:
    """an old-form part: its whole file on the volume, ``_OLD_BYTES`` long."""
    file = ".fulls/parts/lsf/tx.arrow"
    (root / file).parent.mkdir(parents=True, exist_ok=True)
    (root / file).write_bytes(b"x" * _OLD_BYTES)
    return FullPart(scope=_OLD, file=file, version="inc:1", rows=3)


def _full(root: Path) -> FullManifest:
    parts = (_pieced_part(), _old_part(root))
    return publish_full_manifest(root, term=1, tables={_TABLE: FullTable(version="inc:1", parts=parts)})


class _Stats:
    """every ``stat`` of a file the pieces-2 part names, counted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.of_pieced: list[str] = []
        named = set(_pieced_part().own_files())
        real = Path.stat

        def stat(path: Path, *args: Any, **kwargs: Any) -> Any:
            if any(str(path).endswith(file) for file in named):
                self.of_pieced.append(str(path))
            return real(path, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", stat)


#: a delta file never written: a fold of a state sharing it raises naming it, the first thing the fold reads
_ABSENT = "lsf/0002.arrow"


class _Shared(Exception):
    """raised in place of a recovery's sharing, once it has seen the sizes it was handed."""


def _delta_file(root: Path, unique: str, rows: Any = None, clears: Sequence[Mapping[str, Any]] = ()) -> str:
    """a delta file of the table on the volume: ``clears`` first, then ``rows``."""
    types = {"state": pa.string(), "run_id": pa.int64(), "geo_id": pa.int64()}
    delta = TableDelta(name=_TABLE, types=types, key=_KEY)
    if clears:
        delta.clears(list(clears))
    if rows is not None:
        delta.arrow(rows, [])
    return write_delta_file(root, delta, versioned_write_id(5, unique))


def _round(root: Path, *shares: tuple[str, str | None, str, str, int]) -> tuple[Any, ...]:
    answer: tuple[Any, ...] = as_the_pool(
        fold_round, str(root), 1, (_plain(),), (), tuple(shares), (), (), (), (), "keep", None, ()
    )
    return answer


def test_a_pieces_2_part_with_no_side_files_on_the_volume_is_judged_due_by_its_manifest_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if decision 10 sizes a pieces-2 part by a ``stat`` (it has no whole file, and its side files are absent
    here) rather than by its pieces' side bytes: a share under half of them is not due, one at half is."""
    _full(tmp_path)
    stats = _Stats(monkeypatch)
    half = sum(_SIDE_BYTES) // 2

    answer = _round(tmp_path, (_TABLE, _PIECED, _ABSENT, "inc:2", half - 1))
    assert answer[3] == "nothing_due" and answer[4] == (), "under half its side bytes: not due"

    # its one share's file, read first by a fold of the state, is absent: the round raising naming it is the fold
    with pytest.raises(FileNotFoundError, match="0002.arrow"):
        _round(tmp_path, (_TABLE, _PIECED, _ABSENT, "inc:2", half))
    assert stats.of_pieced == [], "no stat of any file the pieces-2 part names"


def test_an_old_form_part_is_still_judged_due_by_its_whole_file_s_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if an old-form part stops being sized by its whole file (decision 10 unchanged for the old form)."""
    _full(tmp_path)

    answer = _round(tmp_path, (_TABLE, _OLD, _ABSENT, "inc:2", _OLD_BYTES // 2 - 1))
    assert answer[3] == "nothing_due" and answer[4] == ()
    # its one share's file, read first by a fold of the state, is absent: the round raising naming it is the fold
    with pytest.raises(FileNotFoundError, match="0002.arrow"):
        _round(tmp_path, (_TABLE, _OLD, _ABSENT, "inc:2", _OLD_BYTES // 2))


def test_a_commit_s_shares_and_the_gauge_size_a_pieces_2_part_from_its_manifest_with_no_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a commit's shares (a cleared state's share is its part's bytes) or the volume gauge's bytes take a
    ``stat`` of a pieces-2 part: the shares see its side bytes, the gauge its side and store bytes, and the old-form
    part its whole file's size as before."""
    _full(tmp_path)
    file = _delta_file(tmp_path, "w0002", clears=[{"state": "OH"}, {"state": "TX"}])
    stats = _Stats(monkeypatch)

    # the asked states alone are folded, and none is asked: the round answers the commit's shares, folding nothing
    answer = as_the_pool(
        fold_round,
        str(tmp_path),
        1,
        (_plain(),),
        ((_TABLE, file, "inc:2"),),
        (),
        (),
        (),
        (),
        (),
        "keep",
        None,
        (),
        (),
        (),
        (),
        (),
        True,
    )

    # a cleared state's share is its part's bytes, as the round sized it: the shares carry the sizes the round took
    assert sorted(answer[0]) == [
        (_TABLE, _PIECED, file, "inc:2", sum(_SIDE_BYTES)),
        (_TABLE, _OLD, file, "inc:2", _OLD_BYTES),
    ]
    assert dict(answer[10]) == {_TABLE: sum(_SIDE_BYTES) + sum(_STORE_BYTES) + _OLD_BYTES}
    assert stats.of_pieced == []


def test_the_gauge_sizes_a_published_full_s_pieces_2_part_from_its_manifest_with_no_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the gauge's sizing of the full a round published (after its folds) takes a ``stat`` of a pieces-2 part
    rather than its side and store bytes from the manifest."""
    _full(tmp_path)
    stats = _Stats(monkeypatch)
    folded: list[str | None] = []

    def fold(base: Path, table: Any, scope: str | None, part: FullPart | None, shares: Any) -> tuple[FullPart, str]:
        # the pieces-2 state folded: its part as it was, at the new version (its files are not on the volume)
        assert part is not None
        folded.append(scope)
        return replace(part, version="inc:2"), "written"

    answer = as_the_pool(
        fold_round,
        str(tmp_path),
        1,
        (_plain(),),
        (),
        ((_TABLE, _PIECED, _ABSENT, "inc:2", sum(_SIDE_BYTES)),),
        (),
        (),
        (),
        (),
        "keep",
        None,
        (),
        fold_step=fold,
    )

    assert answer[3] == "folded" and folded == [_PIECED]
    published = current_full_manifest(tmp_path)
    assert published is not None and published.name == answer[7]
    assert {(part.scope, part.version) for part in published.tables[_TABLE].parts} == {
        (_PIECED, "inc:2"),
        (_OLD, "inc:1"),
    }, "the pieces-2 part folded to the new version"
    assert dict(answer[10]) == {_TABLE: sum(_SIDE_BYTES) + sum(_STORE_BYTES) + _OLD_BYTES}
    assert stats.of_pieced == []


def test_the_gauge_sizes_a_pieces_2_part_a_real_fold_of_another_state_publishes_with_no_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the gauge's sizing of the full a round published, after a real fold of another state, takes a
    ``stat`` of the pieces-2 part the full carries rather than its side and store bytes from the manifest."""
    _full(tmp_path)
    # a state the full holds no part of folds for real (its delta named as its part), so the round publishes a full
    # holding the pieces-2 part, and the gauge sizes that published full
    rows = pa.table({"state": ["CA"], "run_id": pa.array([1], pa.int64()), "geo_id": pa.array([7], pa.int64())})
    file = _delta_file(tmp_path, "w0003", rows=rows)
    stats = _Stats(monkeypatch)

    answer = _round(tmp_path, (_TABLE, "state:CA", file, "inc:2", (tmp_path / file).stat().st_size))

    assert answer[3] == "folded"
    assert answer[4] == ((_TABLE, "state:CA", "reused", 1),), "the new state's delta named as its part"
    published = current_full_manifest(tmp_path)
    assert published is not None and published.name == answer[7]
    assert {part.scope for part in published.tables[_TABLE].parts} == {_PIECED, _OLD, "state:CA"}
    assert dict(answer[10]) == {
        _TABLE: sum(_SIDE_BYTES) + sum(_STORE_BYTES) + _OLD_BYTES + (tmp_path / file).stat().st_size
    }
    assert stats.of_pieced == []


def test_a_recovery_sizes_a_pieces_2_part_from_its_manifest_with_no_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a recovery's shares are sized by a ``stat`` of a pieces-2 part rather than its side bytes."""
    _full(tmp_path)
    assert current_full_manifest(tmp_path) is not None
    stats = _Stats(monkeypatch)
    seen: list[dict[str | None, int]] = []

    def shares(root: Path, table: Any, file: str, token: str, sizes: Mapping[str | None, int] | None) -> list[Any]:
        seen.append(dict(sizes or {}))
        raise _Shared(file)

    with pytest.raises(_Shared):
        as_the_pool(
            recovery_round, str(tmp_path), 1, _plain(), _ABSENT, "inc:2", (), (), "keep", None, (), share_step=shares
        )

    assert seen == [{_PIECED: sum(_SIDE_BYTES), _OLD: _OLD_BYTES}]
    assert stats.of_pieced == []
