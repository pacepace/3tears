"""A load of a table that saves delta files is refused before anything is sent when its key prefixes pass the bound of
one load's record.

Why (diagnosis of 2026-12-14, owner ruling the same day): the hub's broker records an ``l3.load_files`` request whose
key prefixes pass 128 KiB by its constants alone, dropping the prefixes, and checks the bound with the copy prefixes
only on a load's last request, after the others committed. A request that stops part way is then recorded keys
unknown, naming no file: for a table whose copies read each change from its delta file, a hole no copy can fill, which
the writer's start then vouches past. 3tears put no upper bound on a load's prefixes, and sends every one on every
request. So the pod refuses such a load before its first request, measured as the broker measures (one shared bound
and one shared measure, ``epoch_change.LOAD_KEY_PREFIXES_MAX_BYTES`` and ``key_prefixes_bytes``).

The contract pinned here:

- the bound is the broker's, half the record bound, and the measure is each prefix's JSON text summed;
- a load exactly at the bound goes, one request, its record naming every prefix;
- a load one byte past it, or whose copy-only drops take it past, is refused with nothing sent: no request, and not
  the replaced prefixes' delete either;
- a table that saves no delta file is loaded past the bound as before: the broker records it by its constants, wider
  than the load, never a hole, since its copies read no file.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

import pyarrow as pa
import pytest
from threetears.core.backends.protocol import DurableStore, FileLoad, LoadFile, LoadResult
from threetears.core.collections import WRITE_GENERATION, CollectionRegistry
from threetears.core.collections.delta_files import LoadDelta
from threetears.core.collections.epoch_change import (
    LOAD_KEY_PREFIXES_MAX_BYTES,
    ChangedRow,
    key_prefixes_bytes,
)
from threetears.core.collections.schema_backed import (
    INT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    collection_for_schema,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.entities.base import BaseEntity
from threetears.core.exceptions import LoadPrefixesTooLargeError
from threetears.core.testing.l1_tables import TEST_L1_TABLE

_KEY: Final = "office_key"


def _schema(*, delta_files: bool) -> TableSchema:
    return TableSchema(
        name="races_like" if delta_files else "races_plain",
        primary_key=(_KEY, "geo_id"),
        columns=[Column(_KEY, STRING_TYPE), Column("geo_id", STRING_TYPE), Column("votes", INT_TYPE, nullable=True)],
        l1_eviction=TEST_L1_TABLE,
        delta_files=delta_files,
    )


class _Source:
    """a direct pool's generation source: keeps each advance's prefixes."""

    def __init__(self) -> None:
        self.records: list[list[dict[str, str]] | None] = []

    async def current(self, table_name: str) -> str:
        return f"i:{len(self.records)}"

    async def advance(self, table_name: str) -> str:
        self.records.append(None)
        return f"i:{len(self.records)}"

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        prefixes: Sequence[dict[str, str]] | None = None,
        delta_file: str | None = None,
        copy_prefixes: Sequence[dict[str, str]] | None = None,
    ) -> str:
        self.records.append([dict(prefix) for prefix in prefixes] if prefixes else None)
        return f"i:{len(self.records)}"


class _Store(DurableStore):
    """L3 as a load reaches it: each request counted and answered loaded whole; a connection (the replaced prefixes'
    delete) counted and refused; every other way in refused."""

    def __init__(self) -> None:
        self.requests = 0
        self.connections = 0
        self.prefixes_sent: list[int] = []

    async def fetch_one(self, table: str, pk: Any, *, conn: Any = None) -> dict[str, Any] | None:
        raise AssertionError("a load reads no row")

    async def upsert(self, table: str, row: Any, **kwargs: Any) -> int:
        raise AssertionError("a load upserts no row")

    async def delete(self, table: str, pk: Any, *, conn: Any = None) -> None:
        raise AssertionError("a load deletes no row")

    async def scan(self, table: str, filters: Any = None) -> list[dict[str, Any]]:
        raise AssertionError("a load scans nothing")

    def acquire(self) -> Any:
        self.connections += 1
        raise AssertionError("the replaced prefixes' delete was sent")

    async def load_files(self, table: str, files: Sequence[LoadFile], **kwargs: Any) -> LoadResult:
        self.requests += 1
        self.prefixes_sent.append(len(kwargs["key_prefixes"]))
        return LoadResult(
            row_count=sum(file.rows for file in files),
            files=tuple(FileLoad(index=index, rows_loaded=file.rows) for index, file in enumerate(files)),
        )


def _collection(root: Path, monkeypatch: pytest.MonkeyPatch, *, delta_files: bool) -> tuple[Any, _Source, _Store]:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(root))

    class _Race(BaseEntity):
        primary_key_field = "geo_id"

    source, registry, store = _Source(), CollectionRegistry(), _Store()
    registry.set_generation_source(source)
    base = collection_for_schema(_schema(delta_files=delta_files), entity_class=_Race)
    made = type("_Races", (base,), {"write_generation": WRITE_GENERATION})(registry, DefaultCoreConfig(), None)
    made.l3_pool = store
    return made, source, store


#: one prefix's bytes at its fixed width: ``{"office_key": "k0000000"}``
_WIDTH: Final = key_prefixes_bytes([{_KEY: "k0000000"}])


def _office_keys(total: int) -> pa.Array:
    """office keys, each once, whose prefixes take exactly ``total`` bytes: fixed-width ones, then one padded to fit."""
    count = total // _WIDTH - 1
    last = total - count * _WIDTH - key_prefixes_bytes([{_KEY: ""}])
    keys = [f"k{n:07d}" for n in range(count)] + ["z" * last]
    assert key_prefixes_bytes({_KEY: key} for key in keys) == total
    return pa.array(keys, pa.string())


def _rows() -> pa.Table:
    return pa.table({_KEY: ["k0000000"], "geo_id": ["00001"], "votes": pa.array([1], pa.int64())})


async def _load(collection: Any, keys: pa.Array, *, delta: LoadDelta | None) -> int:
    return int(
        await collection.load_files(
            [LoadFile(url="https://bucket/races.parquet", rows=1)],
            columns=[_KEY, "geo_id", "votes"],
            prefix_column=_KEY,
            prefix_values=keys,
            delta=delta,
        )
    )


def test_the_bound_and_the_measure_are_the_brokers() -> None:
    """Flips if the shared bound or measure drifts from the hub broker's: 128 KiB (half the 256 KiB record bound),
    each prefix's ``json.dumps`` text summed. A pod passing what the broker drops puts the hole back."""
    assert LOAD_KEY_PREFIXES_MAX_BYTES == 128 * 1024
    prefixes = [{_KEY: "sn_NC1", "geo_id": "37001"}, {_KEY: "é"}]
    assert key_prefixes_bytes(prefixes) == sum(len(json.dumps(prefix)) for prefix in prefixes)


async def test_a_load_exactly_at_the_bound_goes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a load within the bound is refused: one request, naming every prefix, and its record names them."""
    collection, source, store = _collection(tmp_path, monkeypatch, delta_files=True)
    keys = _office_keys(LOAD_KEY_PREFIXES_MAX_BYTES)
    assert await _load(collection, keys, delta=LoadDelta(rows=[_rows()])) == 1
    assert store.requests == 1 and store.prefixes_sent == [len(keys)]
    (record,) = source.records
    assert record is not None and len(record) == len(keys)


async def test_a_load_one_byte_past_the_bound_is_refused_before_anything_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a load the broker would record without its prefixes is sent at all: no request, no delete of the
    prefixes it replaces, no record; the refusal names the size, the bound and what to do."""
    collection, source, store = _collection(tmp_path, monkeypatch, delta_files=True)
    keys = _office_keys(LOAD_KEY_PREFIXES_MAX_BYTES + 1)
    with pytest.raises(LoadPrefixesTooLargeError, match="fewer, wider prefixes") as refused:
        await _load(collection, keys, delta=LoadDelta(rows=[_rows()], replaces=[{_KEY: "k0000000"}]))
    assert (store.requests, store.connections, source.records) == (0, 0, [])
    error = refused.value
    assert (error.table, error.size, error.limit, error.prefixes) == (
        "races_like",
        LOAD_KEY_PREFIXES_MAX_BYTES + 1,
        LOAD_KEY_PREFIXES_MAX_BYTES,
        len(keys),
    )
    assert isinstance(error, ValueError), "a refusal of the load's arguments, as every other is"


async def test_copy_only_drops_that_take_a_load_past_the_bound_refuse_it_before_anything_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the broker's own check of key and copy prefixes together (made on the last request only, after the
    others committed) is left to find the load too large: the pod counts the drops in and sends nothing."""
    collection, source, store = _collection(tmp_path, monkeypatch, delta_files=True)
    keys = _office_keys(LOAD_KEY_PREFIXES_MAX_BYTES - _WIDTH * 4)
    drops = [{_KEY: f"d{n:07d}"} for n in range(5)]
    with pytest.raises(LoadPrefixesTooLargeError):
        await _load(collection, keys, delta=LoadDelta(rows=[_rows()], copy_only_prefixes=drops))
    assert (store.requests, store.connections, source.records) == (0, 0, [])


async def test_a_table_saving_no_delta_file_is_loaded_past_the_bound_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the refusal reaches a table that saves no delta file: the broker records its load by its constants,
    wider than the load but never a hole (its copies read no file), so it is sent as before."""
    collection, _source, store = _collection(tmp_path, monkeypatch, delta_files=False)
    keys = _office_keys(LOAD_KEY_PREFIXES_MAX_BYTES + 1)
    assert await _load(collection, keys, delta=None) == 1
    assert store.requests == 1 and store.prefixes_sent == [len(keys)]
