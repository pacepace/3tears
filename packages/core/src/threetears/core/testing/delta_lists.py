"""A delta list entry made by hand, for a test or sample that writes a table's list in place of the writer's fold.

No serving path makes one entry so: the writer's fold makes a walk's entries with
:func:`~threetears.core.collections.delta_list.delta_list_entries`, on a thread taking turns with the loop once a walk
is long (cobalt dev, 2026-12-15: thousands of entries made in one turn of the loop were one of its 50-230 ms stalls).
Here, where only tests and the samples standing in for the fold import it.
"""

from __future__ import annotations

from typing import Any

from threetears.core.collections.delta_list import _delta_list_entry
from threetears.core.collections.epoch_change import EpochChange

__all__ = ["delta_list_entry"]


def delta_list_entry(position: int, change: EpochChange) -> tuple[Any, ...]:
    """one record's entry at ``position``, exactly as the writer's fold lists it (``delta_list`` module docstring,
    "An entry").

    :param position: its list position
    :ptype position: int
    :param change: the record, as the log gives it
    :ptype change: EpochChange
    :return: the entry, plain data, as ``append_delta_list_job`` takes it
    :rtype: tuple
    """
    return _delta_list_entry(position, change)
