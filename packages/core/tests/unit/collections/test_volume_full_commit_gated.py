"""a full manifest's per-table ``commit_gated`` flag (``design-dead-write-rows-stay-out``, design A's "Expand" step).

A table's parts were built under the rule "a row counts for a state only once that state committed at the row's own
write" (owner, 2026-12-13): the writer's fold folds no share of a write before the write committed the state
(``DeltaFolds``). The flag says so per table, so a copy may refuse, loudly, to start a table from a full without it
while a scope of it is withheld.

The rollout rests on one thing this file pins first: a reader that does not know the key ignores it. It was confirmed on
the code before the flag existed (``FullTable.decode`` reads its fields by name; the same body on prod's 3tears
b9ce12143), so a new writer's manifest is read by an old copy as it always was, and the expand step needs no format
change.
"""

from __future__ import annotations

import json

from threetears.core.collections.volume_fulls import FullManifest, FullPart, FullTable


def _manifest(*, gated: bool = False) -> FullManifest:
    """a full of one scoped table and one plain table."""
    lsf = FullTable(
        version="inc:9",
        parts=(FullPart(scope="state:TX", file="lsf/a.arrow", version="inc:9", rows=3),),
        folded_below=42,
        open=("lsf/v41-x.arrow",),
    )
    if gated:
        lsf = FullTable(
            version=lsf.version, parts=lsf.parts, folded_below=lsf.folded_below, open=lsf.open, commit_gated=True
        )
    plain = FullTable(version="inc:1", parts=(FullPart(scope=None, file="plain/0001.arrow", version="inc:1", rows=5),))
    return FullManifest(term=3, seq=7, previous=None, tables={"lsf": lsf, "plain": plain})


def test_a_reader_ignores_a_table_key_it_does_not_know() -> None:
    """Flips if a manifest whose table carries a key the reader does not know is refused or read otherwise: an old copy
    would then fail on every full a new writer publishes (the expand step of design A rests on this)."""
    base = FullManifest(
        term=3,
        seq=7,
        previous=None,
        tables={
            "lsf": FullTable(
                version="inc:9",
                parts=(FullPart(scope="state:TX", file="lsf/a.arrow", version="inc:9", rows=3),),
                folded_below=42,
                open=("lsf/v41-x.arrow",),
            )
        },
    )
    body = json.loads(base.encode())
    body["tables"]["lsf"]["a_key_no_reader_knows"] = True
    body["tables"]["lsf"]["commit_gated"] = True
    assert (
        FullManifest.decode(json.dumps(body, sort_keys=True).encode()).tables["lsf"].parts == base.tables["lsf"].parts
    )
    decoded = FullManifest.decode(json.dumps(body, sort_keys=True).encode()).tables["lsf"]
    assert (decoded.version, decoded.folded_below, decoded.open) == ("inc:9", 42, ("lsf/v41-x.arrow",))


def test_the_flag_round_trips_and_is_left_out_when_false() -> None:
    """Flips if a gated table's flag is lost on the way through the manifest, or an ungated table's manifest names it
    (an ungated full must encode byte for byte as before: an older writer's and a newer one's then read the same)."""
    gated = _manifest(gated=True)
    body = json.loads(gated.encode())
    assert body["tables"]["lsf"]["commit_gated"] is True
    assert "commit_gated" not in body["tables"]["plain"]
    assert FullManifest.decode(gated.encode()) == gated
    assert FullManifest.decode(gated.encode()).tables["lsf"].commit_gated is True
    plain = _manifest()
    assert "commit_gated" not in plain.encode().decode()
    assert FullManifest.decode(plain.encode()).tables["lsf"].commit_gated is False


def test_a_table_the_fold_moves_keeps_its_flag() -> None:
    """Flips if a fold round's coverage step (``covered_as``) drops the flag: a gated table would read ungated after
    its next round."""
    entry = _manifest(gated=True).tables["lsf"]
    assert entry.covered_as(folded_below=50, open_files=()).commit_gated is True
