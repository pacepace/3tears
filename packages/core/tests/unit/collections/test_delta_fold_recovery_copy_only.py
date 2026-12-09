"""A lost epoch log's recovery (decision 28) over leftover delta files that drop a prefix from the copy only.

A copy-only clear (``TableDelta.copy_clears``, the file's ``threetears.delta.copy_only_prefixes``) drops rows from every
copy and the fold while L3 keeps them, and applies AFTER the file's rows. Recovery reads the leftover files' keys and
prefixes back from L3; it must treat a copy-only prefix as the file treats it, and as ``DeltaRecreator`` rebuilding a
lost file does: the prefix cleared, nothing read from L3 under it, a key under it read by key only when a later file
wrote it again. L3 is a DuckDB that records every statement, its parameters and the rows it answered.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
duckdb = pytest.importorskip("duckdb")

from threetears.core.collections.delta_files import (  # noqa: E402
    TableDelta,
    read_volume_file,
    versioned_write_id,
    write_delta_file,
)
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.delta_keep import DeltaKeepRule  # noqa: E402
from threetears.core.collections.epoch_change import (  # noqa: E402
    OWED_KEYS,
    EpochChange,
    EpochWalk,
    walk_by_count,
)
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.collections.volume_fulls import FullTable, current_full_manifest, publish_full_manifest  # noqa: E402
from threetears.core.exceptions import GenerationUnavailableError  # noqa: E402
from threetears.core.keyed import ThreadedDuckDB  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.delta_copies import NO_COPIES  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

_SCOPE = ("state", "state:")
_COLUMNS = ("state", "race", "run", "geo_id", "votes")
_KEY = ("state", "race", "run", "geo_id")
#: the older run the leftover file drops from the copy only; L3 keeps its rows
_DROP = {"state": "TX", "race": "pres", "run": 1}


class _NewestRun(DeltaKeepRule):
    """each race's newest run only: the keep rule drops the older run again after the fold merges."""

    @classmethod
    def keep(cls, rows: Any) -> Any:
        newest: dict[tuple[Any, Any], int] = {}
        triples = list(
            zip(rows.column("state").to_pylist(), rows.column("race").to_pylist(), rows.column("run").to_pylist())
        )
        for state, race, run in triples:
            newest[(state, race)] = max(run, newest.get((state, race), run))
        return rows.filter(pa.array([newest[(state, race)] == run for state, race, run in triples], pa.bool_()))


def _schema(keep: type[DeltaKeepRule] | None) -> TableSchema:
    return TableSchema(
        name="proj",
        primary_key=_KEY,
        columns=[
            Column("state", STRING_TYPE),
            Column("race", STRING_TYPE),
            Column("run", BIGINT_TYPE),
            Column("geo_id", BIGINT_TYPE),
            Column("votes", BIGINT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
        delta_keep=keep,
    )


def _rows(state: str, race: str, run: int, geo_ids: range, votes: int) -> list[dict[str, Any]]:
    return [{"state": state, "race": race, "run": run, "geo_id": g, "votes": votes} for g in geo_ids]


class _L3(ThreadedDuckDB):
    """L3 as a DuckDB, keeping every statement, its parameters and the rows it answered."""

    def __init__(self, rows: Sequence[Mapping[str, Any]]) -> None:
        conn = duckdb.connect()
        conn.execute(
            "CREATE TABLE proj (state VARCHAR, race VARCHAR, run BIGINT, geo_id BIGINT, votes BIGINT, "
            "PRIMARY KEY (state, race, run, geo_id))"
        )
        held = pa.Table.from_pylist(
            [{column: row[column] for column in _COLUMNS} for row in rows],
            schema=pa.schema(
                [
                    ("state", pa.string()),
                    ("race", pa.string()),
                    ("run", pa.int64()),
                    ("geo_id", pa.int64()),
                    ("votes", pa.int64()),
                ]
            ),
        )
        conn.register("held", held)
        conn.execute("INSERT INTO proj SELECT * FROM held")
        conn.unregister("held")
        super().__init__(conn)
        self.statements: list[tuple[str, tuple[Any, ...], list[dict[str, Any]]]] = []

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        rows = await super().fetch(query, *params)
        self.statements.append((query, params, [dict(row) for row in rows]))
        return rows

    async def fetch_arrow(
        self, query: str, /, *params: Any, types: Mapping[str, Any] | None, size: int | None = None
    ) -> Any:
        rows = await super().fetch_arrow(query, *params, types=types, size=size)
        self.statements.append((query, params, rows.to_pylist()))
        return rows

    def answered(self) -> list[tuple[Any, ...]]:
        """every key L3 answered a row of, over every statement."""
        return sorted(tuple(row[column] for column in _KEY) for _, _, rows in self.statements for row in rows)


class _Generations:
    def __init__(self, tokens: Mapping[str, str]) -> None:
        self.tokens = dict(tokens)

    async def current(self, table_name: str) -> str:
        token = self.tokens.get(table_name)
        if token is None:
            raise GenerationUnavailableError(f"no write generation exists yet for {table_name!r}")
        return token

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("a recovery advances nothing")


class _NoLog:
    """the epoch log lost: no record of any commit."""

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test recovery copy-only")
    try:
        yield made
    finally:
        await made.close()


def _save(
    root: Path,
    schema: TableSchema,
    name: str,
    version: int,
    rows: Sequence[Mapping[str, Any]],
    *,
    clears: Sequence[Mapping[str, Any]] = (),
    drops: Sequence[Mapping[str, Any]] = (),
) -> str:
    """a commit's delta file: its clears before its rows, its copy-only drops after them."""
    delta = TableDelta(name=schema.name, types=rail_arrow_types(schema.columns), key=_KEY)
    if clears:
        delta.clears(list(clears))
    delta.rows(list(rows), ["votes"])
    if drops:
        delta.copy_clears(list(drops))
    return write_delta_file(root, delta, versioned_write_id(version, name))


async def _baseline(root: Path, schema: TableSchema, workers: ProcessWorkers, rows: list[dict[str, Any]]) -> None:
    """a full whose TX part holds the older run, folded by a writer told of its one commit."""
    publish_full_manifest(root, term=1, tables={schema.name: FullTable(version="inc:0")})
    folds = DeltaFolds(
        root, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    file = _save(root, schema, "w0001", 5, rows)
    folds.committed({schema.name: file}, {schema.name: "inc:1"}, version=5, in_flight_from=None)
    await folds.wait()
    await folds.close()


async def _recovered(root: Path, schema: TableSchema, workers: ProcessWorkers, l3: _L3, token: str) -> list[Any]:
    """a writer restarting with its epoch log lost: the leftover files recovered from L3; the full's every row."""
    folds = DeltaFolds(
        root, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    assert await folds.start(l3, _Generations({schema.name: token}), changes=_NoLog(), version=8) == (schema.name,)
    await folds.wait()
    await folds.close()
    manifest = current_full_manifest(root)
    assert manifest is not None
    held: list[Any] = []
    for part in manifest.tables[schema.name].parts:
        rows = read_volume_file(root / part.whole_file)
        if "_3tears_deleted" in rows.column_names:
            rows = rows.filter(pc.invert(rows.column("_3tears_deleted")))
        held.extend(tuple(row[column] for column in _COLUMNS) for row in rows.select(list(_COLUMNS)).to_pylist())
    return sorted(held)


def _under_drop(keys: Sequence[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    return [key for key in keys if key[:3] == ("TX", "pres", 1)]


def _as_tuples(rows: Sequence[Mapping[str, Any]]) -> list[tuple[Any, ...]]:
    return sorted(tuple(row[column] for column in _COLUMNS) for row in rows)


@pytest.mark.parametrize("keep", [None, _NewestRun], ids=["no_keep_rule", "keep_rule"])
async def test_a_recovery_of_a_leftover_file_dropping_a_run_from_the_copy_only_reads_nothing_under_it(
    tmp_path: Path, workers: ProcessWorkers, keep: type[DeltaKeepRule] | None
) -> None:
    """Flips if a lost log's recovery reads L3 under a leftover file's copy-only prefix (L3 still holds every row
    there) or puts its rows back into the fold's part. The leftover file writes the newer run of a group and drops the
    older from the copy only; L3 keeps both. The part ends with the newer run alone, and no statement answers a row of
    the older run, with a keep rule (which drops the older run again after the merge) and without one."""
    schema = _schema(keep)
    older = _rows("TX", "pres", 1, range(3), 10)
    newer = _rows("TX", "pres", 2, range(3), 20)
    other = _rows("GA", "sen", 1, range(2), 5)
    await _baseline(tmp_path, schema, workers, older + other)
    _save(tmp_path, schema, "w0002", 6, newer, drops=[_DROP])
    l3 = _L3(older + newer + other)

    held = await _recovered(tmp_path, schema, workers, l3, "inc:2")

    assert _under_drop(l3.answered()) == [], f"L3 read under the copy-only prefix: {l3.statements}"
    assert held == _as_tuples(newer + other), "the older run dropped from the part, the newer and GA kept"


async def test_a_recovery_reads_by_key_a_key_under_a_copy_only_prefix_that_a_later_file_wrote_again(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a key under an earlier leftover file's copy-only prefix that a later leftover file (a higher write
    version, decision 53) wrote again is left out of the part, or if any other row under the prefix is read from L3.
    The rewritten key is read by key; the rest of the older run stays dropped."""
    schema = _schema(None)
    older = _rows("TX", "pres", 1, range(3), 10)
    newer = _rows("TX", "pres", 2, range(3), 20)
    again = _rows("TX", "pres", 1, range(1), 99)
    await _baseline(tmp_path, schema, workers, older)
    _save(tmp_path, schema, "w0002", 6, newer, drops=[_DROP])
    _save(tmp_path, schema, "w0003", 7, again)
    l3 = _L3(again + older[1:] + newer)

    held = await _recovered(tmp_path, schema, workers, l3, "inc:3")

    assert _under_drop(l3.answered()) == [("TX", "pres", 1, 0)], f"only the key written again: {l3.statements}"
    assert held == _as_tuples(again + newer), "the key written again kept, the rest of the older run dropped"


async def test_a_recovery_of_a_load_replacing_a_race_and_dropping_its_older_run_keeps_the_newer_run_alone(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if a leftover file that clears a race (a load's replace, read from L3 by its prefix) and drops the race's
    older run from the copy only after its rows recovers with the older run in the part: the race's prefix read
    answers the older run's rows too (the prefix is wider than the drop, read as ``DeltaRecreator`` reads it), and the
    drop must take them out again."""
    schema = _schema(None)
    older = _rows("TX", "pres", 1, range(3), 10)
    newer = _rows("TX", "pres", 2, range(3), 20)
    await _baseline(tmp_path, schema, workers, older)
    _save(tmp_path, schema, "w0002", 6, older + newer, clears=[{"state": "TX", "race": "pres"}], drops=[_DROP])
    l3 = _L3(older + newer)

    held = await _recovered(tmp_path, schema, workers, l3, "inc:2")

    assert held == _as_tuples(newer), "the newer run alone"


def test_an_owed_file_s_record_names_no_copy_only_prefix() -> None:
    """Flips if a record may name a file its table's owner owes (``EpochChange.delta_file_owed``) beside copy-only
    prefixes: the writer's ``_confirm_owed`` hands such a record to the confirmer, which reads no copy prefix of it. A
    copy prefix is the clear of the commit's own file, so a record whose file is owed (unconfirmed) is refused one."""

    def owed(copy_prefixes: list[dict[str, str]] | None = None) -> EpochChange:
        return EpochChange(
            table="proj",
            token="inc:2",
            whole_table=True,
            prefixes=[{"state": "TX"}],
            delta_file="proj/v6-owed.arrow",
            delta_file_unconfirmed=True,
            delta_file_owed=OWED_KEYS,
            delta_file_keys_only=True,
            copy_prefixes=copy_prefixes,
        )

    assert owed().delta_file_owed == OWED_KEYS, "the owed record alone is valid"
    with pytest.raises(ValueError, match="copy prefixes only beside its own delta file"):
        owed([{"state": "TX", "race": "pres"}])
