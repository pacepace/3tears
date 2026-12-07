"""The fold sizes a pieces-2 part from its manifest, never by ``stat`` (build plan "a full is the previous full plus
what was added", order 8d; sections B and D).

Decision 10 folds a state once its deltas' bytes reach half its part's bytes; a share of a cleared state is its
part's bytes; the volume gauge counts the full's parts. Each of those took a ``stat`` of the part's whole file. A
pieces-2 part has no whole file: its fold bytes are the sum of its pieces' side bytes and its store bytes the sum of
its pieces' store bytes, both in the manifest (``FullPart.fold_bytes``, ``FullPart.store_bytes``). An old-form part
keeps today's ``stat`` of its whole file.

The pieces-2 parts here are built by hand from the manifest types, and their files are never written: any ``stat`` of
one raises, and every ``stat`` is counted.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from threetears.core.collections import delta_fold
from threetears.core.collections.delta_fold import FoldedTable, fold_round, recovery_round
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.collections.volume_fulls import (
    FullManifest,
    FullPart,
    FullPiece,
    FullTable,
    current_full_manifest,
    publish_full_manifest,
)
from threetears.core.testing.l1_tables import TEST_L1_TABLE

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


class _Folded(Exception):
    """raised in place of a fold: the state was judged due."""


def _no_fold(monkeypatch: pytest.MonkeyPatch, folded: list[str | None]) -> None:
    def fold(base: Path, table: Any, scope: str | None, *args: Any, **kwargs: Any) -> Any:
        folded.append(scope)
        raise _Folded(scope)

    monkeypatch.setattr(delta_fold, "_fold_state", fold)


def _round(root: Path, *shares: tuple[str, str | None, str, str, int]) -> tuple[Any, ...]:
    return fold_round(str(root), 1, (_plain(),), (), tuple(shares), (), (), (), (), "keep", None, ())


def test_a_pieces_2_part_with_no_side_files_on_the_volume_is_judged_due_by_its_manifest_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if decision 10 sizes a pieces-2 part by a ``stat`` (it has no whole file, and its side files are absent
    here) rather than by its pieces' side bytes: a share under half of them is not due, one at half is."""
    _full(tmp_path)
    stats = _Stats(monkeypatch)
    folded: list[str | None] = []
    _no_fold(monkeypatch, folded)
    half = sum(_SIDE_BYTES) // 2

    answer = _round(tmp_path, (_TABLE, _PIECED, "lsf/0002.arrow", "inc:2", half - 1))
    assert answer[3] == "nothing_due" and folded == [], "under half its side bytes: not due"

    with pytest.raises(_Folded):
        _round(tmp_path, (_TABLE, _PIECED, "lsf/0002.arrow", "inc:2", half))
    assert folded == [_PIECED], "at half its side bytes: due"
    assert stats.of_pieced == [], "no stat of any file the pieces-2 part names"


def test_an_old_form_part_is_still_judged_due_by_its_whole_file_s_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if an old-form part stops being sized by its whole file (decision 10 unchanged for the old form)."""
    _full(tmp_path)
    folded: list[str | None] = []
    _no_fold(monkeypatch, folded)

    answer = _round(tmp_path, (_TABLE, _OLD, "lsf/0002.arrow", "inc:2", _OLD_BYTES // 2 - 1))
    assert answer[3] == "nothing_due" and folded == []
    with pytest.raises(_Folded):
        _round(tmp_path, (_TABLE, _OLD, "lsf/0002.arrow", "inc:2", _OLD_BYTES // 2))
    assert folded == [_OLD]


def test_a_commit_s_shares_and_the_gauge_size_a_pieces_2_part_from_its_manifest_with_no_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a commit's shares (a cleared state's share is its part's bytes) or the volume gauge's bytes take a
    ``stat`` of a pieces-2 part: the shares see its side bytes, the gauge its side and store bytes, and the old-form
    part its whole file's size as before."""
    _full(tmp_path)
    stats = _Stats(monkeypatch)
    seen: list[dict[str | None, int]] = []

    def shares(root: Path, table: Any, file: str, token: str, sizes: Any = None) -> list[Any]:
        seen.append(dict(sizes or {}))
        return []

    monkeypatch.setattr(delta_fold, "_shares", shares)

    answer = fold_round(
        str(tmp_path), 1, (_plain(),), ((_TABLE, "lsf/0002.arrow", "inc:2"),), (), (), (), (), (), "keep", None, ()
    )

    assert seen == [{_PIECED: sum(_SIDE_BYTES), _OLD: _OLD_BYTES}]
    assert dict(answer[10]) == {_TABLE: sum(_SIDE_BYTES) + sum(_STORE_BYTES) + _OLD_BYTES}
    assert stats.of_pieced == []


def test_the_gauge_sizes_a_published_full_s_pieces_2_part_from_its_manifest_with_no_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the gauge's sizing of the full a round published (after its folds) takes a ``stat`` of a pieces-2 part
    rather than its side and store bytes from the manifest."""
    _full(tmp_path)
    stats = _Stats(monkeypatch)

    def fold(base: Path, table: Any, scope: str | None, part: FullPart, *args: Any, **kwargs: Any) -> Any:
        return replace(part, version="inc:2"), "written"

    monkeypatch.setattr(delta_fold, "_fold_state", fold)

    answer = _round(tmp_path, (_TABLE, _PIECED, "lsf/0002.arrow", "inc:2", sum(_SIDE_BYTES)))

    assert answer[3] == "folded"
    assert dict(answer[10]) == {_TABLE: sum(_SIDE_BYTES) + sum(_STORE_BYTES) + _OLD_BYTES}
    assert stats.of_pieced == []


def test_a_recovery_sizes_a_pieces_2_part_from_its_manifest_with_no_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a recovery's shares are sized by a ``stat`` of a pieces-2 part rather than its side bytes."""
    _full(tmp_path)
    assert current_full_manifest(tmp_path) is not None
    stats = _Stats(monkeypatch)
    seen: list[dict[str | None, int]] = []

    def shares(root: Path, table: Any, file: str, token: str, sizes: Any = None) -> list[Any]:
        seen.append(dict(sizes or {}))
        raise _Folded(file)

    monkeypatch.setattr(delta_fold, "_shares", shares)

    with pytest.raises(_Folded):
        recovery_round(str(tmp_path), 1, _plain(), "lsf/0002.arrow", "inc:2", (), (), "keep", None, ())

    assert seen == [{_PIECED: sum(_SIDE_BYTES), _OLD: _OLD_BYTES}]
    assert stats.of_pieced == []
