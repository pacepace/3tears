"""Steps the many-table keyed read's tests run after the read in its worker (``shared_copy.KeyedStep``): module-level,
so the worker finds them by name. Arrow over the rows they are given alone."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

#: a found row's place among the rows, for keeping each key's first
_AT = "__at"


def kept_and_deleted(tables: Mapping[str, pa.Table], read: str, key: Sequence[str]) -> Mapping[str, pa.Table]:
    """a per-row step: each key's first found row of ``read`` once, an odd-votes row answered as a delete (its key),
    and every absent key a delete too.

    :param tables: the reads' answers, by their result names
    :ptype tables: Mapping[str, pa.Table]
    :param read: the read whose answer it trims
    :ptype read: str
    :param key: the key's columns
    :ptype key: Sequence[str]
    :return: ``upserts`` (rows) and ``deletes`` (keys)
    :rtype: Mapping[str, pa.Table]
    """
    rows, absent = tables[f"{read}.rows"], tables[f"{read}.absent"]
    numbered = rows.select(list(key)).append_column(_AT, pa.array(np.arange(rows.num_rows), pa.int64()))
    firsts = pa.TableGroupBy(numbered, list(key), use_threads=False).aggregate([(_AT, "min")])[f"{_AT}_min"]
    once = rows.take(pc.take(firsts, pc.sort_indices(firsts)))
    odd = pc.equal(pc.bit_wise_and(once["votes"], pa.scalar(1, pa.int64())), pa.scalar(1, pa.int64()))
    deletes = pa.concat_tables([absent.select(list(key)), once.filter(odd).select(list(key))])
    return {"upserts": once.filter(pc.invert(odd)), "deletes": deletes}


def not_arrow(tables: Mapping[str, pa.Table]) -> Mapping[str, object]:
    """a step answering a Python list where Arrow is owed: refused.

    :param tables: the reads' answers
    :ptype tables: Mapping[str, pa.Table]
    :return: a list under a name
    :rtype: Mapping[str, object]
    """
    return {"rows": [table.num_rows for table in tables.values()]}


def clears_by_scope(tables: Mapping[str, pa.Table], read: str, locator: str) -> Mapping[str, pa.Table]:
    """a step filing cleared locator values by the scope the copy held them in (a locator read's answer): each held
    value under its scope, each value the copy never held under none (every scope).

    :param tables: the reads' answers, by their result names
    :ptype tables: Mapping[str, pa.Table]
    :param read: the locator read
    :ptype read: str
    :param locator: the locator column
    :ptype locator: str
    :return: ``filed`` (the value and its scope, null for a value never held)
    :rtype: Mapping[str, pa.Table]
    """
    rows, absent = tables[f"{read}.rows"], tables[f"{read}.absent"]
    unplaced = absent.append_column("scope", pa.nulls(absent.num_rows, pa.string()))
    return {"filed": pa.concat_tables([rows.select([locator, "scope"]), unplaced])}
