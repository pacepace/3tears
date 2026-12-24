"""No dump or restore tool is started with a password on its command line.

A child's command line is readable by every process on the host (``ps``, ``/proc/<pid>/cmdline``)
for as long as it runs, so each child here reads its own ``/proc/self/cmdline`` -- what any other
process would read -- and its ``PGPASSWORD``, and the test asserts the password is in the second and
nowhere in the first.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from threetears.backup.conninfo import dsn_database, without_password
from threetears.backup.drivers import PostgresDriver, YugabyteDriver
from threetears.backup.process import feed_stdin, stream_stdout

#: a stand-in tool: what any process on the host reads of its command line, and the password libpq gets
_SEEN = (
    "import json, os, sys\n"
    "line = open('/proc/self/cmdline', 'rb').read().decode().split(chr(0))\n"
    "sys.stdout.write(json.dumps({'cmdline': line, 'pgpassword': os.environ.get('PGPASSWORD'),"
    " 'path': os.environ.get('PATH')}))\n"
)
_SECRET = "s3cr3t pass/@:'\\word"


async def _collect(stream: AsyncIterator[bytes]) -> bytes:
    buf = bytearray()
    async for part in stream:
        buf += part
    return bytes(buf)


async def _seen(args: list[str], env: dict[str, str] | None = None) -> dict[str, object]:
    """What the stand-in tool, started with ``args`` after its program, saw."""
    out = await _collect(stream_stdout([sys.executable, "-c", _SEEN, *args], env=env))
    seen: dict[str, object] = json.loads(out)
    return seen


def _uri_password(password: str) -> str:
    return "".join(char if char.isalnum() else f"%{ord(char):02X}" for char in password)


@pytest.mark.parametrize(
    ("dsn", "kept"),
    [
        (f"postgresql://backup:{_uri_password(_SECRET)}@db.local:5433/app", "postgresql://backup@db.local:5433/app"),
        (
            f"postgres://backup@h1,h2/app?sslmode=require&password={_uri_password(_SECRET)}&options=-c%20a%3Db",
            "postgres://backup@h1,h2/app?sslmode=require&options=-c%20a%3Db",
        ),
        (
            f"postgresql://backup:old@h/app?password={_uri_password(_SECRET)}",
            "postgresql://backup@h/app",
        ),
        (
            "host=h port=5433 user=backup password='s3cr3t pass/@:\\'\\\\word' dbname=app",
            "host='h' port='5433' user='backup' dbname='app'",
        ),
    ],
)
def test_without_password_takes_out_only_the_password(dsn: str, kept: str) -> None:
    """Flips if a connection string keeps its password, loses any other part, or the password reads back
    other than written (percent-decoded in a URI, unescaped in key=value; a URI query's wins, as libpq's)."""
    assert without_password(dsn) == (kept, _SECRET)


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://backup@h/app",
        "postgresql://h/app?sslmode=require",
        "host=h user=backup dbname=app",
        "host=h password='unterminated",
        "not a conninfo",
    ],
)
def test_without_password_leaves_a_string_naming_none_as_given(dsn: str) -> None:
    """Flips if a connection string naming no password, or one libpq cannot read whole, is rewritten."""
    assert without_password(dsn) == (dsn, None)


@pytest.mark.parametrize(
    ("dsn", "kept", "password"),
    [
        # libpq ends the user info at the first "@" before any "/": "?", "#", "[" and "]" are the password's
        ("postgresql://u:pa?ss@h/db", "postgresql://u@h/db", "pa?ss"),
        ("postgresql://u:p#w@h/db", "postgresql://u@h/db", "p#w"),
        ("postgresql://u:p[w@h/db", "postgresql://u@h/db", "p[w"),
        ("postgresql://u:p]w@h:5433/db?sslmode=require", "postgresql://u@h:5433/db?sslmode=require", "p]w"),
        ("postgresql://u:pw@[::1],[::2]/db", "postgresql://u@[::1],[::2]/db", "pw"),
        ("postgresql://u:pw@[fe80::1%25eth0]:5432/db", "postgresql://u@[fe80::1%25eth0]:5432/db", "pw"),
        ("postgres://u:pw@h/db#frag", "postgres://u@h/db#frag", "pw"),
        # a bracket opens an IPv6 address only as a host's first character
        ("postgresql://h[x/db?password=pw", "postgresql://h[x/db", "pw"),
        ("postgresql://u@h1,[::1]:5433,h[x/db?password=pw", "postgresql://u@h1,[::1]:5433,h[x/db", "pw"),
    ],
)
def test_without_password_splits_a_uri_as_libpq_does(dsn: str, kept: str, password: str) -> None:
    """Flips if a URI is cut by the general URL grammar, not libpq's: a password holding "?" or "#" left on the
    command line, or one holding a bracket, or an IPv6 host list, raising instead of read."""
    assert without_password(dsn) == (kept, password)


@pytest.mark.parametrize(
    ("dsn", "database"),
    [
        ("postgresql://u:pa?ss@h/app", "app"),
        ("postgresql://u:p[w@h/app?dbname=other", "other"),
        ("postgresql://u@[::1],[::2]/app", "app"),
        ("postgresql://h[x/app?sslmode=require", "app"),
        ("postgresql://u@h/my%20db", "my db"),
        ("postgresql://u@h/a+b", "a+b"),
        ("postgresql://u@h/?dbname=postgres%3A%2F%2Fu%40h2", "postgres://u@h2"),
        ("postgresql://u@h", None),
    ],
)
def test_the_database_a_uri_names_is_read_as_libpq_reads_it(dsn: str, database: str | None) -> None:
    """Flips if the globals dump's database is read by the general URL grammar: a password holding "?" or a
    bracket, or an IPv6 host list, misread or raising, or "+" read as a space, which libpq never does."""
    assert dsn_database(dsn) == database


@pytest.mark.parametrize(
    ("dsn", "kept"),
    [
        # an empty user-info password libpq skips, and then reads PGPASSWORD: left as given
        ("postgresql://u:@h/db", "postgresql://u:@h/db"),
        # an empty parameter libpq applies last, as set: kept, and the user info's password taken out
        ("postgresql://u:secret@h/db?password=", "postgresql://u@h/db?password="),
        ("host=h password=secret password='' dbname=db", "host='h' password='' dbname='db'"),
    ],
)
def test_an_empty_password_hands_the_tool_nothing_and_leaves_no_password_behind(dsn: str, kept: str) -> None:
    """Flips if an empty password is handed to the tool as PGPASSWORD (over the caller's), or one it overrides
    is left on the command line."""
    assert without_password(dsn) == (kept, None)


@pytest.mark.asyncio
async def test_a_tool_whose_uri_password_holds_a_bracket_starts_with_it_as_pgpassword() -> None:
    """Flips if starting a tool whose DSN's password holds a bracket raises (the URL grammar's ``Invalid IPv6
    URL``) or leaves it on the command line."""
    seen = await _seen(["--dbname", "postgresql://backup:p[w?x#y@h/app"])
    assert "p[w" not in " ".join(seen["cmdline"])  # type: ignore[arg-type]
    assert seen["pgpassword"] == "p[w?x#y"


@pytest.mark.asyncio
async def test_an_empty_password_keeps_the_callers_pgpassword() -> None:
    """Flips if a DSN's empty user-info password replaces the caller's PGPASSWORD with an empty one."""
    env = {"PATH": os.environ["PATH"], "PGPASSWORD": "from-the-caller"}
    seen = await _seen(["--dbname", "postgresql://backup:@h/app"], env=env)
    assert seen["pgpassword"] == "from-the-caller"


def test_a_rewritten_conninfo_reads_back_as_the_same_pairs() -> None:
    """Flips if writing a key=value string again changes a value libpq would read: read back, the rewritten
    string names the same database, and written again with a password it comes back the same."""
    dsn = r"host=h user='a b' application_name='it\'s' dbname=x\\y password=p"
    rewritten, password = without_password(dsn)
    assert password == "p"
    assert rewritten == r"host='h' user='a b' application_name='it\'s' dbname='x\\y'"
    assert dsn_database(rewritten) == dsn_database(dsn) == "x\\y"
    assert without_password(f"{rewritten} password=q") == (rewritten, "q")


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["separate", "joined"])
async def test_a_started_tool_reads_its_password_from_pgpassword_never_its_command_line(form: str) -> None:
    """Flips if a tool is started with the connection string's password on its command line, or without it
    as PGPASSWORD, for either way of writing ``--dbname``."""
    dsn = f"postgresql://backup:{_uri_password(_SECRET)}@db.local/app"
    args = ["--dbname", dsn] if form == "separate" else [f"--dbname={dsn}"]
    seen = await _seen(args)
    line = " ".join(seen["cmdline"])  # type: ignore[arg-type]
    assert _SECRET not in line and _uri_password(_SECRET) not in line
    assert "postgresql://backup@db.local/app" in line
    assert seen["pgpassword"] == _SECRET


@pytest.mark.asyncio
async def test_the_connection_strings_password_wins_over_the_callers_pgpassword_and_the_rest_is_kept() -> None:
    """Flips if the caller's environment loses a variable, or its PGPASSWORD wins over the connection
    string's: libpq used the connection string's before, so the tool must still get that one."""
    env = {"PATH": os.environ["PATH"], "PGPASSWORD": "stale"}
    seen = await _seen(["--dbname", f"postgresql://backup:{_uri_password(_SECRET)}@h/app"], env=env)
    assert seen["pgpassword"] == _SECRET
    assert seen["path"] == os.environ["PATH"]


@pytest.mark.asyncio
async def test_a_tool_handed_no_password_keeps_the_callers_environment() -> None:
    """Flips if a connection string naming no password changes what the tool's PGPASSWORD is."""
    env = {"PATH": os.environ["PATH"], "PGPASSWORD": "from-the-caller"}
    seen = await _seen(["--dbname", "postgresql://backup@h/app"], env=env)
    assert seen["pgpassword"] == "from-the-caller"


@pytest.mark.asyncio
async def test_a_restore_tool_fed_on_stdin_has_no_password_on_its_command_line(tmp_path: Path) -> None:
    """Flips if the restore side (feed_stdin) starts its tool with the password on its command line."""
    record = str(tmp_path / "seen.json")
    script = _SEEN.replace("sys.stdout.write(", f"open({record!r}, 'w').write(") + "sys.stdin.read()\n"

    async def nothing() -> AsyncIterator[bytes]:
        yield b"SELECT 1;\n"

    await feed_stdin(
        [sys.executable, "-c", script, "--dbname", f"postgresql://backup:{_uri_password(_SECRET)}@h/app"], nothing()
    )
    with open(record) as handle:
        seen = json.load(handle)
    assert _uri_password(_SECRET) not in " ".join(seen["cmdline"])
    assert seen["pgpassword"] == _SECRET


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", [PostgresDriver(), YugabyteDriver()], ids=lambda driver: driver.name)
@pytest.mark.parametrize("build", ["dump", "restore", "globals", "sql"])
async def test_every_drivers_command_is_started_without_its_password(driver: object, build: str) -> None:
    """Flips if any driver's dump, restore, globals dump or SQL replay command, started as the drivers start
    it, carries the connection string's password on its command line."""
    dsn = f"postgresql://backup:{_uri_password(_SECRET)}@db.local/app"
    argv = {
        "dump": lambda: driver.dump_argv(dsn, snapshot="00000003-1"),  # type: ignore[attr-defined]
        "restore": lambda: driver.restore_argv(dsn),  # type: ignore[attr-defined]
        "globals": lambda: driver.dump_globals_argv(dsn),  # type: ignore[attr-defined]
        "sql": lambda: driver.restore_sql_argv(dsn),  # type: ignore[attr-defined]
    }[build]()
    assert any(_uri_password(_SECRET) in arg for arg in argv), "the builder no longer names the password"
    seen = await _seen(argv[1:])
    assert _uri_password(_SECRET) not in " ".join(seen["cmdline"])  # type: ignore[arg-type]
    assert seen["pgpassword"] == _SECRET
