"""A key-prefix delete of a table that opts in to delta files, settled when its commit named no file.

The contract this pins (run 2 of 2026-12-05, 05:49:06Z: a load's run-marker transaction timed out on
``l3.tx.delete_prefixes`` after 7 s and was rolled back; its settle named no file, the prefixes went to
``CollectionRegistry.drop_partitions``, the writer's own copy refused all 52 as a record naming no file and reloaded
52 states, 5,185,587 rows, for 0 rows changed):

- a transaction whose commit did not land (its body raised: a timeout, a 40001-style error) tells no derived cache
  (a copy) anything, asks no reload and advances nothing; only this process's own L1 under the prefixes is dropped;
- a COMMIT the database itself refused (its own error, not a lost connection) did not land: the same;
- a commit in doubt on a pod does the same: its broker records the commit, naming its file, if it landed;
- a commit in doubt with no generation source does the same: there even a commit that landed names no epoch and
  tells no copy, so in doubt misses nothing a landed one would have told;
- a commit in doubt on a direct pool (this process records its own changes) is settled as before: its copies are told
  the prefixes and the table advances, so a commit that landed is never missed;
- a commit that landed is settled as before, from its delta file;
- a table that does not opt in to delta files is settled as before, however its transaction ended.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from asyncpg.exceptions import SerializationError, UniqueViolationError

from threetears.core.collections import WRITE_GENERATION, CollectionRegistry
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.epoch_change import ChangedRow, EpochChange
from threetears.core.collections.schema_backed import (
    BIGINT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    collection_for_schema,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.entities.base import BaseEntity
from threetears.core.exceptions import DataLayerUnavailableError
from threetears.core.testing.l1_tables import TEST_L1_TABLE

from packages.core.tests.durable_support import ConnOnlyPool

_COLUMNS = [Column("state", STRING_TYPE), Column("run_id", BIGINT_TYPE), Column("geo", STRING_TYPE)]
_DELTA = TableSchema(
    name="lsf_marks",
    primary_key=("state", "run_id", "geo"),
    columns=list(_COLUMNS),
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)
_PLAIN = TableSchema(
    name="lsf_plain_marks",
    primary_key=("state", "run_id", "geo"),
    columns=list(_COLUMNS),
    l1_eviction=TEST_L1_TABLE,
)
#: the prefixes of one run in two states, as a load's run markers name them
_PREFIXES = [{"state": "AK", "run_id": 17936424927660}, {"state": "US", "run_id": 17936424927660}]
_AS_TEXT = [{"state": "AK", "run_id": "17936424927660"}, {"state": "US", "run_id": "17936424927660"}]


class _Mark(BaseEntity):
    primary_key_field = "geo"


class _Dropping:
    """records each drop of this process's own cached rows under some prefixes, then drops them."""

    dropped: list[list[dict[str, str]]]

    async def drop_cached_prefixes(self, prefixes: Sequence[Mapping[str, str]]) -> int:
        self.dropped.append([dict(prefix) for prefix in prefixes])
        dropped: int = await super().drop_cached_prefixes(prefixes)  # type: ignore[misc]
        return dropped


class _Marks(_Dropping, collection_for_schema(_DELTA, entity_class=_Mark)):  # type: ignore[misc]
    write_generation = WRITE_GENERATION


class _PlainMarks(_Dropping, collection_for_schema(_PLAIN, entity_class=_Mark)):  # type: ignore[misc]
    write_generation = WRITE_GENERATION


class _Transaction:
    """the connection's transaction: its exit raises ``failure`` when the body did not (a COMMIT that raised)."""

    def __init__(self, failure: BaseException | None) -> None:
        self.failure = failure

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, exc_type: Any, *exc: Any) -> bool:
        if exc_type is None and self.failure is not None:
            raise self.failure
        return False


class _Conn:
    """a caller's connection: each prefix ``DELETE`` raises ``on_delete`` (or deletes nothing), its COMMIT raises
    ``on_commit``."""

    def __init__(self, *, on_delete: BaseException | None = None, on_commit: BaseException | None = None) -> None:
        self.on_delete = on_delete
        self.on_commit = on_commit

    def transaction(self, **options: Any) -> Any:
        return _Transaction(self.on_commit)

    async def fetchrow(self, sql: str, *params: Any) -> Any:
        raise AssertionError(f"a prefix delete reads no row: {sql!r}")

    async def fetch(self, sql: str, *params: Any) -> Any:
        raise AssertionError(f"a prefix delete reads no row: {sql!r}")

    async def execute(self, sql: str, *params: Any) -> str:
        if sql.startswith("DELETE") and self.on_delete is not None:
            raise self.on_delete
        return "DELETE 0"


class _PodSource:
    """a pod's generation source: its broker advances and records for it, so it records no change itself."""

    def __init__(self) -> None:
        self.advanced = 0

    async def current(self, table_name: str) -> str:
        return f"inc:{self.advanced}"

    async def advance(self, table_name: str) -> str:
        self.advanced += 1
        return f"inc:{self.advanced}"


class _DirectSource(_PodSource):
    """a direct pool's generation source: it records each advance's change itself."""

    def __init__(self) -> None:
        super().__init__()
        self.changes: list[EpochChange] = []

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        prefixes: Sequence[Mapping[str, str]] | None = None,
        delta_file: str | None = None,
        **_: Any,
    ) -> str:
        token = f"inc:{len(self.changes) + 1}"
        self.changes.append(
            EpochChange(
                table=table_name,
                token=token,
                whole_table=rows is None and not keys_unknown,
                keys_unknown=keys_unknown,
                rows=list(rows) if rows is not None else [],
                prefixes=[dict(prefix) for prefix in prefixes] if prefixes else None,
                delta_file=delta_file,
            )
        )
        return token


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """the shared volume a committed delete's delta file is saved on and read off."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


def _collection(kind: type[Any], source: _PodSource | None) -> tuple[Any, list[Any]]:
    """a collection of ``kind`` and everything its registry told the table's derived cache (a copy); ``source`` None:
    the registry has no generation source."""
    registry = CollectionRegistry()
    if source is not None:
        registry.set_generation_source(source)
    heard: list[Any] = []
    registry.register_derived_cache(
        kind.schema.name,
        on_row=lambda message: heard.append(("row", message)),
        on_table_dropped=lambda: heard.append("dropped"),
        on_partition=lambda prefix: heard.append(("partition", dict(prefix))),
        on_table_reset=lambda token: heard.append(("reset", token)),
        on_file_prefixes=lambda prefixes, epoch: heard.append(("file", [dict(p) for p in prefixes], epoch)),
        on_file_wanted=lambda wanted: heard.append(("wanted", wanted)),
    )
    collection = kind(registry, DefaultCoreConfig(), None)
    collection.l3_pool = ConnOnlyPool()
    collection.dropped = []
    return collection, heard


async def _delete(collection: Any, conn: _Conn) -> None:
    async with CallerTransaction(conn):
        await collection.delete_prefixes(_PREFIXES, conn=conn)


_FAILURES = [
    pytest.param(
        DataLayerUnavailableError(
            "NATS request failed: subject=aibots.l3.tx.delete_prefixes: request timed out: timeout=7.0s"
        ),
        id="timeout",
    ),
    pytest.param(
        SerializationError("current transaction is expired or aborted (SQLSTATE 40001)"), id="serialization_40001"
    ),
]


@pytest.mark.parametrize("failure", _FAILURES)
@pytest.mark.parametrize("source_kind", [_DirectSource, _PodSource], ids=["direct_pool", "pod"])
async def test_a_run_marker_transaction_that_failed_tells_no_copy_and_drops_only_this_process_s_l1(
    failure: BaseException, source_kind: type[_PodSource]
) -> None:
    """Flips if a failed run-marker transaction of a table that opts in to delta files tells a copy its prefixes
    (which it refuses as a record naming no file and reloads the prefixes' states whole), asks any reload, or
    advances the table: its commit was never sent, so L3 holds nothing it wrote. Its own L1 under them drops."""
    source = source_kind()
    collection, heard = _collection(_Marks, source)
    with pytest.raises(type(failure)):
        await _delete(collection, _Conn(on_delete=failure))
    assert heard == [], f"a copy was told a commit that did not land: {heard}"
    assert source.advanced == 0
    assert not isinstance(source, _DirectSource) or source.changes == []
    assert collection.dropped == [_AS_TEXT]


async def test_a_run_marker_transaction_that_committed_tells_the_copy_from_its_file() -> None:
    """Flips if a committed run-marker transaction of a table that opts in stops reaching the copy from its delta
    file, or reaches it as prefixes to read again: one advance whose record names the file and the prefixes, the
    copy told the file's cleared prefixes at that epoch."""
    source = _DirectSource()
    collection, heard = _collection(_Marks, source)
    await _delete(collection, _Conn())
    [change] = source.changes
    assert change.delta_file is not None and change.prefixes == _AS_TEXT
    assert heard == [("file", _AS_TEXT, change.token)]


@pytest.mark.parametrize("failure", _FAILURES)
async def test_a_failed_prefix_delete_of_a_table_with_no_delta_file_is_settled_as_before(
    failure: BaseException,
) -> None:
    """Flips if a table that does not opt in to delta files is settled differently after a failed prefix delete: its
    copies are told each prefix and the table advances once, its record naming them (a broader invalidation, never a
    missed one)."""
    source = _DirectSource()
    collection, heard = _collection(_PlainMarks, source)
    with pytest.raises(type(failure)):
        await _delete(collection, _Conn(on_delete=failure))
    assert heard == [("partition", prefix) for prefix in _AS_TEXT]
    [change] = source.changes
    assert change.prefixes == _AS_TEXT and change.delta_file is None


async def test_a_commit_in_doubt_on_a_pod_tells_no_copy_its_broker_records_it() -> None:
    """Flips if a pod's commit whose outcome is unknown (a lost reply) tells its own copy the prefixes with no file:
    its broker records the commit, naming the file the commit carried, if it landed, and every copy applies it from
    that record. Only this process's own L1 under them drops."""
    source = _PodSource()
    collection, heard = _collection(_Marks, source)
    with pytest.raises(ConnectionResetError):
        await _delete(collection, _Conn(on_commit=ConnectionResetError("reply lost")))
    assert heard == []
    assert source.advanced == 0
    assert collection.dropped == [_AS_TEXT]


async def test_a_commit_in_doubt_on_a_direct_pool_is_still_heard_by_every_copy() -> None:
    """Flips if a direct pool's commit whose outcome is unknown is left unheard: this process records its own
    changes, so its copies are told the prefixes and the table advances, its record naming them (they reload the
    prefixes' states from the next full: never a change that landed missed)."""
    source = _DirectSource()
    collection, heard = _collection(_Marks, source)
    with pytest.raises(ConnectionResetError):
        await _delete(collection, _Conn(on_commit=ConnectionResetError("reply lost")))
    assert heard == [("partition", prefix) for prefix in _AS_TEXT]
    [change] = source.changes
    assert change.prefixes == _AS_TEXT


@pytest.mark.parametrize("source_kind", [_DirectSource, _PodSource], ids=["direct_pool", "pod"])
async def test_a_commit_the_database_refused_tells_no_copy_and_drops_only_this_process_s_l1(
    source_kind: type[_PodSource],
) -> None:
    """Flips if a COMMIT the database answered with its own error (here a deferred unique check, SQLSTATE 23505) is
    settled as one that may have landed: the database refused it, so L3 holds nothing it wrote and no record of it is
    written. No copy is told, nothing advances, even on a direct pool; only this process's own L1 under the prefixes
    drops."""
    source = source_kind()
    collection, heard = _collection(_Marks, source)
    refused = UniqueViolationError("duplicate key value violates unique constraint")
    with pytest.raises(UniqueViolationError):
        await _delete(collection, _Conn(on_commit=refused))
    assert heard == [], f"a copy was told a commit the database refused: {heard}"
    assert source.advanced == 0
    assert not isinstance(source, _DirectSource) or source.changes == []
    assert collection.dropped == [_AS_TEXT]


@pytest.mark.parametrize("ended", ["landed", "in_doubt"])
async def test_with_no_generation_source_a_commit_in_doubt_is_settled_as_a_landed_one_is(ended: str) -> None:
    """Flips if, with no generation source, a commit in doubt and one that landed are settled differently: with no
    source nothing here names an epoch, so a commit that landed tells no copy and drops only this process's own L1
    under the prefixes (the copy hears it from the change log, if anything records one). A commit in doubt does the
    same, so it misses nothing a landed commit would have told."""
    collection, heard = _collection(_Marks, None)
    if ended == "landed":
        await _delete(collection, _Conn())
    else:
        with pytest.raises(ConnectionResetError):
            await _delete(collection, _Conn(on_commit=ConnectionResetError("reply lost")))
    assert heard == []
    assert collection.dropped == [_AS_TEXT]
