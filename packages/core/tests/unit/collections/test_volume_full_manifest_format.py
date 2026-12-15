"""a full manifest's format 2: the pieces-2 part, which has no whole file, and the readers' helpers over both forms.

The contract this pins (``volume_fulls.FullManifest``, ``FullPart``, ``FullPiece``; build plan "a full is the previous
full plus what was added", section B):

- a manifest naming only older parts encodes as format 1, byte for byte as the encoder before format 2 wrote it (the
  fixture below is that encoder's output, captured from aa260f50b before this change), so a 0.96.5/0.96.6 reader
  takes it as it always did;
- a manifest naming a pieces-2 part says format 2 and round-trips every new field; format 2 decodes; any other
  number is refused, and so is a format-1 manifest naming a pieces-2 part;
- a pieces-2 part's rows and fingerprint are the sums over its pieces;
- ``files()`` and ``own_files()`` name the side and index files, so deletion keeps them;
- ``fold_files``, ``fold_bytes``, ``store_bytes`` and ``identity`` read both forms; a pieces-2 part's bytes come from
  the manifest, its files never ``stat``-ed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from threetears.core.collections.volume_fulls import (
    PIECES_2_LAYOUT,
    PIECES_LAYOUT,
    STORE_LAYOUT,
    FullManifest,
    FullPart,
    FullPiece,
    FullTable,
    fingerprint_sum,
)

#: three fingerprints over the same columns (hash ``0123abcd``): the pieces' own
_FP_A = "f2:0123abcd-2-00000000000000010000000000000002"
_FP_B = "f2:0123abcd-1-ffffffffffffffff0000000000000003"
_FP_OLD = "f2:0123abcd-3-00000000000000010000000000000002"

#: the bytes the encoder before format 2 (3tears aa260f50b) wrote for :func:`_old_manifest`, captured by running that
#: encoder on the same manifest; a format-1 manifest must still encode to exactly these
_OLD_ENCODED = (
    b'{"format": 1, "previous": "full-00000000000000000003-00000000000000000006.json", "seq": 7, "tables": {"lsf": '
    b'{"folded_below": 42, "open": ["lsf/0041.arrow"], "parts": [{"file": ".fulls/parts/lsf/a.arrow", "fingerprint": '
    b'"f2:0123abcd-3-00000000000000010000000000000002", "layout": "pieces-1", "part": "TX", "pieces": [{"file": '
    b'".fulls/parts/lsf/b.arrow", "first": 5, "last": 9, "newest": true, "part": "TX~1~5~9", "rows": 2}, {"file": '
    b'".fulls/parts/lsf/c.arrow", "first": 1, "last": 4, "newest": false, "part": "TX~1~1~4", "rows": 1}], "rows": 3, '
    b'"scope": "state:TX", "version": "v9"}, {"file": ".fulls/parts/lsf/d.arrow", "fingerprint": '
    b'"f2:0123abcd-3-00000000000000010000000000000002", "layout": "store-1", "part": "CA", "pieces": [{"file": '
    b'".fulls/parts/lsf/e.arrow", "newest": true, "part": "CA", "rows": 4}], "rows": 4, "scope": "state:CA", '
    b'"version": "v8"}], "version": "v9"}, "plain": {"parts": [{"file": "plain/0001.arrow", "rows": 5, "scope": null, '
    b'"version": "v1"}], "version": "v1"}}, "term": 3}'
)


def _old_tables() -> dict[str, FullTable]:
    """every older form: a plain part, a pieces-1 part of tiers and a store-1 part with its one whole piece."""
    return {
        "plain": FullTable(version="v1", parts=(FullPart(scope=None, file="plain/0001.arrow", version="v1", rows=5),)),
        "lsf": FullTable(
            version="v9",
            folded_below=42,
            open=("lsf/0041.arrow",),
            parts=(
                FullPart(
                    scope="state:TX",
                    file=".fulls/parts/lsf/a.arrow",
                    version="v9",
                    rows=3,
                    fingerprint=_FP_OLD,
                    layout=PIECES_LAYOUT,
                    part="TX",
                    pieces=(
                        FullPiece(
                            file=".fulls/parts/lsf/b.arrow", part="TX~1~5~9", rows=2, first=5, last=9, newest=True
                        ),
                        FullPiece(
                            file=".fulls/parts/lsf/c.arrow", part="TX~1~1~4", rows=1, first=1, last=4, newest=False
                        ),
                    ),
                ),
                FullPart(
                    scope="state:CA",
                    file=".fulls/parts/lsf/d.arrow",
                    version="v8",
                    rows=4,
                    fingerprint=_FP_OLD,
                    layout=STORE_LAYOUT,
                    part="CA",
                    pieces=(
                        FullPiece(
                            file=".fulls/parts/lsf/e.arrow", part="CA", rows=4, first=None, last=None, newest=True
                        ),
                    ),
                ),
            ),
        ),
    }


def _old_manifest() -> FullManifest:
    return FullManifest(
        term=3, seq=7, previous="full-00000000000000000003-00000000000000000006.json", tables=_old_tables()
    )


def _pieces() -> tuple[FullPiece, FullPiece]:
    return (
        FullPiece(
            file=".fulls/parts/lsf/s1.arrow",
            part="OH~1~5~9",
            rows=2,
            first=5,
            last=9,
            newest=True,
            side=".fulls/parts/lsf/f1.arrow",
            bytes=1000,
            side_bytes=3000,
            fingerprint=_FP_A,
            at=1765000000.25,
        ),
        FullPiece(
            file=".fulls/parts/lsf/s2.arrow",
            part="OH~1~1~4",
            rows=1,
            first=1,
            last=4,
            newest=False,
            side=".fulls/parts/lsf/f2.arrow",
            bytes=500,
            side_bytes=1200,
            fingerprint=_FP_B,
            at=1764990000.0,
        ),
    )


def _pieced_part() -> FullPart:
    return FullPart.of_pieces(
        scope="state:OH",
        version="v9",
        part="OH",
        pieces=_pieces(),
        keep=".fulls/parts/lsf/keep-OH.arrow",
        newest_index=".fulls/parts/lsf/newest-OH.arrow",
    )


def _mixed_manifest() -> FullManifest:
    tables = _old_tables()
    lsf = tables["lsf"]
    tables["lsf"] = FullTable(
        version=lsf.version, folded_below=lsf.folded_below, open=lsf.open, parts=(*lsf.parts, _pieced_part())
    )
    return FullManifest(term=3, seq=8, previous="full-00000000000000000003-00000000000000000007.json", tables=tables)


def test_a_manifest_of_older_parts_only_encodes_byte_for_byte_as_before() -> None:
    assert _old_manifest().encode() == _OLD_ENCODED
    assert FullManifest.decode(_OLD_ENCODED) == _old_manifest()


def test_a_manifest_with_a_pieces_2_part_says_format_2_and_round_trips_every_field() -> None:
    manifest = _mixed_manifest()
    raw = manifest.encode()
    body = json.loads(raw)
    assert body["format"] == 2
    oh = body["tables"]["lsf"]["parts"][-1]
    assert "file" not in oh
    assert oh["layout"] == PIECES_2_LAYOUT
    assert oh["keep"] == ".fulls/parts/lsf/keep-OH.arrow"
    assert oh["newest_index"] == ".fulls/parts/lsf/newest-OH.arrow"
    first = oh["pieces"][0]
    assert (first["side"], first["bytes"], first["side_bytes"], first["fingerprint"], first["at"]) == (
        ".fulls/parts/lsf/f1.arrow",
        1000,
        3000,
        _FP_A,
        1765000000.25,
    )
    # the older parts beside it keep their form: no side fields, their whole file
    tx = body["tables"]["lsf"]["parts"][0]
    assert tx["file"] == ".fulls/parts/lsf/a.arrow"
    assert all("side" not in piece for piece in tx["pieces"])
    assert FullManifest.decode(raw) == manifest


def test_a_format_2_manifest_decodes() -> None:
    raw = _mixed_manifest().encode()
    decoded = FullManifest.decode(raw)
    part = decoded.tables["lsf"].parts[-1]
    assert part.file is None
    assert part.layout == PIECES_2_LAYOUT
    assert part.pieces == _pieces()


@pytest.mark.parametrize("number", [0, 3, None, "2"])
def test_a_manifest_of_another_format_is_refused(number: object) -> None:
    body = json.loads(_mixed_manifest().encode())
    body["format"] = number
    with pytest.raises(ValueError, match="a full manifest of format"):
        FullManifest.decode(json.dumps(body).encode())


def test_a_format_1_manifest_naming_a_pieces_2_part_is_refused() -> None:
    body = json.loads(_mixed_manifest().encode())
    body["format"] = 1
    with pytest.raises(ValueError, match="names a pieces-2 part"):
        FullManifest.decode(json.dumps(body).encode())


def test_a_pieces_2_parts_rows_and_fingerprint_are_the_sums_over_its_pieces() -> None:
    part = _pieced_part()
    assert part.rows == 3
    assert part.fingerprint == fingerprint_sum([_FP_A, _FP_B])
    # a part whose own figures disagree with its pieces' is refused, built or read
    with pytest.raises(ValueError, match="its pieces sum to"):
        FullPart(
            scope="state:OH",
            file=None,
            version="v9",
            rows=4,
            fingerprint=part.fingerprint,
            layout=PIECES_2_LAYOUT,
            part="OH",
            pieces=_pieces(),
        )
    body = json.loads(_mixed_manifest().encode())
    body["tables"]["lsf"]["parts"][-1]["fingerprint"] = _FP_A
    with pytest.raises(ValueError, match="its pieces sum to"):
        FullManifest.decode(json.dumps(body).encode())


def test_files_name_the_side_and_index_files() -> None:
    part = _pieced_part()
    expected = {
        ".fulls/parts/lsf/s1.arrow",
        ".fulls/parts/lsf/s2.arrow",
        ".fulls/parts/lsf/f1.arrow",
        ".fulls/parts/lsf/f2.arrow",
        ".fulls/parts/lsf/keep-OH.arrow",
        ".fulls/parts/lsf/newest-OH.arrow",
    }
    assert set(part.own_files()) == expected
    assert len(part.own_files()) == len(expected)
    files = _mixed_manifest().files()
    assert expected <= files
    assert _old_manifest().files() <= files
    # a part with no keep index names only its newest index beside its pieces
    no_keep = FullPart.of_pieces(scope="state:OH", version="v9", part="OH", pieces=_pieces(), newest_index="n.arrow")
    assert set(no_keep.own_files()) == expected - {
        ".fulls/parts/lsf/keep-OH.arrow",
        ".fulls/parts/lsf/newest-OH.arrow",
    } | {"n.arrow"}


def test_the_old_form_helpers_read_the_whole_file(tmp_path: Path) -> None:
    part = _old_tables()["lsf"].parts[0]
    (tmp_path / ".fulls/parts/lsf").mkdir(parents=True)
    (tmp_path / ".fulls/parts/lsf/a.arrow").write_bytes(b"x" * 1234)
    assert part.whole_file == ".fulls/parts/lsf/a.arrow"
    assert part.fold_files() == (".fulls/parts/lsf/a.arrow",)
    assert part.fold_bytes(tmp_path) == 1234
    assert part.store_bytes(tmp_path) == 1234
    assert part.own_files() == (".fulls/parts/lsf/a.arrow", ".fulls/parts/lsf/b.arrow", ".fulls/parts/lsf/c.arrow")
    assert part.identity() == (part.own_files(), _FP_OLD)


def test_the_new_form_helpers_read_the_manifest_and_stat_nothing(tmp_path: Path) -> None:
    part = _pieced_part()
    # no file of the part exists under the root: a stat would raise
    assert part.fold_files() == (".fulls/parts/lsf/f1.arrow", ".fulls/parts/lsf/f2.arrow")
    assert part.fold_bytes(tmp_path) == 4200
    assert part.store_bytes(tmp_path) == 1500
    assert part.identity() == (part.own_files(), fingerprint_sum([_FP_A, _FP_B]))
    with pytest.raises(ValueError, match="has no whole file"):
        _ = part.whole_file


def test_identity_moves_when_one_piece_changes() -> None:
    first, second = _pieces()
    moved = FullPiece(
        file=".fulls/parts/lsf/s3.arrow",
        part=second.part,
        rows=second.rows,
        first=second.first,
        last=second.last,
        newest=second.newest,
        side=".fulls/parts/lsf/f3.arrow",
        bytes=second.bytes,
        side_bytes=second.side_bytes,
        fingerprint=second.fingerprint,
        at=second.at,
    )
    again = FullPart.of_pieces(
        scope="state:OH",
        version="v10",
        part="OH",
        pieces=_pieces(),
        keep=".fulls/parts/lsf/keep-OH.arrow",
        newest_index=".fulls/parts/lsf/newest-OH.arrow",
    )
    assert again.identity() == _pieced_part().identity()
    changed = FullPart.of_pieces(
        scope="state:OH",
        version="v10",
        part="OH",
        pieces=(first, moved),
        keep=".fulls/parts/lsf/keep-OH.arrow",
        newest_index=".fulls/parts/lsf/newest-OH.arrow",
    )
    assert changed.identity() != _pieced_part().identity()


def test_a_piece_naming_only_some_side_fields_is_refused() -> None:
    with pytest.raises(ValueError, match="names only some of its side"):
        FullPiece(file="s.arrow", part="OH~1~1~1", rows=1, first=1, last=1, newest=True, side="f.arrow")
