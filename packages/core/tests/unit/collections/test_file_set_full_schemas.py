"""a cut's live full's table schemas, read without a row decoded and held to the definition its ``live.json`` entry
records (:func:`threetears.core.collections.file_set_files.read_live_full_schemas`): what a reader that never wrote a
table declares to merge the cut's chain."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.ipc as pa_ipc
import pytest

from threetears.core.collections.file_set_files import (
    FullSchemaUnfitError,
    file_set_dir,
    read_live_full_schemas,
    read_live_merged,
)
from threetears.core.collections.file_sets import FileSetSpec, FileSetTable, FileSetWriter
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import SharedArrowStore

_COUNTS = pa.schema(
    [
        pa.field("race_id", pa.string(), nullable=False),
        pa.field("county", pa.int32(), nullable=False),
        pa.field("votes", pa.int64()),
        pa.field("pct", pa.float64()),
    ]
)
_PANEL = pa.schema([pa.field("race_id", pa.string(), nullable=False), pa.field("shown", pa.int64())])
_KEYS = {"counts": ("race_id", "county"), "panel": ("race_id",)}
_TABLES = {
    "counts": FileSetTable(schema=_COUNTS, key=_KEYS["counts"], kind="newest"),
    "panel": FileSetTable(schema=_PANEL, key=_KEYS["panel"], kind="newest"),
}
_AT = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    made = tmp_path / "volume"
    made.mkdir()
    return made


@pytest.fixture
async def writer(tmp_path: Path, root: Path) -> AsyncIterator[FileSetWriter]:
    workers = ProcessWorkers(workers=1, name="test full schemas")
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    try:
        yield FileSetWriter(root, workers=workers, handoff=store)
    finally:
        await workers.close()


def _spec() -> FileSetSpec:
    return FileSetSpec(set_name="schemas", cut="TX", tables=_TABLES)


async def _written(writer: FileSetWriter) -> FileSetSpec:
    spec = _spec()
    counts = pa.table({"race_id": ["a", "b"], "county": [1, 2], "votes": [3, 4], "pct": [0.5, -0.0]}, schema=_COUNTS)
    panel = pa.table({"race_id": ["a"], "shown": [1]}, schema=_PANEL)
    await writer.write_full(spec, 7, {"counts": counts, "panel": panel}, data_time=_AT)
    return spec


def _live_path(root: Path, spec: FileSetSpec) -> Path:
    return file_set_dir(root, spec.set_name, spec.cut) / "live.json"


def _recorded(root: Path, spec: FileSetSpec, change: Any) -> None:
    """``live.json`` rewritten with its full's entry changed by ``change``."""
    path = _live_path(root, spec)
    body = json.loads(path.read_text())
    change(body["live"]["files"][0])
    path.write_text(json.dumps(body))


async def test_the_full_schemas_are_the_declared_columns_and_declare_the_merge(
    writer: FileSetWriter, root: Path
) -> None:
    """each table asked answers the columns the writer declared (names, types, nullability) at the live version, and
    those schemas declare a merge that reads the cut's rows as the writer's own declaration does."""
    spec = await _written(writer)
    version, schemas = read_live_full_schemas(root, spec.set_name, spec.cut, _KEYS)
    assert version == 7
    assert schemas["counts"].equals(_COUNTS)
    assert schemas["panel"].equals(_PANEL)
    learnt = FileSetSpec(
        set_name=spec.set_name,
        cut=spec.cut,
        tables={name: FileSetTable(schema=schemas[name], key=_KEYS[name], kind="newest") for name in _KEYS},
    )
    _, merged = read_live_merged(root, spec.set_name, spec.cut, learnt.plans())
    _, declared = read_live_merged(root, spec.set_name, spec.cut, spec.plans())
    for name in _KEYS:
        assert merged[name].equals(declared[name]), name


async def test_no_row_is_decoded(writer: FileSetWriter, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """the schemas come from each stream's schema message alone: no stream is opened as a record batch reader."""
    spec = await _written(writer)

    def _decoded(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a stream's rows were opened")

    monkeypatch.setattr(pa_ipc, "open_stream", _decoded)
    _, schemas = read_live_full_schemas(root, spec.set_name, spec.cut, {"panel": _KEYS["panel"]})
    assert list(schemas) == ["panel"]


async def test_a_schema_not_its_recorded_digest_is_refused(writer: FileSetWriter, root: Path) -> None:
    """a full whose entry records another definition of a table, or one read under another key, is refused by name;
    never answered as a guess."""
    spec = await _written(writer)
    with pytest.raises(FullSchemaUnfitError, match="panel"):
        read_live_full_schemas(root, spec.set_name, spec.cut, {"panel": ("shown",)})
    await asyncio.to_thread(_recorded, root, spec, lambda entry: entry["defined"].update({"counts": "k1:" + "0" * 16}))
    with pytest.raises(FullSchemaUnfitError, match="counts"):
        read_live_full_schemas(root, spec.set_name, spec.cut, _KEYS)
    # the other table still answers: the refusal is of the table that does not fit
    _, schemas = read_live_full_schemas(root, spec.set_name, spec.cut, {"panel": _KEYS["panel"]})
    assert schemas["panel"].equals(_PANEL)


async def test_a_columns_only_record_is_held_to_the_columns(writer: FileSetWriter, root: Path) -> None:
    """an entry recorded in the columns-only form (before keys were recorded) is held to the columns alone."""
    spec = await _written(writer)
    # the columns-only form as the module's docs spell it: each column's name and type, hashed, 16 hex
    columns = [[field.name, str(field.type)] for field in _PANEL]
    columns_only = hashlib.sha256(json.dumps(columns, separators=(",", ":")).encode()).hexdigest()[:16]
    await asyncio.to_thread(_recorded, root, spec, lambda entry: entry["defined"].update({"panel": columns_only}))
    _, schemas = read_live_full_schemas(root, spec.set_name, spec.cut, {"panel": ("anything",)})
    assert schemas["panel"].equals(_PANEL)
    await asyncio.to_thread(_recorded, root, spec, lambda entry: entry["defined"].update({"panel": "0" * 16}))
    with pytest.raises(FullSchemaUnfitError):
        read_live_full_schemas(root, spec.set_name, spec.cut, {"panel": _KEYS["panel"]})


async def test_no_record_no_table_or_no_chain_is_refused(writer: FileSetWriter, root: Path) -> None:
    """a cut with no ``live.json`` is a LookupError; a table the full does not hold, or an entry that records no
    definition, is refused, never guessed at."""
    with pytest.raises(LookupError):
        read_live_full_schemas(root, "schemas", "TX", _KEYS)
    spec = await _written(writer)
    with pytest.raises(FullSchemaUnfitError, match="other"):
        read_live_full_schemas(root, spec.set_name, spec.cut, {"other": ("race_id",)})
    await asyncio.to_thread(_recorded, root, spec, lambda entry: entry.pop("defined"))
    with pytest.raises(FullSchemaUnfitError, match="records no definition"):
        read_live_full_schemas(root, spec.set_name, spec.cut, _KEYS)
