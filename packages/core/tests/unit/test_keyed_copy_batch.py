"""copy_keyed_batch: the rows a KeyBatch names as COPY CSV, read_keyed's statements each run as a COPY; a key column
arriving as Arrow bound as ONE text a statement, never a Python object a key."""

from __future__ import annotations

import re
import tracemalloc
import uuid
from collections.abc import Sequence
from typing import Any

import asyncpg
import pyarrow as pa
import pytest

from threetears.core.keyed import Dialect, Fragment, KeyBatch, Selected, copy_keyed_batch, read_keyed
from threetears.core.keyed import rows as keyed_rows

#: an Arrow key column's split text, as the Arrow binder writes it (``binding._split_text``), and the bound list a
#: plain column's texts take in its place on a connection that binds no typed array natively
_SPLIT = re.compile(r"string_to_array\(\$(\d+)::text, chr\((\d+)\)\)")


class _Pool:
    """an asyncpg pool's copy_from_query (and fetch, for read_keyed's statements beside), on the engine it names,
    keeping what it was asked and answering one CSV line a statement."""

    def __init__(self, dialect: Dialect, native: bool = True) -> None:
        self.sql_dialect = dialect
        self.binds_native_arrays = native
        self.copied: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.fetched: list[tuple[str, tuple[Any, ...]]] = []

    async def copy_from_query(self, query: str, *args: Any, output: Any, **options: Any) -> str:
        self.copied.append((query, args, options))
        await output(f"{len(self.copied)},x\n".encode())
        return "COPY 1"

    async def fetch(self, query: str, *args: Any) -> list[Any]:
        self.fetched.append((query, args))
        return []


def _as_plain_texts(sql: str, params: Sequence[Any]) -> tuple[str, tuple[Any, ...]]:
    """an Arrow statement spelled as the plain-list one: each split text's placeholder as a bound text list, and its
    bind the texts it splits back into."""
    delimiters = {int(place): chr(int(code)) for place, code in _SPLIT.findall(sql)}
    spelled = _SPLIT.sub(lambda match: f"${match.group(1)}::text[]", sql)
    binds = tuple(
        param.split(delimiters[place]) if place in delimiters else param for place, param in enumerate(params, 1)
    )
    return spelled, binds


_IDS = [uuid.UUID(int=n * 7919 + 1) for n in range(7)]

#: per key type: the Arrow columns, the same keys as Python values, and the casts (a repeat in each)
_CASES: dict[str, tuple[list[Any], list[list[Any]], tuple[str, ...], tuple[str, ...]]] = {
    "uuid": ([pa.array([*_IDS, _IDS[2]], pa.uuid())], [[*_IDS, _IDS[2]]], ("id",), ("uuid",)),
    "text": ([pa.array(["a", "b,c", "d", "a"])], [["a", "b,c", "d", "a"]], ("name",), ("text",)),
    "int": ([pa.array([5, 1, 9, 5], pa.int64())], [[5, 1, 9, 5]], ("n",), ("bigint",)),
    # scattered keys: their columns' cross product names far more rows than they, so no bound beside them
    "composite": (
        [pa.array([f"s{i}" for i in range(6)] + ["s0"]), pa.array([*range(6), 0], pa.int64())],
        [[f"s{i}" for i in range(6)] + ["s0"], [*range(6), 0]],
        ("state", "id"),
        ("text", "bigint"),
    ),
}


async def _copied(pool: _Pool, keys: KeyBatch, batch: int | None = None) -> list[tuple[str, tuple[Any, ...]]]:
    await copy_keyed_batch(
        pool,
        "t",
        keys=keys,
        columns=["v", Selected("t.date_updated::text", "date_updated")],
        by={"tenant": "c1"},
        where=[Fragment('t."status" = $1', ("active",))],
        force_quote=["v"],
        batch=batch,
    )
    return [(sql, args) for sql, args, _ in pool.copied]


class TestArrowKeysBindAsThePlainKeysDo:
    @pytest.mark.parametrize("dialect", [Dialect.POSTGRES, Dialect.YUGABYTE], ids=["postgres", "yugabyte"])
    @pytest.mark.parametrize("case", sorted(_CASES))
    async def test_the_statements_name_the_same_keys_as_python_values_name(self, case: str, dialect: Dialect) -> None:
        """Flips if Arrow keys are sent other statements, pins, filters or keys (their split text read back) than
        the same keys as Python values (bound as a text list), per key type and on both engines; if a repeat is
        named twice; or if the Arrow binds change with how the connection binds arrays (they are one text each)."""
        arrow, plain, columns, casts = _CASES[case]
        as_arrow = await _copied(_Pool(dialect), KeyBatch(columns, arrow, casts))
        as_rail = await _copied(_Pool(dialect, native=False), KeyBatch(columns, arrow, casts))
        as_python = await _copied(_Pool(dialect, native=False), KeyBatch(columns, plain, casts))
        assert as_arrow == as_rail
        assert len(as_arrow) == len(as_python) == 1
        ((sql, params),) = as_arrow
        assert all(isinstance(param, str) for param in params[: len(columns)]), params
        ((plain_sql, plain_params),) = as_python
        spelled_sql, spelled = _as_plain_texts(sql, params)
        assert (spelled_sql, spelled) == (plain_sql, tuple(plain_params)), (sql, plain_sql)
        # the keys each column binds, distinct, in the order first named, then the pin and the filter
        distinct = list(dict.fromkeys(zip(*plain, strict=True)))
        for index in range(len(columns)):
            assert spelled[index] == [str(key[index]) for key in distinct]
        assert spelled[len(columns) :] == ("c1", "active")

    async def test_the_statements_are_read_keyed_s(self) -> None:
        """Flips if the keyed COPY sends other statements than read_keyed sends for the same Arrow keys, pins and
        filters, or other options than CSV with its quoted columns."""
        keys = KeyBatch(("id",), [pa.array(_IDS, pa.uuid())], ("uuid",))
        pool = _Pool(Dialect.POSTGRES)
        copied = await _copied(pool, keys, batch=3)
        await read_keyed(
            pool,
            "t",
            keys=keys,
            columns=["v", Selected("t.date_updated::text", "date_updated")],
            by={"tenant": "c1"},
            where=[Fragment('t."status" = $1', ("active",))],
            batch=3,
        )
        assert copied == pool.fetched and len(copied) == 3
        assert {repr(options) for _, _, options in pool.copied} == {repr({"format": "csv", "force_quote": ["v"]})}
        assert copied[0][0] == (
            'SELECT t."v", t.date_updated::text AS "date_updated" FROM "t" AS t '
            'WHERE t."id" = ANY(string_to_array($1::text, chr(44))::uuid[]) AND t."tenant" = $2 AND (t."status" = $3)'
        )


class TestChunks:
    @pytest.mark.parametrize(("count", "statements"), [(0, 0), (1, 1), (3, 1), (4, 2)])
    async def test_each_chunk_is_one_statement_and_the_texts_join_in_order(self, count: int, statements: int) -> None:
        """Flips if no keys send a statement, a chunk of exactly ``batch`` keys is cut in two, a chunk past it is not,
        a key is lost or named twice across chunks, or the statements' texts are not joined in the order sent."""
        pool = _Pool(Dialect.POSTGRES)
        ids = _IDS[:count]
        text = await copy_keyed_batch(
            pool, "t", keys=KeyBatch(("id",), [pa.array(ids, pa.uuid())], ("uuid",)), columns=["v"], batch=3
        )
        assert len(pool.copied) == statements
        assert text == b"".join(f"{n},x\n".encode() for n in range(1, statements + 1))
        named = [key for _, args, _ in pool.copied for key in str(args[0]).split(",")]
        assert named == [str(key) for key in ids]

    async def test_a_batch_under_one_is_refused(self) -> None:
        """Flips if a batch of no keys a statement is taken (it would never end, or send nothing)."""
        with pytest.raises(ValueError, match="at least one key"):
            await copy_keyed_batch(
                _Pool(Dialect.POSTGRES), "t", keys=KeyBatch(("id",), [pa.array(["a"])]), columns=["v"], batch=0
            )


class _RestartingPool(_Pool):
    """the pool above, whose second statement streams a line and then meets YugabyteDB's "Restart read required"
    (40001) midway, once."""

    def __init__(self) -> None:
        super().__init__(Dialect.POSTGRES)
        self.restarted = False

    async def copy_from_query(self, query: str, *args: Any, output: Any, **options: Any) -> str:
        if len(self.copied) == 1 and not self.restarted:
            self.restarted = True
            await output(b"half,x\n")
            raise asyncpg.SerializationError("Restart read required")
        return await super().copy_from_query(query, *args, output=output, **options)


class TestRestartRead:
    async def test_a_restart_read_midway_re_runs_that_statement_and_hands_on_none_of_the_failed_run(self) -> None:
        """Flips if a 40001 on one statement's COPY reaches the caller (no re-run), if the failed run's streamed text
        is kept, or if the statements already read are read again: only the statement that failed runs again."""
        pool = _RestartingPool()
        text = await copy_keyed_batch(
            pool, "t", keys=KeyBatch(("id",), [pa.array(_IDS[:6], pa.uuid())], ("uuid",)), columns=["v"], batch=3
        )
        assert pool.restarted
        assert text == b"1,x\n2,x\n"
        named = [key for _, args, _ in pool.copied for key in str(args[0]).split(",")]
        assert named == [str(key) for key in _IDS[:6]]


#: the keys the no-Python-object test binds: under the binder's worker bound (10,000 keys), so their distinct keys are
#: found on this process
_BOUND_KEYS = 9_000


@pytest.fixture(params=["uuid", "composite"])
def keys_and_teeth(request: pytest.FixtureRequest) -> tuple[KeyBatch, int, int]:
    """a batch of :data:`_BOUND_KEYS` keys, the columns a statement binds as texts, and what the same keys allocate as
    one Python value each (what a list bind makes): the bound's teeth.

    Measured here, in a sync fixture off the event loop: holding every key as a Python object under tracemalloc is the
    test's own CPU, no part of the binding it judges, and on the loop it held one turn 0.40 s of 0.45 s on a busy pool
    runner (brooks-5950x, 2026-12-03), past the loop-stall limit.

    :return: the keys, how many key columns a statement binds, and the bytes the keys take as Python values
    :rtype: tuple[KeyBatch, int, int]
    """
    if request.param == "uuid":
        keys = KeyBatch(("id",), [pa.array([uuid.UUID(int=n) for n in range(_BOUND_KEYS)], pa.uuid())], ("uuid",))
    else:
        keys = KeyBatch(
            ("state", "id"),
            [pa.array([f"s{n % 50}" for n in range(_BOUND_KEYS)]), pa.array(range(_BOUND_KEYS), pa.int64())],
            ("text", "bigint"),
        )
    tracemalloc.start()
    try:
        held = [column.to_pylist() for column in keys.keys]
        _, per_key = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(held[0]) == _BOUND_KEYS
    return keys, len(keys.columns), per_key


class TestNoKeyIsAPythonObject:
    async def test_binding_allocates_the_texts_alone(self, keys_and_teeth: tuple[KeyBatch, int, int]) -> None:
        """Flips if the keyed COPY makes a Python object a key on the way in (a key's tuple, a value's text, a list of
        them): what it allocates is bounded by the texts it binds, where one Python value a key is over that bound.
        Under the binder's worker bound (10,000 keys), so the distinct keys are found here, on this process; UUIDs and
        a composite key, every statement rendered and sent. The method of test_keyed_binding's
        TestNoKeyIsAPythonObjectOnTheWayIn."""
        keys, width, per_key = keys_and_teeth
        await copy_keyed_batch(_Pool(Dialect.POSTGRES), "t", keys=keys, columns=["v"], batch=1_000)  # warm
        pool = _Pool(Dialect.POSTGRES)
        tracemalloc.start()
        try:
            await copy_keyed_batch(pool, "t", keys=keys, columns=["v"], batch=1_000)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        binds = [param for _, params, _ in pool.copied for param in params[:width]]
        assert len(pool.copied) == 9 and all(isinstance(bind, str) for bind in binds)
        text_bytes = sum(len(bind.encode()) for bind in binds)
        bound = 1.25 * text_bytes + 256 * 1024
        assert peak <= bound, f"{width} column(s): {peak} bytes allocated binding {text_bytes} of texts"
        # the bound's teeth: the same keys as one Python value each (what a list bind makes) are over it
        assert per_key > bound


class TestRefusals:
    async def test_a_versioned_table_read_live_is_refused_and_read_as_stored_is_not(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flips if a versioned table's live rows are copied as stored (every version, its gone markers), or a read
        as stored (with_gone) is refused."""
        monkeypatch.setattr(keyed_rows, "newest_of", lambda conn, table: object())
        keys = KeyBatch(("id",), [pa.array(["a"])])
        with pytest.raises(ValueError, match="is versioned"):
            await copy_keyed_batch(_Pool(Dialect.POSTGRES), "t", keys=keys, columns=["v"])
        pool = _Pool(Dialect.POSTGRES)
        assert await copy_keyed_batch(pool, "t", keys=keys, columns=["v"], with_gone=True) == b"1,x\n"
