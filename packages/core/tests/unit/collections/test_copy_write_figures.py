"""What the shared copy's apply logs of its writes, per table (:mod:`threetears.core.collections.shared_copy`): bytes,
rows written, parts and rows carried (held rows copied because their part was rewritten), for a change and for its
let-go, and the let-go keys' bytes held apart. Why (reports, 2026-12-06): a load wrote ~27 GiB into a 3.9 GiB copy and
the log said only one total."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.collections import shared_copy
from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.shared_copy import KEYS, ROWS, ApplyHooks, ChangePage, SharedCopyBackend
from threetears.core.shared_arrow import SharedArrowStore

SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("office_key", pa.string()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
_KEY = ("state", "office_key", "candidate_id")
BY_STATE = PartRule("results", _KEY, scope_column="state")
_STATES = ("AZ", "GA", "NC", "PA", "VA")


def _rows(state: str, count: int, *, start: int = 0) -> pa.Table:
    return pa.table(
        {
            "state": pa.array([state] * count, pa.string()),
            "office_key": pa.array(["G"] * count, pa.string()),
            "candidate_id": pa.array(np.arange(start, start + count), pa.int64()),
            "votes": pa.array(np.ones(count, dtype=np.int64), pa.int64()),
        },
        schema=SCHEMA,
    )


class _Lines(logging.Handler):
    """each log line's fields, by its message."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[tuple[str, dict[str, Any]]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append((record.getMessage(), dict(getattr(record, "extra_data", None) or {})))

    def said(self, message: str) -> list[dict[str, Any]]:
        return [data for said, data in self.lines if said == message]


@pytest.fixture
def lines() -> Iterator[_Lines]:
    handler = _Lines()
    logger = logging.getLogger(shared_copy.__name__)
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


def _backend(store: SharedArrowStore, hooks: ApplyHooks | None = None) -> SharedCopyBackend:
    return SharedCopyBackend(
        store,
        {"results": SCHEMA},
        {"results": BY_STATE},
        hooks=hooks,
        preload=(copy_hooks.__name__,),
    )


async def test_a_change_of_one_new_row_logs_its_part_rewritten_the_held_rows_carried(
    store: SharedArrowStore, lines: _Lines
) -> None:
    """Flips if the change's line loses its per-table figures, or counts the rows a rewritten part carried as the
    change's own: one new row into VA's 10-row part writes the part whole, 11 rows, 10 of them carried."""
    backend = _backend(store)
    try:
        await backend.apply([ChangePage(ROWS, "results", pa.concat_tables([_rows(state, 10) for state in _STATES]))])
        first = lines.said("copy applied a change")[-1]
        assert first["written_by_table"]["results"]["rows_written"] == 50
        assert first["written_by_table"]["results"]["rows_carried"] == 0, "a first change carries nothing"
        await backend.apply([ChangePage(ROWS, "results", _rows("VA", 1, start=10))])
        line = lines.said("copy applied a change")[-1]
        results = line["written_by_table"]["results"]
        assert results["rows_written"] == 11
        assert results["rows_carried"] == 10
        assert results["parts"] == 1
        assert results["bytes"] > 0
        assert line["held_bytes"] == 0
        total = sum(table["bytes"] for table in line["written_by_table"].values()) + line["held_bytes"]
        assert total == line["written_bytes"]
    finally:
        await backend.close()


async def test_a_let_go_logs_its_writes_and_the_change_its_held_keys_bytes(
    store: SharedArrowStore, lines: _Lines
) -> None:
    """Flips if the let-go's writes are logged by no line, or the let-go keys held in the change's result are folded
    into its tables' bytes: two of VA's rows let go rewrite its part, its other 8 rows carried."""
    gone = (("VA", "G", 3), ("VA", "G", 4))
    backend = _backend(store, copy_hooks.LetsGo("results", _KEY, gone))
    try:
        applied = await backend.apply(
            [ChangePage(ROWS, "results", pa.concat_tables([_rows(state, 10) for state in _STATES]))]
        )
        assert applied.let_go is not None and applied.let_go.version is not None
        change = lines.said("copy applied a change")[-1]
        assert change["held_bytes"] > 0, "the let-go keys held in the change's result"
        assert change["written_by_table"]["results"]["rows_written"] == 50
        assert change["written_by_table"]["results"]["rows_carried"] == 0
        total = sum(table["bytes"] for table in change["written_by_table"].values()) + change["held_bytes"]
        assert total == change["written_bytes"]
        (let_go,) = lines.said("a change's let-go written")
        assert let_go["after_version"] == applied.version
        results = let_go["written_by_table"]["results"]
        assert results == {"bytes": results["bytes"], "rows_written": 8, "parts": 1, "rows_carried": 8}
        assert results["bytes"] > 0
        assert let_go["parts"] == 1
        assert let_go["rows_lost"] == {"results": 2}
        assert sum(table["bytes"] for table in let_go["written_by_table"].values()) == let_go["written_bytes"]
    finally:
        await backend.close()


async def test_a_change_line_splits_its_pages_by_kind_and_its_apply_by_step(
    store: SharedArrowStore, lines: _Lines
) -> None:
    """Flips if the change's line loses its pages and rows by kind, or the seconds and parts written of each step of its
    apply: its own pages, the settle hooks, their derived pages and the let-go's publish. Why: on the dev replay a
    forecast update's apply took 3.9-4.3 s at 34k rows as at 72k, and its line said one worker total. A change of 50 new
    rows and one key deleted writes the five states' parts; the hooks let two of VA's rows go, rewriting its part."""
    gone = (("VA", "G", 3), ("VA", "G", 4))
    backend = _backend(store, copy_hooks.LetsGo("results", _KEY, gone))
    try:
        deleted = _rows("GA", 1).select(list(_KEY))
        await backend.apply(
            [
                ChangePage(ROWS, "results", pa.concat_tables([_rows(state, 10) for state in _STATES])),
                ChangePage(KEYS, "results", deleted),
            ]
        )
        line = lines.said("copy applied a change")[-1]
        assert line["pages_by_kind"] == {"keys": {"pages": 1, "rows": 1}, "rows": {"pages": 1, "rows": 50}}
        steps = line["steps"]
        assert list(steps) == ["own_pages", "settle_hooks", "derived_pages", "let_go"]
        assert steps["own_pages"]["parts_written"] == 5
        assert steps["settle_hooks"]["parts_written"] == 0
        assert steps["derived_pages"]["parts_written"] == 0, "the hooks derive no pages, they only let go"
        assert steps["let_go"]["parts_written"] == 1, "VA's part rewritten without its two rows"
        worker = line["seconds"]["worker"] + 0.001
        assert all(0 <= steps[step]["seconds"] <= worker for step in ("own_pages", "settle_hooks", "derived_pages"))
        assert steps["let_go"]["seconds"] == line["seconds"]["let_go"]
    finally:
        await backend.close()
