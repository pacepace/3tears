"""The distinct values of an Arrow column as sorted Python text, found by Arrow: only the distinct few become Python.

A versioned write names the scopes its rows touch (``state:VA``) by the distinct values of its scope column
(:func:`distinct_scopes`, for ``backends.sql``'s stamped write and the hub's touched scopes); a consumer takes the
few distinct values of a column (races, elections, column names) the same way. Either way what scales with the rows
stays in Arrow (``pyarrow.compute.unique``) and only the distinct values are read into Python.

**Why here, not under** ``threetears.core.backends``: the function is pure Arrow, reads nothing and touches no
backend. It lived at ``threetears.core.backends.arrow_copy.distinct_scopes`` until 0.97.0, where a consumer's
"no L3 in this code" gate, which treats that whole package as L3 access, read it as an L3 read; that name still
re-exports this one (the same object). It sits with core's other Arrow helpers (``arrow_keys``, ``arrow_pool``,
``few_values``), not in ``arrow_keys``: ``backends.sql`` calls it and must import without pyarrow (the SDK's agents
carry none; ``tests/enforcement/test_core_imports_without_arrow.py``), and ``arrow_keys`` needs pyarrow and NumPy.

Imports without pyarrow: the function then takes the values' set by the interpreter's own C loop.
"""

from __future__ import annotations

from typing import Any, Final

try:
    import pyarrow as pa
    import pyarrow.compute as pc

    _PYARROW = True
except ImportError:  # NOSILENT: the arrow extra is optional; without it the values' set is taken by the interpreter
    _PYARROW = False

if _PYARROW:
    #: the pool the Arrow buffers here are allocated from: the system allocator, never pyarrow's default (mimalloc in
    #: our images), as ``backends.arrow_copy``'s build (:mod:`threetears.core.arrow_pool` says why)
    _POOL: Final[Any] = pa.system_memory_pool()

__all__ = ["distinct_scopes"]


def distinct_scopes(values: Any, prefix: str) -> tuple[str, ...]:
    """the scope epochs scopes a versioned write's rows name: each distinct value of their scope column, as text, after
    ``prefix`` (``state:`` before ``VA``), sorted. Found by Arrow (``pyarrow.compute.unique``), never a Python value a
    row: what scales with the rows stays in Arrow, and only the distinct scopes (a few dozen states) become Python. Pure,
    for the building thread.

    Sorted, so every transaction touches the scope rows it shares with another in one order and two never wait on each
    other crosswise. Without pyarrow (the SDK's agents carry none) the values' set is taken by the interpreter's own
    C loop and only the distinct ones are named, never a Python step a row.

    :param values: the scope column: an Arrow array or chunked array, or a Python sequence of the values as bound
    :ptype values: pyarrow.Array | pyarrow.ChunkedArray | Sequence[Any]
    :param prefix: what the scope epochs table writes before a value
    :ptype prefix: str
    :return: the scopes, distinct and sorted
    :rtype: tuple[str, ...]
    :raises ValueError: when a row names no scope (a null)
    """
    if not _PYARROW:
        held = set(values)
        if None in held:
            raise ValueError("a versioned table's row names no scope: its scope column is null")
        return tuple(sorted(f"{prefix}{value}" for value in held))
    arrow = values if isinstance(values, (pa.Array, pa.ChunkedArray)) else pa.array(values, memory_pool=_POOL)
    if isinstance(arrow, pa.ChunkedArray):
        arrow = arrow.combine_chunks(memory_pool=_POOL)
    if pa.types.is_dictionary(arrow.type):
        arrow = arrow.dictionary_decode()
    unique = pc.unique(arrow, memory_pool=_POOL)
    if unique.null_count:
        raise ValueError("a versioned table's row names no scope: its scope column is null")
    text = unique if pa.types.is_string(unique.type) else pc.cast(unique, pa.string(), memory_pool=_POOL)
    if prefix:
        text = pc.binary_join_element_wise(pa.scalar(prefix), text, pa.scalar(""), memory_pool=_POOL)
    return tuple(sorted(text.to_pylist()))
