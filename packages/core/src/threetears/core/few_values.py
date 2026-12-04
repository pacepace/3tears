"""a few values or rows out of Arrow as Python objects: the one sanctioned door, capped, and loud above the cap.

Bulk data stays Arrow end to end, and the consumers' own enforcement forbids ``.as_py()``, ``.to_pylist()`` and a dict
built per row in their code: a whole column turned into Python objects is a copy the size of the data in the serving
process, and the easy way to put back the per-row work Arrow removed. A few places do need a handful of values as
Python: up to five example rows of a failed check, for a log line (reports' ``pod/lsf.py``); the newest reset marker
of each of the few tables asked (reports' ``pod/storage.py``). Each such site needed an exemption line of its own
(owner ruling, 2026-12-04); this module is the door they go through instead.

It is bounded by construction: the caller says how many it expects (``at_most``, never above
:data:`FEW_VALUES_CEILING`), and an input holding more is refused with :class:`TooManyValuesError` before anything is
converted, never cut short. A cut answer would read as all of them; a refusal names the count, so the site either had
a defect in what it fed or is a bulk read that belongs in Arrow.

Imports without pyarrow (``tests/enforcement/test_core_imports_without_arrow.py``): it calls only the methods of the
Arrow object it is handed (``len``, ``num_rows``, ``select``, ``to_pylist``), so pyarrow is named for the type checker
alone, and a process without the ``arrow`` extra holds no Arrow to hand it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Final

from threetears.interfaces.errors import PicklesWhole

if TYPE_CHECKING:
    import pyarrow as pa

__all__ = ["FEW_VALUES_CEILING", "TooManyValuesError", "few_rows", "few_values"]

#: the most values or rows one call may ask for. WHY 256: the sites this door is for ask for five examples or one
#: marker per table asked (a handful); a few hundred Python objects cost nothing in a serving process, and a cap far
#: above that would let a bulk read through the door it exists to keep shut
FEW_VALUES_CEILING: Final = 256


class TooManyValuesError(PicklesWhole, ValueError):
    """an input to :func:`few_values` or :func:`few_rows` holding more than the caller's ``at_most``: refused whole,
    never cut short, since a cut answer would read as every value there is.

    :ivar count: how many values or rows the input held
    :ivar at_most: the most the caller asked for
    """

    def __init__(self, count: int, at_most: int) -> None:
        super().__init__(
            f"{count} values where at most {at_most} were asked: few_values and few_rows read a few values as Python "
            "and refuse more rather than cut them short; bulk data stays Arrow"
        )
        self.count = count
        self.at_most = at_most


def _checked(count: int, at_most: int) -> None:
    """refuse an ``at_most`` outside 1 .. :data:`FEW_VALUES_CEILING`, then a ``count`` above it."""
    if not 1 <= at_most <= FEW_VALUES_CEILING:
        raise ValueError(
            f"at_most must be between 1 and FEW_VALUES_CEILING ({FEW_VALUES_CEILING}), not {at_most}: this door reads "
            "a few values as Python, never bulk data"
        )
    if count > at_most:
        raise TooManyValuesError(count, at_most)


def few_values(values: pa.Array | pa.ChunkedArray, *, at_most: int) -> list[Any]:
    """a few Arrow values as Python objects, in order (a null is ``None``), refusing more than ``at_most``.

    For a handful of values a site needs as Python (an example for a log line, one marker per table asked), never for
    bulk data, which stays Arrow. The length is checked before anything is converted, so an oversized input costs
    nothing but the refusal.

    :param values: the values
    :ptype values: pa.Array | pa.ChunkedArray
    :param at_most: the most values the caller expects, 1 to :data:`FEW_VALUES_CEILING`
    :ptype at_most: int
    :return: the values as Python objects, in order; empty for no values
    :rtype: list[Any]
    :raises ValueError: for an ``at_most`` below 1 or above :data:`FEW_VALUES_CEILING`
    :raises TooManyValuesError: for more than ``at_most`` values
    """
    _checked(len(values), at_most)
    converted: list[Any] = values.to_pylist()
    return converted


def few_rows(
    table: pa.Table | pa.RecordBatch, *, at_most: int, columns: Sequence[str] | None = None
) -> list[dict[str, Any]]:
    """a few Arrow rows as dicts of Python objects, in order, refusing more than ``at_most``.

    For a handful of rows a site needs as Python (up to five examples of a failed check, the newest marker of each
    table asked), never for bulk data, which stays Arrow. The row count is checked before anything is converted, so an
    oversized table costs nothing but the refusal.

    :param table: the rows
    :ptype table: pa.Table | pa.RecordBatch
    :param at_most: the most rows the caller expects, 1 to :data:`FEW_VALUES_CEILING`
    :ptype at_most: int
    :param columns: the columns each dict holds, in this order; every column when None
    :ptype columns: Sequence[str] | None
    :return: one dict per row, column name to value, in order; empty for no rows
    :rtype: list[dict[str, Any]]
    :raises ValueError: for an ``at_most`` below 1 or above :data:`FEW_VALUES_CEILING`
    :raises TooManyValuesError: for more than ``at_most`` rows
    :raises KeyError: for a column ``table`` does not hold
    """
    _checked(table.num_rows, at_most)
    named = table if columns is None else table.select(list(columns))
    converted: list[dict[str, Any]] = named.to_pylist()
    return converted
