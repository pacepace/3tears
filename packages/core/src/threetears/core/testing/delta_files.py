"""A delta file read back as Python changes, for a test that reads a small file back and compares its rows.

No serving path reads a delta file so: the copy and the fold apply a file from its Arrow
(:func:`~threetears.core.collections.delta_files.read_delta_table`,
:class:`~threetears.core.collections.delta_files.HeldDeltaRows`), since a row as a Python dict costs about ten times its
Arrow (291 MB for a 200,000-row file of 15 text columns, 2026-11-23 audit). Here, where only tests import it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from collections.abc import Mapping, Sequence

from threetears.core.collections.delta_files import DeltaChange, read_delta_table
from threetears.core.collections.epoch_change import key_text

__all__ = ["apply_delta_key", "apply_delta_row", "read_delta_file"]


@dataclass(frozen=True, slots=True)
class _DeltaFile:
    """a delta file read back as Python changes (:func:`read_delta_file`): the table it holds rows of, the write that
    saved it, and its changes in order.

    :ivar table: the table
    :ivar write: the write's unique id
    :ivar key: the table's key columns, in key order
    :ivar changes: every row and delete marker, in the order written
    :ivar prefixes: the key prefixes the write cleared before them, as text (each value ``key_text``'s spelling of
        the typed value the file reads as): the reference's Python form, which :func:`apply_delta_row`'s callers match
        rows against with ``delta_files.under_prefix``
    :ivar prefix_epochs: beside :attr:`prefixes`, each clear's stamp, when the file says every delete marker and clear
        is stamped; None when it does not (``DeltaTable.prefix_epochs``)
    :ivar copy_only: the positions, among :attr:`prefixes`, of the copy-only clears
    """

    table: str
    write: str
    key: tuple[str, ...]
    changes: list[DeltaChange]
    prefixes: tuple[dict[str, str], ...] = ()
    prefix_epochs: tuple[int, ...] | None = None
    copy_only: tuple[int, ...] = ()

    @property
    def stamped(self) -> bool:
        """whether the file says every delete marker and clear it holds carries its row epoch."""
        return self.prefix_epochs is not None


def read_delta_file(path: Path, *, table: str | None = None) -> _DeltaFile:
    """read a delta file saved by :func:`~threetears.core.collections.delta_files.write_delta_file` as Python changes,
    every row a dict. Blocking.

    :param path: the file
    :ptype path: Path
    :param table: the table whose file it must be; None checks none
    :ptype table: str | None
    :return: the file's table, write, key and changes
    :rtype: _DeltaFile
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: when it is there but not a delta file of this format, of ``table`` and of the
        write its name says
    :raises OSError: when the volume cannot read it (an errno)
    :raises ImportError: without pyarrow
    """
    read = read_delta_table(path, table=table)
    changes = [
        DeltaChange(row=row, deleted=deleted, written=read.sets[written])
        for row, deleted, written in zip(
            read.rows.to_pylist(), read.deleted.to_pylist(), read.written.to_pylist(), strict=True
        )
    ]
    named = [] if read.prefixes is None else read.prefixes.to_pylist()
    # the width is the declared schema's last column (``arrow_keys.prefix_table_schema``), named from the schema here
    # so this module imports without the Arrow extras (``test_core_imports_without_arrow``)
    width = read.prefixes.schema.names[-1] if read.prefixes is not None else ""
    prefixes = tuple({column: key_text(prefix[column]) for column in read.key[: prefix[width]]} for prefix in named)
    stamps = None if read.prefix_epochs is None else tuple(read.prefix_epochs.to_pylist())
    return _DeltaFile(
        table=read.table,
        write=read.write,
        key=read.key,
        changes=changes,
        prefixes=prefixes,
        prefix_epochs=stamps,
        copy_only=read.copy_only,
    )


def apply_delta_row(held: Mapping[str, Any] | None, change: DeltaChange) -> dict[str, Any] | None:
    """the row L3 holds after a delta file's change, from the row it held before: merged as its upsert merged it.

    A delete leaves no row. A row L3 did not hold is the row as the write inserted it, every column as the file shows
    it (a column it left out is its fixed database default, or null). A row L3 held keeps every column the write did not set, its key and its ``date_created``
    (immutable, never set by an upsert) among them, and takes the file's value of each column the write set
    (:func:`~threetears.core.backends.schema_sql.upsert_set_columns`); a write that set none (a table that ignores
    conflicts) leaves it as it was. A versioned table's write names every column, its key and ``date_created`` among
    them (:func:`~threetears.core.backends.schema_sql.versioned_write_set`): the held row becomes the file's row, as
    L3's newest version is the one the write appended. Pure: the rule the copy and the fold apply a file by, in Arrow
    (:class:`~threetears.core.collections.delta_files.HeldDeltaRows`), here a row at a time as the tests' reference.

    :param held: the row held before the change, keyed by column; None when there was none
    :ptype held: Mapping[str, Any] | None
    :param change: the file's change (a delta file's change, :class:`~threetears.core.collections.delta_files.DeltaChange`)
    :ptype change: DeltaChange
    :return: the row held after it, keyed by column; None when the change deleted it
    :rtype: dict[str, Any] | None
    """
    if change.deleted:
        return None
    if held is None:
        return dict(change.row)
    merged = dict(held)
    for name in change.written:
        merged[name] = change.row[name]
    return merged


def apply_delta_key(
    held: Mapping[str, Any] | None,
    floor: int | None,
    changes: Sequence[DeltaChange],
    clears: Sequence[tuple[int | None, bool]],
    *,
    stamped: bool,
    epochs: bool,
) -> tuple[dict[str, Any] | None, int | None]:
    """the row one key holds after one delta file, and the stamp a later file's upsert of it must reach, from the row
    and that stamp before: the row epoch rules a copy's merge and the fold apply a file by, in Arrow
    (:class:`~threetears.core.collections.delta_files.HeldDeltaRows`), here a key at a time as the tests' reference.
    Each change applies by :func:`apply_delta_row`.

    Why (2026-12-05, build-order steps 4 to 6): :func:`apply_delta_row` alone is the files' order; L3 keeps the newest
    row epoch of a key whatever order its commits' records reach the log. With ``epochs`` (the rows hold ``epoch``):

    - an upsert takes the file row's epoch whatever its write set, and is turned away below the held row's epoch (the
      held row being the one from before the file, until one of the file's changes of the key applies) or below
      ``floor``; a null on either side applies;
    - of a ``stamped`` file: a delete marker below the held row's epoch is turned away; a clear at C removes a held
      row below C (a copy-only clear: at or below C) or with no epoch; each delete's epoch and each clear's C (a
      copy-only one's plus one) raise ``floor`` after the file;
    - of a file not stamped: a clear removes the held row and a delete applies, as before, and neither is remembered.

    Without ``epochs``: the clears remove the held row, then each change applies in order, as before.

    :param held: the key's row before the file; None for none
    :ptype held: Mapping[str, Any] | None
    :param floor: the stamp an upsert of the key must reach, from the files before in the pass; None for none
    :ptype floor: int | None
    :param changes: the file's changes of the key, in the order written
    :ptype changes: Sequence[DeltaChange]
    :param clears: each clear of the file reaching the key: its stamp (None for a file not stamped) and whether it is
        a copy-only clear
    :ptype clears: Sequence[tuple[int | None, bool]]
    :param stamped: the file says every delete marker and clear is stamped
    :ptype stamped: bool
    :param epochs: the rows hold the row epoch
    :ptype epochs: bool
    :return: the row after the file (None for none), and the stamp after it
    :rtype: tuple[dict[str, Any] | None, int | None]
    """
    row: dict[str, Any] | None = None if held is None else dict(held)
    if not epochs:
        if clears:
            row = None
        for change in changes:
            row = apply_delta_row(row, change)
        return row, floor
    bar: int | None = None
    plain = False
    for stamp, copy_only in clears:
        if not stamped or stamp is None:
            plain = True
        else:
            reach = stamp + 1 if copy_only else stamp
            bar = reach if bar is None else max(bar, reach)
    if row is not None and (plain or (bar is not None and (row.get("epoch") is None or row["epoch"] < bar))):
        row = None
    compare = row is not None
    for change in changes:
        epoch = change.row.get("epoch")
        if not change.deleted and epoch is not None and floor is not None and epoch < floor:
            continue
        if compare and row is not None and (not change.deleted or stamped):
            had = row.get("epoch")
            if epoch is not None and had is not None and epoch < had:
                continue
        after = apply_delta_row(row, change)
        if after is not None:
            after["epoch"] = epoch
        row, compare = after, False
    if stamped:
        for change in changes:
            epoch = change.row.get("epoch")
            if change.deleted and epoch is not None:
                floor = epoch if floor is None else max(floor, epoch)
        if bar is not None:
            floor = bar if floor is None else max(floor, bar)
    return row, floor
