"""A plain cache hearing a restored change log's record (``EpochChange.restored``) pages nothing.

The contracts. The restored record's bracket (everything written since the restore's floor) is never paged: the table's
caches here drop once, a derived cache that takes no keys is told the table dropped, no reset callback is told, the mark
moves on, and nothing is read. An unmarked keys-unknown record with a bracket (a lost write's window) is paged as before.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from prometheus_client import REGISTRY

from threetears.core.collections import CollectionRegistry
from threetears.core.collections.change_notes import NotedKeysPage
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count

_TABLE = "lsf_runs_restored_plain"


class _Log:
    """the table's change records, as the broker's change reader answers them."""

    def __init__(self) -> None:
        self.records: dict[str, EpochChange] = {}

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get(token)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Notes:
    """the change notes: one key a page; counts each page asked for."""

    def __init__(self) -> None:
        self.pages = 0

    async def noted_keys(self, table: str, **_: Any) -> NotedKeysPage:
        self.pages += 1
        return NotedKeysPage(keys=(("1",),), whole_table=False, next=None)


def _drops() -> float:
    return REGISTRY.get_sample_value("collection_whole_table_drops_total", {"table": _TABLE, "why": "restored"}) or 0.0


def _world() -> tuple[CollectionRegistry, _Log, _Notes, list[str]]:
    registry = CollectionRegistry()
    registry.follow_generation(_TABLE)
    notes = _Notes()
    registry.set_noted_keys_reader(notes)
    told: list[str] = []
    registry.register_derived_cache(
        _TABLE,
        on_row=lambda message: told.append("row"),
        on_table_dropped=lambda: told.append("dropped"),
        on_partition=lambda partition: told.append("partition"),
        on_table_reset=lambda token: told.append("reset"),
    )
    return registry, _Log(), notes, told


def _record(log: _Log, token: str, *, restored: bool) -> None:
    now = datetime.now(UTC)
    log.records[token] = EpochChange(
        table=_TABLE, token=token, keys_unknown=True, noted_between=(now - timedelta(hours=1), now), restored=restored
    )


async def test_a_plain_cache_drops_the_table_once_and_reads_nothing_at_a_restored_record() -> None:
    """Flips if a registry with no copy of the table pages a restored record's bracket (index pages, each key read
    again), tells a reset, falls behind, or drops again when the walk passes the record again."""
    registry, log, notes, told = _world()
    await registry.catch_up_generation(_TABLE, "inc:1", changes=log)
    drops = _drops()
    _record(log, "inc:2", restored=True)
    await registry.catch_up_generation(_TABLE, "inc:2", changes=log)
    assert notes.pages == 0, "the restored record's bracket was paged"
    assert told == ["dropped"]
    assert registry.behind_reason(_TABLE) is None
    assert registry.generation_marks.recorded(_TABLE) == "inc:2"
    assert _drops() == drops + 1
    await registry.catch_up_generation(_TABLE, "inc:2", changes=log)
    assert told == ["dropped"] and _drops() == drops + 1 and notes.pages == 0


async def test_an_unmarked_keys_unknown_bracket_is_paged_as_before() -> None:
    """Flips if a keys-unknown record with a bracket that is not marked restored (a lost write's window, a broker's
    commit too big to list, a keeper built before the field) is no longer paged: its keys are told, nothing dropped."""
    registry, log, notes, told = _world()
    await registry.catch_up_generation(_TABLE, "inc:1", changes=log)
    drops = _drops()
    _record(log, "inc:2", restored=False)
    await registry.catch_up_generation(_TABLE, "inc:2", changes=log)
    assert notes.pages == 1
    assert told == ["row"]
    assert registry.behind_reason(_TABLE) is None
    assert registry.generation_marks.recorded(_TABLE) == "inc:2"
    assert _drops() == drops
