"""Unit tests for dump drivers + autodetection (argv + version logic, no database)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import patch

import pytest

from threetears.backup import drivers as drivers_module

from threetears.backup.drivers import (
    PostgresDriver,
    YugabyteDriver,
    detect_driver,
    driver_for_version,
)

_PG_VERSION = "PostgreSQL 16.3 on aarch64-apple-darwin, compiled by clang"


def _empty_stream() -> AsyncIterator[bytes]:
    """a dump stream the fake never reads; the environment is what these assert on.

    A plain function returning the async generator, not a coroutine that returns one: the
    latter has to be awaited, and forgetting to is a warning rather than a failure.
    """

    async def _gen() -> AsyncIterator[bytes]:
        return
        yield b""  # pragma: no cover -- unreachable, and what makes this a generator

    return _gen()


_YB_VERSION = "PostgreSQL 11.2-YB-2.20.1.0-b0 on x86_64-pc-linux-gnu, compiled by gcc"


def test_postgres_argv() -> None:
    driver = PostgresDriver()
    assert driver.dump_argv("postgresql://u@h/db") == [
        "pg_dump",
        "--dbname",
        "postgresql://u@h/db",
        "--format=custom",
        "--no-owner",
        "--no-privileges",
    ]
    # the archive is converted to SQL first, so the extension-comment filter can read it, and
    # psql loads that SQL; ON_ERROR_STOP keeps pg_restore's old --exit-on-error behaviour.
    assert driver.archive_to_sql_argv() == ["pg_restore", "--no-owner", "--no-privileges", "--file=-"]
    assert driver.restore_argv("postgresql://u@h/tmp") == [
        "psql",
        "--dbname",
        "postgresql://u@h/tmp",
        "--quiet",
        "--set",
        "ON_ERROR_STOP=1",
    ]


def test_yugabyte_argv() -> None:
    driver = YugabyteDriver()
    assert driver.dump_argv("postgresql://u@h/db")[0] == "ysql_dump"
    assert driver.restore_argv("postgresql://u@h/tmp")[0] == "ysqlsh"
    assert "ON_ERROR_STOP=1" in driver.restore_argv("postgresql://u@h/tmp")


@pytest.mark.parametrize("driver", [PostgresDriver(), YugabyteDriver()])
def test_dump_argv_omits_snapshot_when_none_was_exported(driver: PostgresDriver | YugabyteDriver) -> None:
    """no snapshot must mean no flag, not an empty one.

    `--snapshot=` with nothing after it is not "use the default"; the dump tool takes it as a
    snapshot id of the empty string and refuses to start.
    """
    assert not any(arg.startswith("--snapshot") for arg in driver.dump_argv("postgresql://u@h/db"))


@pytest.mark.parametrize("driver", [PostgresDriver(), YugabyteDriver()])
def test_dump_argv_joins_the_exported_snapshot(driver: PostgresDriver | YugabyteDriver) -> None:
    """the dump must read the instant the inventory counted, not one of its own.

    This is the whole fix: without the flag the tool picks its own snapshot whenever it happens
    to start, so every row written between the count and the dump lands in the bytes and not in
    the manifest -- and the dry run that compares them reports a mismatch for ordinary traffic.
    """
    argv = driver.dump_argv("postgresql://u@h/db", snapshot="0000ABCD-1-1")
    assert "--snapshot=0000ABCD-1-1" in argv


def test_yugabyte_leaves_serializable_deferrable_when_importing_a_snapshot() -> None:
    """without this every dump on Yugabyte fails, and no Postgres test can see it.

    Yugabyte's ysql_dump defaults serializable-deferrable ON where upstream pg_dump makes it
    opt-in, and Yugabyte refuses `SET TRANSACTION SNAPSHOT` in a serializable transaction:
    "cannot export/import snapshot in SERIALIZABLE Isolation Level". Confirmed against a live
    2026.1.0.0 cluster, where a valid exported id was refused until the flag was added.
    """
    argv = YugabyteDriver().dump_argv("postgresql://u@h/db", snapshot="abc-def")
    assert "--no-serializable-deferrable" in argv


def test_yugabyte_keeps_its_default_when_no_snapshot_is_imported() -> None:
    """the flag is bought for the snapshot, so it is not spent without one.

    Serializable-deferrable waits for a view free of serialization anomalies. Dropping it
    unconditionally would weaken every dump to buy something only the snapshot path needs.
    """
    argv = YugabyteDriver().dump_argv("postgresql://u@h/db")
    assert "--no-serializable-deferrable" not in argv


@pytest.mark.parametrize(
    ("version", "expected"),
    [(_PG_VERSION, "postgres"), (_YB_VERSION, "yugabyte")],
)
def test_driver_for_version(version: str, expected: str) -> None:
    assert driver_for_version(version).name == expected


# parity-with: threetears.backup.drivers._VersionSource
class _FakeConn:
    def __init__(self, version: str) -> None:
        self._version = version
        self.queries: list[str] = []

    async def fetchval(self, query: str) -> object:
        self.queries.append(query)
        return self._version


@pytest.mark.asyncio
async def test_detect_driver_postgres() -> None:
    conn = _FakeConn(_PG_VERSION)
    driver = await detect_driver(conn)
    assert driver.name == "postgres"
    assert conn.queries == ["SELECT version()"]


@pytest.mark.asyncio
async def test_detect_driver_yugabyte() -> None:
    driver = await detect_driver(_FakeConn(_YB_VERSION))
    assert driver.name == "yugabyte"


class TestTheRestoreBoundsItsCopyBatch:
    """an unbounded bulk COPY is a transaction the server refuses, not a slow one.

    Yugabyte batches COPY by ROW COUNT with no regard for row size. On a live 3 GB set whose
    LangGraph `checkpoints` rows averaged 115 KB and peaked near 196 KB, the default of 20000
    asked for a 2.3 GB transaction against a tserver inbound RPC buffer of about 365 MB. The
    server answered "Call rejected due to memory pressure", and the client saw only the
    follow-on "Predecessor request for N was not applied" against whichever table it reached --
    which is why it read as non-deterministic and named nothing useful.
    """

    def test_yugabyte_bounds_the_batch_when_given_one(self) -> None:
        options = YugabyteDriver().restore_pg_options(copy_rows_per_transaction=100)
        assert options == "-c yb_default_copy_from_rows_per_transaction=100"

    def test_yugabyte_leaves_the_server_default_alone_when_given_none(self) -> None:
        """None means "do not touch it", which is different from meaning zero."""
        assert YugabyteDriver().restore_pg_options() == ""

    def test_a_nonsense_bound_is_ignored_rather_than_sent(self) -> None:
        """0 means UNLIMITED to Yugabyte, so passing it through would restore the very bug."""
        assert YugabyteDriver().restore_pg_options(copy_rows_per_transaction=0) == ""

    def test_postgres_needs_no_such_option(self) -> None:
        """vanilla Postgres has no such GUC, and pg_restore drives its own transactions."""
        assert PostgresDriver().restore_pg_options(copy_rows_per_transaction=100) == ""


class TestTheRestoreEnvironmentIsComposedNotReplaced:
    """`feed_stdin` hands a mapping to the child as its WHOLE environment.

    So building one from the option fragment alone would drop PATH and every PG* variable the
    caller set -- including the password. This is the trap that makes the naive version fail
    only in deployment, where the environment actually carries something.
    """

    async def test_the_callers_environment_survives(self) -> None:
        captured: dict[str, Any] = {}

        async def fake_feed_stdin(argv: list[str], source: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

        driver = YugabyteDriver()
        with patch.object(drivers_module, "feed_stdin", fake_feed_stdin):
            await driver.restore(
                "postgresql://u@h/db",
                _empty_stream(),
                env={"PGPASSWORD": "secret", "PATH": "/usr/bin"},
                copy_rows_per_transaction=100,
            )

        env = captured["env"]
        assert env["PGPASSWORD"] == "secret"
        assert env["PATH"] == "/usr/bin"
        assert "yb_default_copy_from_rows_per_transaction=100" in env["PGOPTIONS"]

    async def test_an_existing_pgoptions_is_added_to_rather_than_overwritten(self) -> None:
        """PGOPTIONS is a space-separated list, and the caller's entries are not ours to drop."""
        captured: dict[str, Any] = {}

        async def fake_feed_stdin(argv: list[str], source: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

        with patch.object(drivers_module, "feed_stdin", fake_feed_stdin):
            await YugabyteDriver().restore(
                "postgresql://u@h/db",
                _empty_stream(),
                env={"PGOPTIONS": "-c statement_timeout=0"},
                copy_rows_per_transaction=100,
            )

        assert "statement_timeout=0" in captured["env"]["PGOPTIONS"]
        assert "yb_default_copy_from_rows_per_transaction=100" in captured["env"]["PGOPTIONS"]

    async def test_no_bound_leaves_the_environment_completely_untouched(self) -> None:
        """a driver that adds nothing must pass `env` through as it was, `None` included."""
        captured: dict[str, Any] = {}

        async def fake_feed_stdin(argv: list[str], source: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

        with patch.object(drivers_module, "feed_stdin", fake_feed_stdin):
            await YugabyteDriver().restore("postgresql://u@h/db", _empty_stream())

        assert captured["env"] is None


def _stream(*chunks: bytes) -> AsyncIterator[bytes]:
    """a dump stream that yields ``chunks`` exactly as given (so a line can straddle two)."""

    async def _gen() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    return _gen()


async def _fed_to_ysqlsh(*chunks: bytes) -> bytes:
    """what a Yugabyte restore of ``chunks`` actually writes to the restore tool's stdin."""
    fed = bytearray()

    async def fake_feed_stdin(argv: list[str], source: AsyncIterator[bytes], **kwargs: Any) -> None:
        async for chunk in source:
            fed.extend(chunk)

    with patch.object(drivers_module, "feed_stdin", fake_feed_stdin):
        await YugabyteDriver().restore("postgresql://u@h/db", _stream(*chunks))
    return bytes(fed)


_DUMP_WITH_EXTENSION = (
    b"CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;\n"
    b"\n"
    b"COMMENT ON EXTENSION vector IS 'vector data type and ybhnsw access method';\n"
    b"\n"
    b"CREATE TABLE public.notes (id integer, body text);\n"
    b"COMMENT ON TABLE public.notes IS 'kept';\n"
)


class TestARestoreSkipsExtensionComments:
    """Only an extension's owner may COMMENT ON it, and a restore runs as the application role.

    Under ON_ERROR_STOP that one statement failed every restore of a database holding pgvector
    ("must be owner of extension vector"). CREATE EXTENSION already sets the same comment.
    """

    async def test_the_extension_comment_is_dropped_and_everything_else_kept(self) -> None:
        fed = await _fed_to_ysqlsh(_DUMP_WITH_EXTENSION)

        assert b"COMMENT ON EXTENSION" not in fed
        assert fed == _DUMP_WITH_EXTENSION.replace(
            b"COMMENT ON EXTENSION vector IS 'vector data type and ybhnsw access method';\n", b""
        )

    async def test_a_comment_split_across_chunks_is_still_dropped(self) -> None:
        cut = _DUMP_WITH_EXTENSION.index(b"EXTENSION vector IS")
        fed = await _fed_to_ysqlsh(_DUMP_WITH_EXTENSION[:cut], _DUMP_WITH_EXTENSION[cut:])

        assert b"COMMENT ON EXTENSION" not in fed
        assert b"COMMENT ON TABLE public.notes IS 'kept';\n" in fed

    async def test_a_comment_spanning_lines_is_dropped_through_its_semicolon(self) -> None:
        dump = b"COMMENT ON EXTENSION odd IS 'line one\nline two';\nCREATE TABLE t (i int);\n"

        assert await _fed_to_ysqlsh(dump) == b"CREATE TABLE t (i int);\n"

    async def test_row_data_that_looks_like_the_statement_is_never_touched(self) -> None:
        dump = (
            b"COPY public.notes (id, body) FROM stdin;\n"
            b"COMMENT ON EXTENSION vector IS 'a row, not a statement';\n"
            b"\\.\n"
            b"COMMENT ON EXTENSION vector IS 'a statement';\n"
        )

        fed = await _fed_to_ysqlsh(dump)

        assert b"'a row, not a statement'" in fed
        assert b"'a statement'" not in fed

    async def test_a_last_line_without_a_newline_is_kept_as_is(self) -> None:
        assert await _fed_to_ysqlsh(b"SELECT 1;\nSELECT 2;") == b"SELECT 1;\nSELECT 2;"

    async def test_a_postgres_archive_is_converted_to_sql_and_filtered_the_same_way(self) -> None:
        """pg_restore's archive is binary, so it becomes SQL (pg_restore --file=-) before the filter."""
        converted: list[list[str]] = []
        fed = bytearray()

        def fake_pipe_through(argv: list[str], source: AsyncIterator[bytes], **kwargs: Any) -> AsyncIterator[bytes]:
            converted.append(argv)
            return _stream(_DUMP_WITH_EXTENSION)  # what pg_restore --file=- writes for the archive

        async def fake_feed_stdin(argv: list[str], source: AsyncIterator[bytes], **kwargs: Any) -> None:
            assert argv[0] == "psql"
            async for chunk in source:
                fed.extend(chunk)

        with (
            patch.object(drivers_module, "pipe_through", fake_pipe_through),
            patch.object(drivers_module, "feed_stdin", fake_feed_stdin),
        ):
            await PostgresDriver().restore("postgresql://u@h/db", _stream(b"PGDMP binary archive"))

        assert converted == [["pg_restore", "--no-owner", "--no-privileges", "--file=-"]]
        assert b"COMMENT ON EXTENSION" not in fed
        assert b"COMMENT ON TABLE public.notes IS 'kept';\n" in fed

    async def test_a_yugabyte_dump_is_already_sql_and_is_not_converted(self) -> None:
        with patch.object(drivers_module, "pipe_through", side_effect=AssertionError("converted")):
            assert b"CREATE TABLE" in await _fed_to_ysqlsh(_DUMP_WITH_EXTENSION)


class TestTheGlobalsDumpConnectsToTheDsnsOwnDatabase:
    """pg_dumpall ignores the database in ``--dbname`` and connects to ``postgres``, then ``template1``.

    Measured on Postgres 17.12: a backup role with LOGIN, CREATEDB and pg_read_all_data but no
    CONNECT on either got rc=1, "permission denied for database template1", and the cluster
    backup failed at its first step. With ``--database=<the dsn's database>`` the same dump gave
    rc=0. ysql_dumpall is the same fork and takes the same ``-l, --database``.
    """

    @pytest.mark.parametrize("driver", [PostgresDriver(), YugabyteDriver()])
    @pytest.mark.parametrize(
        ("dsn", "database"),
        [
            ("postgresql://backup:pw@h:5432/appdb", "appdb"),
            ("postgres://backup@h/appdb?sslmode=require", "appdb"),
            ("postgresql://backup@h1:5432,h2:5433/appdb", "appdb"),
            ("postgresql://backup@h/my%20db", "my db"),
            ("postgresql://backup@h/appdb?dbname=other", "other"),
            ("postgresql://backup@h?dbname=appdb", "appdb"),
            ("host=h port=5432 dbname=appdb user=backup", "appdb"),
            ("host=h dbname = appdb user=backup", "appdb"),
            ("host=h dbname='my db' user=backup", "my db"),
            (r"host=h dbname='it\'s' user=backup", "it's"),
            ("dbname=first host=h dbname=second", "second"),
        ],
    )
    def test_the_dsns_database_is_passed_as_database(
        self, driver: PostgresDriver | YugabyteDriver, dsn: str, database: str
    ) -> None:
        argv = driver.dump_globals_argv(dsn)

        assert argv == [
            "pg_dumpall" if isinstance(driver, PostgresDriver) else "ysql_dumpall",
            "--dbname",
            dsn,
            f"--database={database}",
            "--globals-only",
            "--no-role-passwords",
        ]

    @pytest.mark.parametrize("driver", [PostgresDriver(), YugabyteDriver()])
    @pytest.mark.parametrize(
        "dsn",
        [
            "postgresql://backup@h:5432",
            "postgresql://backup@h/",
            "postgresql://backup@h/?sslmode=require",
            "host=h port=5432 user=backup",
            "host=h dbname='' user=backup",
            # libpq would expand any of these, given as --database, as a whole connection string
            "host=h dbname=postgresql://u@h2/inner user=backup",
            "host=h dbname='postgres://u@h2/inner'",
            "host=h dbname='a=b' user=backup",
            "postgresql://backup@h/a%3Db",
            "postgresql://backup@h/?dbname=postgres%3A%2F%2Fu%40h2%2Finner",
        ],
    )
    def test_no_database_or_one_libpq_would_expand_keeps_the_old_argv(
        self, driver: PostgresDriver | YugabyteDriver, dsn: str
    ) -> None:
        argv = driver.dump_globals_argv(dsn)

        assert argv == [argv[0], "--dbname", dsn, "--globals-only", "--no-role-passwords"]
