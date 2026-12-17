"""a test's copy as a pod's backend keeps it: the copy's worker backend itself, or a DuckDB L1 that publishes each
applied state as shared Arrow.

:class:`SharedCopy` is the pod's own: a follower's backend over the copy's worker backend
(``collections.copy_stages.SharedCopyStages`` over ``collections.shared_copy.SharedCopyBackend``), each change applied
in its apply worker, each reload staged in its reload worker, with its query pool over the store it publishes in; a
test reads what the copy holds through :meth:`SharedCopy.rows` (the current version's parts, mapped: no DuckDB).

A copy follower has no cursor read of its copy (``design-copy-worker-backend.md``, chunk 3T-8): every read it makes is
a query worker's (``collections.copy_reads``), over the versions its backend publishes to a shared Arrow store with the
mark of the change each holds (``collections.shared_copy.MARK_TABLE``). A test drives the follower over the in-process
DuckDB it can inspect: :class:`PublishedCopy` stages and applies each change in it (its own staging and apply, called
through, so a test that patches them patches the copy) and, after every apply, publishes the applied state to a store
of its own, which its :attr:`PublishedCopy.queries` read. The publish reads the DuckDB in the test process: a fixture,
never a serving path.

Close each copy when done (:func:`close_published_copies` closes every one still open, of either kind; the collections
tests' conftest calls it after each test).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Protocol

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc

from threetears.core.cache.duckdb import DuckDBBackend, StagedChange, fetch_arrow_sized
from threetears.core.collections.copy_follower import FollowedTable
from threetears.core.collections.copy_parts import PartDeclaration, PartRule, part_rules, parts_of_keys
from threetears.core.collections.copy_lane import ApplyLane
from threetears.core.collections.copy_queries import CopyQueries
from threetears.core.collections.copy_reload import ReloadLane
from threetears.core.collections.copy_stages import SharedCopyStages
from threetears.core.collections.delta_files import ORDERED_METADATA, in_key_order
from threetears.core.collections.schema_backed import rail_arrow_types
from threetears.core.collections.shared_copy import (
    MARK_TABLE,
    ApplyHooks,
    ColumnHooks,
    SharedCopyBackend,
    held_parts,
    ruled_schema,
)
from threetears.core.frozen_state import frozen
from threetears.core.shared_arrow import MappedSegment, Parts, SharedArrowStore, version_files
from threetears.core.sql_fragments import quote_identifier
from threetears.interfaces.keyed.rows import DeclaredKey
from threetears.observe import get_logger, remove_tree

__all__ = [
    "TEST_PACK_BELOW_BYTES",
    "PublishedCopy",
    "SharedCopy",
    "close_published_copies",
    "copy_rows",
    "publish_in_parts",
]

log = get_logger(__name__)

#: a test's ``pack_below`` for a copy that packs (``shared_copy.SharedCopyBackend``, whose ``pack_below`` says why
#: 1 MiB is the measured size to give): packing is off by default, so a test that turns it on passes this
TEST_PACK_BELOW_BYTES = 1 << 20

#: the bytes a test's store may hold: every version a test publishes, with room for the follower's checkpoint jobs
_STORE_BYTES = 1 << 30


class _Closes(Protocol):
    """what :func:`close_published_copies` closes."""

    async def close(self) -> None:
        """close it."""
        ...


#: the copies made and not yet closed, in order: what :func:`close_published_copies` closes (a test helper's own list,
#: never reached by serving code)
_OPEN: list[_Closes] = []


class PublishedCopy:
    """a DuckDB L1 as a copy follower's backend: each change staged and applied in it, and each applied state then
    published as a version of a shared Arrow store with its mark, read by :attr:`queries`.

    :param backend: the DuckDB copy, its tables created
    :ptype backend: DuckDBBackend
    :param tables: the tables each version holds; None for every table the DuckDB holds (its stages and its mark
        table aside: every name starting ``__``)
    :ptype tables: Sequence[str] | None
    :param workers: the query workers
    :ptype workers: int
    :param rules: each table's parts: every table is published as the copy's worker backend holds it, cut into
        parts by its rule (``copy_parts.parts_of_keys``), each part in its key's order and saying so
        (``arrow_keys.KEY_ORDER_MARK``), so the follower's lookups (``CopyQueries.lookup``, the copy's keyed read) run
        the real path over them. A table given no rule here is held by a default one: one part, its key the DuckDB
        table's primary key (:func:`_whole_rules`). A table with no primary key (a key-less one) is published whole, in
        the DuckDB's order, and a lookup refuses it. A rule keyed without its scope column (a locator's) is refused:
        its locator is the worker backend's own (:class:`SharedCopy`)
    :ptype rules: Mapping[str, PartRule] | None
    :raises ValueError: for a rule keyed without its scope column
    """

    def __init__(
        self,
        backend: DuckDBBackend,
        tables: Sequence[str] | None = None,
        *,
        workers: int = 1,
        rules: Mapping[str, PartRule] | None = None,
    ) -> None:
        located = sorted(name for name, rule in (rules or {}).items() if rule.locator is not None)
        if located:
            raise ValueError(f"{located}: a table keyed without its scope column is published by SharedCopy alone")
        self.backend = backend
        self._tables = None if tables is None else tuple(tables)
        self._given: Mapping[str, PartRule] = frozen(rules or {})
        #: each published table's rule: the given ones, and a whole one for each other table with a primary key.
        #: Replaced whole at each publish (a table the DuckDB made since gets its rule then)
        self._rules: Mapping[str, PartRule] = self._given
        self._root = Path(tempfile.mkdtemp(prefix="published-copy-"))
        #: the store each applied state is published to
        self.store = SharedArrowStore(self._root / "shm", max_bytes=_STORE_BYTES)
        #: the follower's query pool over the store, reading each table by the rule its version records
        self.queries = CopyQueries(self.store, workers=workers)
        self._published = 0
        _OPEN.append(self)
        self.publish()

    def publish(self) -> None:
        """publish the state the DuckDB holds now, with the mark of the change it holds. Blocking (IO).

        :return: nothing
        :rtype: None
        """
        with self.backend.read_snapshot() as cursor:
            names = self._tables
            if names is None:
                found = cursor.execute(
                    "SELECT table_name FROM duckdb_tables() WHERE NOT starts_with(table_name, '__') ORDER BY 1"
                ).fetchall()
                names = tuple(str(row[0]) for row in found)
            tables: dict[str, Any] = {
                # right-sized, never DuckDB's one million-row batch per table (cache.duckdb.fetch_arrow_sized)
                name: fetch_arrow_sized(cursor.execute(f"SELECT * FROM {quote_identifier(name)}"))  # noqa: S608
                for name in names
            }
            mark = self.backend.staged_mark(cursor)
            keys = _primary_keys(cursor, names)
        self._rules = frozen({**_whole_rules(keys), **self._given})
        tables[MARK_TABLE] = pa.table({"mark": pa.array([mark], pa.int64())})
        publish_in_parts(self.store, f"c-{self._published}", tables, self._rules)
        self._published += 1

    def stage_rows(
        self,
        stage: str,
        table: str,
        rows: Any,
        key: Annotated[Sequence[str], DeclaredKey],
        *,
        unique_keys: bool = False,
    ) -> int:
        """stage rows in the DuckDB, as :meth:`~threetears.core.cache.duckdb.DuckDBBackend.stage_rows`.

        :param stage: the staging table
        :ptype stage: str
        :param table: the table the rows are for
        :ptype table: str
        :param rows: the rows
        :ptype rows: Any
        :param key: the table's key columns
        :ptype key: Annotated[Sequence[str], DeclaredKey]
        :param unique_keys: the rows hold each key once already
        :ptype unique_keys: bool
        :return: the rows staged
        :rtype: int
        """
        if unique_keys:
            return int(self.backend.stage_rows(stage, table, rows, key, unique_keys=True))
        # called as a follower calls it, so a test that patches the copy's stage_rows patches this call
        return int(self.backend.stage_rows(stage, table, rows, key))

    def stage_keys(
        self, stage: str, table: str, key: Sequence[str], keys: Any, *, rows_stage: str | None = None
    ) -> int:
        """stage keys in the DuckDB, as :meth:`~threetears.core.cache.duckdb.DuckDBBackend.stage_keys`.

        :param stage: the staging table
        :ptype stage: str
        :param table: the table the keys are of
        :ptype table: str
        :param key: the key columns, in order
        :ptype key: Sequence[str]
        :param keys: the keys
        :ptype keys: Any
        :param rows_stage: a staging table of ``table``'s rows to take these keys' rows out of; None for none
        :ptype rows_stage: str | None
        :return: the keys staged
        :rtype: int
        """
        return int(self.backend.stage_keys(stage, table, key, keys, rows_stage=rows_stage))

    def unstage_keys(self, stages: Sequence[str], table: str, key: Sequence[str], keys: Any) -> int:
        """take keys out of the DuckDB's staging tables, as :meth:`~threetears.core.cache.duckdb.DuckDBBackend.unstage_keys`.

        :param stages: the staging tables
        :ptype stages: Sequence[str]
        :param table: the table the stages are of
        :ptype table: str
        :param key: the key columns, in order
        :ptype key: Sequence[str]
        :param keys: the keys
        :ptype keys: Any
        :return: the keys given
        :rtype: int
        """
        return int(self.backend.unstage_keys(stages, table, key, keys))

    def copy_stage_keys(self, source: str, into: str, table: str, key: Sequence[str], keys: Any, others: Any) -> int:
        """copy some keys of a DuckDB staging table, as
        :meth:`~threetears.core.cache.duckdb.DuckDBBackend.copy_stage_keys`.

        :param source: the staging table copied from
        :ptype source: str
        :param into: the staging table made
        :ptype into: str
        :param table: the table the stages are of
        :ptype table: str
        :param key: the key columns, in order
        :ptype key: Sequence[str]
        :param keys: the keys kept
        :ptype keys: Any
        :param others: the source's other keys
        :ptype others: Any
        :return: the keys given
        :rtype: int
        """
        return int(self.backend.copy_stage_keys(source, into, table, key, keys, others))

    def stage_rows_of_keys(
        self, stage: str, table: str, columns: Annotated[Sequence[str], DeclaredKey], keys: Any, out: Sequence[str]
    ) -> Any:
        """a DuckDB staging table's rows of some keys, as
        :meth:`~threetears.core.cache.duckdb.DuckDBBackend.stage_rows_of_keys` (called as a follower calls it, so a
        test that patches the copy's read patches this call).

        :param stage: the staging table
        :ptype stage: str
        :param table: the table the stage is of
        :ptype table: str
        :param columns: the key columns asked by, a leading part of the key
        :ptype columns: Annotated[Sequence[str], DeclaredKey]
        :param keys: the keys or prefixes
        :ptype keys: Any
        :param out: the columns answered
        :ptype out: Sequence[str]
        :return: the rows
        :rtype: Any
        """
        return self.backend.stage_rows_of_keys(stage, table, columns, keys, out)

    def move_stage(self, source: str, into: str) -> None:
        """rename a DuckDB staging table, as :meth:`~threetears.core.cache.duckdb.DuckDBBackend.move_stage`.

        :param source: the staging table moved
        :ptype source: str
        :param into: its new name
        :ptype into: str
        """
        self.backend.move_stage(source, into)

    def drop_stage(self, *stages: str) -> None:
        """drop the DuckDB's staging tables, as :meth:`~threetears.core.cache.duckdb.DuckDBBackend.drop_stage`.

        :param stages: the staging tables
        :ptype stages: str
        """
        self.backend.drop_stage(*stages)

    def staged_stages(self) -> list[str]:
        """the DuckDB's staging tables now, as :meth:`~threetears.core.cache.duckdb.DuckDBBackend.staged_stages`.

        :return: their names
        :rtype: list[str]
        """
        return list(self.backend.staged_stages())

    async def apply_staged(self, changes: Sequence[StagedChange], *, mark: int | None = None) -> int:
        """apply the staged changes in the DuckDB (:meth:`~threetears.core.cache.duckdb.DuckDBBackend.apply_staged`), then publish the state it holds.

        :param changes: each table's change
        :ptype changes: Sequence[StagedChange]
        :param mark: the mark of the change applied; None leaves it as it was
        :ptype mark: int | None
        :return: the rows that went in
        :rtype: int
        """
        # the DuckDB's own apply and the publish, on a thread: the follower awaits a backend's apply on its loop
        rows = int(await asyncio.to_thread(self.backend.apply_staged, changes, mark=mark))
        await asyncio.to_thread(self.publish)
        return rows

    def schema_digest(self, table: str) -> str:
        """the DuckDB's digest of a table's columns, as :meth:`~threetears.core.cache.duckdb.DuckDBBackend.schema_digest`.

        :param table: the table
        :ptype table: str
        :return: the hex digest
        :rtype: str
        """
        return self.backend.schema_digest(table)

    async def close(self) -> None:
        """close the query pool and remove the store.

        :return: nothing
        :rtype: None
        """
        if self in _OPEN:
            _OPEN.remove(self)
        await self.queries.close()
        await asyncio.to_thread(remove_tree, self._root, log=log, what="a test's published copy store")


class SharedCopy:
    """the copy's worker backend as a follower's: :attr:`copy` (give it to the follower as its backend, and to its
    checkpoints), over a store of its own, read by :attr:`queries`. Its first version (every table empty, no mark) is
    published as it is made, as the backend publishes a first change's base (``SharedCopyStages.start``), so a test
    may make it outside the event loop.

    :param tables: the copied tables
    :ptype tables: Sequence[FollowedTable]
    :param workers: the query workers
    :ptype workers: int
    :param rules: each table's parts; None cuts each by its declared scope (``copy_parts.part_rules``)
    :ptype rules: Mapping[str, PartRule] | None
    :param derived: tables the hooks derive, beside the followed ones: each one's columns and parts
    :ptype derived: Mapping[str, tuple[pa.Schema, PartRule]] | None
    :param hooks: the backend's hooks (``shared_copy.ApplyHooks``, ``WholeHooks``); None for none
    :ptype hooks: ApplyHooks | None
    :param preload: modules the apply worker holds from its start (the hooks')
    :ptype preload: Sequence[str]
    :param max_bytes: the bytes the store may hold (a test at election-night size needs more than the default)
    :ptype max_bytes: int
    :param schemas: each followed table's columns as the copy holds them; None for the rail's types of its columns
    :ptype schemas: Mapping[str, pa.Schema] | None
    :param declared: the tables' part declaration (``copy_parts.PartDeclaration``): the copy sizes its rules by it,
        as a pod's does; None holds ``rules`` as given
    :ptype declared: PartDeclaration | None
    :param columns: the copy's computed columns (``shared_copy.ColumnHooks``); None for none
    :ptype columns: ColumnHooks | None
    :param records: the tables the backend keeps a record of recent deletes of (``SharedCopyBackend(records=)``)
    :ptype records: Collection[str]
    :param max_replay_bytes: the most bytes of changes the reload lane keeps to apply over one reload
        (``ReloadLane(max_replay_bytes=)``, the lane given to the stages as ``SharedCopyStages(reloads=)``); None for
        the lane's own bound
    :ptype max_replay_bytes: int | None
    """

    def __init__(
        self,
        tables: Sequence[FollowedTable],
        *,
        workers: int = 1,
        rules: dict[str, PartRule] | None = None,
        derived: Mapping[str, tuple[pa.Schema, PartRule]] | None = None,
        hooks: ApplyHooks | None = None,
        preload: Sequence[str] = (),
        max_bytes: int = _STORE_BYTES,
        schemas: Mapping[str, pa.Schema] | None = None,
        declared: PartDeclaration | None = None,
        columns: ColumnHooks | None = None,
        records: Collection[str] = (),
        max_replay_bytes: int | None = None,
    ) -> None:
        self._root = Path(tempfile.mkdtemp(prefix="shared-copy-"))
        #: the store the copy publishes in
        self.store = SharedArrowStore(self._root / "shm", max_bytes=max_bytes)
        held_schemas = {table.name: pa.schema(list(rail_arrow_types(table.columns).items())) for table in tables}
        schemas = {**held_schemas, **(schemas or {})}
        held = dict(part_rules(tables) if rules is None else rules)
        for name, (schema, rule) in (derived or {}).items():
            schemas[name] = schema
            held[name] = rule
        # each table's rule recorded with its columns, as the backend's every publish records it (a lookup reads by it)
        self.store.publish(
            "c-0",
            {
                table: Parts(schema=schema if table not in held else ruled_schema(schema, held[table]), parts={})
                for table, schema in schemas.items()
            },
        )
        backend = SharedCopyBackend(
            self.store,
            schemas,
            held,
            hooks=hooks,
            preload=preload,
            declared=declared,
            columns=columns,
            records=records,
        )
        if max_replay_bytes is None:
            #: the follower's backend
            self.copy = SharedCopyStages(backend)
        else:
            # the stages' own lanes, made as SharedCopyStages makes them, the reload lane given its bound
            lane = ApplyLane(backend)
            self.copy = SharedCopyStages(
                backend, lane=lane, reloads=ReloadLane(backend, lane, max_replay_bytes=max_replay_bytes)
            )
        #: the follower's query pool over the store, given each located table's locator column from the copy's rules
        #: (a keyed read of a table keyed without its scope finds its parts through it, ``CopyQueries.lookup``)
        self.queries = CopyQueries(
            self.store,
            workers=workers,
            locators={name: rule.locator for name, rule in held.items() if rule.locator is not None},
        )
        _OPEN.append(self)

    async def started(self) -> SharedCopy:
        """the copy's first version published (every table empty), when the store holds none (it does once made).

        :return: this copy
        :rtype: SharedCopy
        """
        await self.copy.start()
        return self

    def rows(self, table: str, columns: Sequence[str] | None = None) -> list[tuple[Any, ...]]:
        """what the current version holds of ``table``, sorted: its parts mapped and read in the test process (Arrow
        alone, no DuckDB). Blocking (IO).

        :param table: the table
        :ptype table: str
        :param columns: the columns, in order; None for every one
        :ptype columns: Sequence[str] | None
        :return: its rows
        :rtype: list[tuple[Any, ...]]
        """
        return copy_rows(self.store, table, columns)

    async def close(self) -> None:
        """close the copy's lanes and workers, the query pool, and remove the store.

        :return: nothing
        :rtype: None
        """
        if self in _OPEN:
            _OPEN.remove(self)
        await self.copy.close()
        await self.queries.close()
        await asyncio.to_thread(remove_tree, self._root, log=log, what="a test's shared copy store")


def _key_ordered_parts(rule: PartRule, rows: pa.Table) -> dict[str, pa.Table]:
    """a table's rows cut into its rule's parts (``copy_parts.parts_of_keys``), each part's rows in key order, saying
    so (``delta_files.ORDERED_METADATA``) exactly when they are, judged by the comparison the copy's writers judge
    by (``delta_files.in_key_order``). A part a Python object, never a row."""
    ordered = rows.sort_by([(column, "ascending") for column in rule.key]).combine_chunks()
    names = parts_of_keys(rule, ordered)
    parts: dict[str, pa.Table] = {}
    for name in pc.unique(names).to_pylist():
        part = ordered.filter(pc.equal(names, pa.scalar(name, pa.string()))).combine_chunks()
        metadata = {key: value for key, value in (part.schema.metadata or {}).items() if key != ORDERED_METADATA}
        if in_key_order(part, rule.key):
            metadata[ORDERED_METADATA] = json.dumps(list(rule.key)).encode()
        parts[str(name)] = part.replace_schema_metadata(metadata or None)
    return parts


def _whole_rules(keys: Mapping[str, Sequence[str]]) -> Mapping[str, PartRule]:
    """a rule for each table held as one part (``copy_parts.WHOLE_PART``) by its key: a test copy's default, so a
    table is published in key order and read by key as the copy's worker backend holds a table with no declared scope.

    :param keys: table -> its key's columns, in key order
    :ptype keys: Mapping[str, Sequence[str]]
    :return: table -> its rule
    :rtype: Mapping[str, PartRule]
    """
    return frozen((name, PartRule(name, tuple(key))) for name, key in keys.items())


def _primary_keys(cursor: Any, names: Sequence[str]) -> Mapping[str, tuple[str, ...]]:
    """each of ``names``' primary key columns in the DuckDB, in key order; a table with none left out. A fixture's
    read of the catalog, never a serving path."""
    found = cursor.execute(
        "SELECT table_name, constraint_column_names FROM duckdb_constraints() WHERE constraint_type = 'PRIMARY KEY'"
    ).fetchall()
    return frozen((str(table), tuple(columns)) for table, columns in found if table in names and columns)


def publish_in_parts(
    store: SharedArrowStore, version: str, tables: Mapping[str, Any], rules: Mapping[str, PartRule]
) -> None:
    """publish ``tables`` as ``version`` of ``store``, each table with a rule as the copy's worker backend holds it:
    cut into its rule's parts (``copy_parts.parts_of_keys``), each part's rows in key order and saying so exactly when
    they are (judged as the copy's writers judge, ``delta_files.in_key_order``), each written as a file and linked as
    the part, the rule recorded in its columns file (``shared_copy.ruled_schema``). A table without a rule is published
    as given. Blocking (IO); a fixture's publish, never a serving path.

    :param store: the store
    :ptype store: SharedArrowStore
    :param version: the version's name
    :ptype version: str
    :param tables: table -> its rows (``pyarrow.Table``), or any table the store publishes as it is
    :ptype tables: Mapping[str, Any]
    :param rules: table -> its rule; a table not named is published as given
    :ptype rules: Mapping[str, PartRule]
    :return: nothing
    :rtype: None
    """
    held = dict(tables)
    cut = {name: _key_ordered_parts(rules[name], held[name]) for name in held if name in rules}
    # each part written as a result's file, its order mark with it, and linked as the part: a part given to a
    # publish as rows is written with the table's own columns, its metadata dropped
    written = {f"{name}.{at}": rows for name, parts in cut.items() for at, rows in enumerate(parts.values())}
    segment: MappedSegment | None = None
    if written:
        slot = store.reserve(2 * sum(rows.nbytes for rows in written.values()) + (1 << 20))
        slot.write(written)
        segment = store.claim(slot)
    try:
        for name, parts in cut.items():
            files = {} if segment is None else segment.files
            linked = {part: files[f"{name}.{at}"] for at, part in enumerate(parts)}
            # the rule recorded with the columns, as the copy's writer records it: a lookup reads by it
            held[name] = Parts(schema=ruled_schema(held[name].schema.remove_metadata(), rules[name]), parts=linked)
        store.publish(version, held)
    finally:
        if segment is not None:
            segment.close()


def copy_rows(store: SharedArrowStore, table: str, columns: Sequence[str] | None = None) -> list[tuple[Any, ...]]:
    """what ``store``'s current version holds of ``table``, sorted: its file or its parts mapped and read in the test
    process (Arrow alone, no DuckDB), the version leased meanwhile. Blocking (IO); a fixture's read, never a serving
    path.

    :param store: the copy's store
    :ptype store: SharedArrowStore
    :param table: the table
    :ptype table: str
    :param columns: the columns, in order; None for every one
    :ptype columns: Sequence[str] | None
    :return: its rows
    :rtype: list[tuple[Any, ...]]
    """
    with store.lease() as version:
        whole = version_files(store.root, version.name).get(f"{table}.arrow")
        paths = [whole.path] if whole is not None else list(held_parts(store.root, version.name, table).values())
        read: list[pa.Table] = []
        for path in paths:
            with pa.memory_map(str(path), "r") as source:
                read.append(ipc.open_file(source).read_all())
    if not read:
        return []
    held = pa.concat_tables(read)
    if columns is not None:
        held = held.select(list(columns))
    return sorted(zip(*(held.column(name).to_pylist() for name in held.column_names), strict=True))


async def close_published_copies() -> None:
    """close every copy made and not yet closed.

    :return: nothing
    :rtype: None
    """
    while _OPEN:
        await _OPEN[-1].close()
