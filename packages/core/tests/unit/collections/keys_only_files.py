"""A keys-only delta file as 3tears' own writer makes it: the table's owner writing an owed ``keys`` file from the record
that names it (``DeltaRecreator.confirm_owed``), the one production writer of a keys-only file. A support module under
a plain name, for the tests of the readers of such a file: each reaches the file through that front door, never
through the delta-file module's private builder.

Why the owner's write and not a hand-built file: a reader's test then reads exactly the file the writer makes, its
keys typed as the table's, each once in key order, its prefixes, and marked confirmed as every keys-only file on a
volume is.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from threetears.core.collections.copy_follower import FollowedTable
from threetears.core.collections.delta_recreate import DeltaRecreator
from threetears.core.collections.epoch_change import (
    ChangedRow,
    EpochChange,
    EpochWalk,
    epoch_change_body,
    owed_delta_file_name,
    read_epoch_change_body,
)

#: the one record's epoch: the owner reads the change's keys from the record alone, so its place in a log is moot
_TOKEN = "inc:1"


class _OneRecord:
    """the epoch log holding the owed file's record alone. The record names its place as the change's only part, so
    the owner reads no other record of it (``part=(0, 1)``): any walk of the log fails the test."""

    def __init__(self, record: EpochChange) -> None:
        self.record = record

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.record if token == self.record.token and table_name == self.record.table else None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        raise AssertionError(f"an owed file of listed keys reads no other record: {table_name} {after}..{upto}")


async def keys_only_file(
    root: Path,
    table: FollowedTable,
    keys: Sequence[Sequence[str]],
    prefixes: Sequence[Mapping[str, str]] = (),
) -> str:
    """write a keys-only delta file of ``keys`` and ``prefixes`` under ``root`` as the table's owner writes an owed
    ``keys`` file, and answer its name under ``root``.

    :param root: the delta files' directory
    :ptype root: Path
    :param table: the table, its key and columns typing the file's key columns
    :ptype table: FollowedTable
    :param keys: the keys, each its key columns' text in key order (as a record names them), in any order, repeats
        allowed
    :ptype keys: Sequence[Sequence[str]]
    :param prefixes: the key prefixes the change cleared
    :ptype prefixes: Sequence[Mapping[str, str]]
    :return: the file's name under ``root``
    :rtype: str
    :raises ValueError: as the owner's write refuses the keys or a prefix
    """
    if keys and prefixes:
        # a record names keys or prefixes, never both (EpochChange: rows and a whole-table reach are exclusive), so
        # the owner never writes a keys-only file of both
        raise ValueError("an owed keys file is of listed keys or of prefixes, never both")
    name = owed_delta_file_name(table.name)
    body = epoch_change_body(
        table.name,
        [ChangedRow(ids=list(key)) for key in keys] if keys else None,
        prefixes=list(prefixes) or None,
        owed_delta_file=name,
        owed_kind="keys",
        part=(0, 1),
    )
    record = read_epoch_change_body(body, table.name, _TOKEN)
    # the owner's write reads nothing from L3 for a record of listed keys: an L3 of nothing
    owner = DeltaRecreator([table], object(), _OneRecord(record), root=root)
    outcome = await owner.confirm_owed(table.name, record)
    assert outcome == "recreated", f"the owner did not write {name}: {outcome}"
    return name
