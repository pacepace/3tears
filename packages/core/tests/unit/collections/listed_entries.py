"""One record's entry in its table's durable delta list, through the list's own doors: listed by 3tears' list writer
(``append_delta_list_job``), read back as a reader reads it (``delta_file_ranges_at``), and the entry as the list
stores it, read from its block by the list's documented layout. A support module under a plain name, for the tests of
what an entry keeps (a keys-only mark, an owed kind): each reaches the list's encoding through these, never through
the list module's private codec.

Why the stored block is read and rewritten here: what such a test pins is the stored form itself (a field written only
where it is true, an entry written before a field still reading), so it reads the bytes the writer wrote, and stands
in for an older writer by writing the entry back without the field.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Final

from threetears.core.collections.delta_list import (
    DeltaListPosition,
    append_delta_list_job,
    delta_file_ranges_at,
)
from threetears.core.collections.epoch_change import DeltaFileRecord, EpochChange, EpochWalk
from threetears.core.process_workers import ProcessWorkers
from threetears.core.testing.delta_lists import delta_list_entry
from packages.core.tests.copy_workers_support import as_the_pool

#: the log's incarnation every listed record's token names (``inc:<n>``)
INCARNATION: Final = "inc"


def _block_path(root: Path, table: str) -> Path:
    """the list's first block, by its documented layout: ``<root>/<table>/records/<incarnation>/0.json``."""
    return root / table / "records" / INCARNATION / "0.json"


class _NoLog:
    """the epoch log when the list holds the whole range: a reader of it never walks the log, so any walk fails."""

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        raise AssertionError(f"the list holds {token} of {table_name}: the log is not read")

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        raise AssertionError(f"the list holds {table_name} through {upto}: the log is not walked")


def list_alone(root: Path, change: EpochChange) -> dict[str, Any]:
    """list ``change`` alone, at position 1 of its table's list, as the writer's fold lists it; answer its entry as
    stored.

    :param root: the delta files' root
    :ptype root: Path
    :param change: the record, its token ``inc:<n>``
    :ptype change: EpochChange
    :return: the entry as the list's block holds it
    :rtype: dict[str, Any]
    """
    as_the_pool(
        append_delta_list_job, str(root), change.table, INCARNATION, f"{INCARNATION}:0", [delta_list_entry(1, change)]
    )
    (stored,) = json.loads(_block_path(root, change.table).read_bytes())["entries"]
    return dict(stored)


def store_as_older(root: Path, table: str, entry: dict[str, Any]) -> None:
    """write the table's one listed entry back as ``entry``: an entry as a writer built before a field stored it.

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: str
    :param entry: the entry, as stored
    :ptype entry: dict[str, Any]
    """
    path = _block_path(root, table)
    body = json.loads(path.read_bytes())
    body["entries"] = [entry]
    path.write_text(json.dumps(body, sort_keys=True, separators=(",", ":")))


async def read_back(root: Path, change: EpochChange, workers: ProcessWorkers) -> DeltaFileRecord:
    """the listed record of ``change`` as a reader following by list position reads it: the range from the list's
    start through its token.

    :param root: the delta files' root
    :ptype root: Path
    :param change: the listed record
    :ptype change: EpochChange
    :param workers: the worker processes the list's blocks are read in
    :ptype workers: ProcessWorkers
    :return: the record, typed as the reader takes it
    :rtype: DeltaFileRecord
    """
    start = DeltaListPosition(token=f"{INCARNATION}:0", position=0)
    (answer,) = await delta_file_ranges_at(_NoLog(), root, {change.table: (start, change.token)}, workers=workers)
    assert answer.span.outcome == "complete", answer
    (record,) = answer.span.records
    return record
