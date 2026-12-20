"""one fold round over a table's part and its delta files, through the writer's own entry (``delta_fold.fold_round``,
the worker's job): a full published holding the part, the files handed as shares not folded yet, the table's every
state asked for, so the round folds whatever the shares' size; the folded part's rows read back. Shared by the tests
of what a fold keeps.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from threetears.core.collections.delta_files import read_volume_file
from threetears.core.collections.delta_fold import FoldedTable, fold_round
from threetears.core.collections.epoch_change import EVERY_STATE
from threetears.core.collections.volume_fulls import FullPart, FullTable, current_full_manifest, publish_full_manifest

from packages.core.tests.copy_workers_support import as_the_pool

__all__ = ["folded_part_rows"]

#: the writer's term every round here publishes under
_TERM = 1


def folded_part_rows(
    root: Path,
    table: str,
    key: Sequence[str],
    columns: Sequence[str],
    part: FullPart,
    files: Sequence[str],
) -> list[dict[str, Any]]:
    """the rows of ``table``'s one part after one round folds ``files`` (its delta files under ``root``, in log order)
    over ``part``.

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table, folded whole (one part, no scope)
    :ptype table: str
    :param key: its key columns
    :ptype key: Sequence[str]
    :param columns: its columns, as its files hold them
    :ptype columns: Sequence[str]
    :param part: its part in the full, current to ``inc:1``; each file's share is one generation after the one before
    :ptype part: FullPart
    :param files: the delta files, in log order
    :ptype files: Sequence[str]
    :return: the folded part's rows
    :rtype: list[dict[str, Any]]
    """
    publish_full_manifest(root, term=_TERM, tables={table: FullTable(version=part.version, parts=(part,))})
    plain = FoldedTable(name=table, key=tuple(key), columns=tuple(columns)).plain()
    shares = tuple((table, None, file, f"inc:{at + 2}", 1) for at, file in enumerate(files))
    answer = as_the_pool(
        fold_round,
        str(root),
        _TERM,
        (plain,),
        (),
        shares,
        (),
        (),
        (),
        (),
        "keep",
        None,
        (),
        ((table, (EVERY_STATE,)),),
    )
    outcome = answer[3]
    if outcome != "folded":
        raise AssertionError(f"the round folded nothing: {outcome}")
    current = current_full_manifest(root)
    assert current is not None  # noqa: S101 -- the round published one
    (folded,) = current.tables[table].parts
    rows: list[dict[str, Any]] = read_volume_file(root / folded.whole_file).to_pylist()
    return rows
