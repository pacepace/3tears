"""Unit tests for the subprocess plumbing — proven with sh/printf/cat, no database.

These exercise the real streaming/error paths (a subprocess is spawned) without needing a DB:
``printf`` stands in for a dump (produces stdout), ``cat`` for a restore (consumes stdin).
"""

from __future__ import annotations

import asyncio
import errno
import importlib
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest

from threetears.backup.process import (
    BackupToolError,
    ReadAhead,
    feed_stdin,
    fill_read_ahead,
    pipe_through,
    stream_stdout,
)


async def _emit(data: bytes, *, chunk: int = 4) -> AsyncIterator[bytes]:
    for i in range(0, len(data), chunk):
        yield data[i : i + chunk]


def _open_pipes() -> set[str]:
    """This process's open pipe descriptors, each with the pipe it reads or writes."""
    pipes = set()
    for fd in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
        except FileNotFoundError:  # the descriptor listdir itself held, closed once the listing ended
            continue
        if target.startswith("pipe:"):
            pipes.add(f"{fd} {target}")
    return pipes


async def _collect(stream: AsyncIterator[bytes]) -> bytes:
    buf = bytearray()
    async for part in stream:
        buf += part
    return bytes(buf)


@pytest.mark.asyncio
async def test_stream_stdout_yields_command_output() -> None:
    out = await _collect(stream_stdout(["printf", "%s", "hello-dump"]))
    assert out == b"hello-dump"


@pytest.mark.asyncio
async def test_stream_stdout_raises_on_nonzero_with_stderr() -> None:
    with pytest.raises(BackupToolError) as excinfo:
        await _collect(stream_stdout(["sh", "-c", "printf oops >&2; exit 3"]))
    assert excinfo.value.returncode == 3
    assert "oops" in excinfo.value.stderr


@pytest.mark.asyncio
async def test_feed_stdin_streams_into_command(tmp_path: Path) -> None:
    sink = tmp_path / "restored.bin"
    payload = b"restore-payload-" * 100

    await feed_stdin(["sh", "-c", f"cat > {sink}"], _emit(payload))

    assert sink.read_bytes() == payload


@pytest.mark.asyncio
async def test_feed_stdin_raises_on_nonzero() -> None:
    with pytest.raises(BackupToolError) as excinfo:
        await feed_stdin(["sh", "-c", "printf nope >&2; exit 2"], _emit(b"data"))
    assert excinfo.value.returncode == 2
    assert "nope" in excinfo.value.stderr


@pytest.mark.asyncio
async def test_env_is_passed_to_child() -> None:
    out = await _collect(stream_stdout(["sh", "-c", 'printf "%s" "$SECRET"'], env={"SECRET": "from-env"}))
    assert out == b"from-env"


@pytest.mark.asyncio
async def test_stream_stdout_timeout_kills_a_hung_child() -> None:
    import asyncio

    started = asyncio.get_running_loop().time()
    with pytest.raises(BackupToolError, match="timed out"):
        await _collect(stream_stdout(["sh", "-c", "sleep 5"], timeout=0.3))
    assert asyncio.get_running_loop().time() - started < 3  # killed, not waited out


@pytest.mark.asyncio
async def test_stream_stdout_abort_does_not_hang() -> None:
    import asyncio

    # child floods stdout; consume one chunk then abort — the generator must close promptly,
    # killing the child rather than blocking on proc.wait() against a full, undrained pipe.
    gen = stream_stdout(["sh", "-c", "yes 3tears | head -c 50000000"])
    first = await anext(gen)
    assert first
    await asyncio.wait_for(gen.aclose(), timeout=5)  # regressions here would hang the suite


#: a flood from a child that closed its stderr first: an abort's stderr drain is then already done, so nothing lets
#: the loop see the kill land before the abort waits on the child
_FLOOD_WITH_NO_STDERR = "exec 2>&-; yes 3tears | head -c 50000000"


@pytest.mark.asyncio
async def test_stream_stdout_abort_does_not_hang_when_the_child_s_exit_is_seen_after_its_wait_begins() -> None:
    """#1168: ``wait()`` that began before the loop saw the kill returned only once every pipe closed, and the
    stopped consumer had left stdout's reader paused on a full buffer, so it never returned."""
    gen = stream_stdout(["sh", "-c", _FLOOD_WITH_NO_STDERR])
    assert await anext(gen)
    # the hazard, not a wait for an outcome: the flood fills the reader until it pauses, and the closed stderr is read
    await asyncio.sleep(0.1)
    await asyncio.wait_for(gen.aclose(), timeout=5)


@pytest.mark.asyncio
async def test_feed_stdin_early_exit_surfaces_backup_tool_error_not_broken_pipe() -> None:
    # child exits non-zero WITHOUT reading a large stdin stream -> the write side breaks; the real
    # exit code + stderr must win over the BrokenPipeError.
    big = _emit(b"x" * (5 * 1024 * 1024), chunk=64 * 1024)
    with pytest.raises(BackupToolError) as excinfo:
        await feed_stdin(["sh", "-c", "printf boom >&2; exit 2"], big)
    assert excinfo.value.returncode == 2
    assert "boom" in excinfo.value.stderr


@pytest.mark.asyncio
async def test_feed_stdin_short_feed_with_exit_zero_still_raises() -> None:
    """A child that exits 0 without reading a LARGE archive is a partial restore, and must raise."""
    with pytest.raises(BackupToolError, match="stdin closed before the archive was fully written"):
        await feed_stdin(["sh", "-c", "exit 0"], _emit(b"x" * (5 * 1024 * 1024), chunk=64 * 1024))


@pytest.mark.asyncio
async def test_feed_stdin_short_feed_reports_a_synthetic_returncode() -> None:
    """Not 0: a consumer branching on ``exc.returncode`` would read the real exit code as success."""
    with pytest.raises(BackupToolError) as excinfo:
        await feed_stdin(["sh", "-c", "exit 0"], _emit(b"x" * (5 * 1024 * 1024), chunk=64 * 1024))
    assert excinfo.value.returncode != 0


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [1024, 32 * 1024], ids=["1KiB", "32KiB"])
async def test_a_short_feed_below_the_pipe_buffer_is_known_to_go_undetected(size: int) -> None:
    """Pins the documented LIMIT of the short-feed guard, so nobody mistakes it for a guarantee.

    Detection needs the write side to actually break, which needs the unwritten remainder to exceed
    the OS pipe buffer (~64 KiB). Below that the kernel absorbs the whole archive and a child that
    reads nothing exits cleanly -- indistinguishable, from outside the process, from a restore that
    worked. Polling for a child that exited before EOF was tried and does not work: ``pg_restore``
    legitimately exits 0 at the end-of-archive marker without waiting for EOF, so that check failed
    every real restore (caught by the integration tier, not by this file).

    THE CHILD MUST STILL BE RUNNING for the kernel to absorb anything, and the ``sleep`` is what
    makes that true rather than lucky. A child that has already reached ``exit 0`` has closed its
    read end, so the next write breaks whatever its size and the guard fires on 1 KiB -- which is
    not the guard getting better, just a different scenario. Without the sleep the outcome turns on
    whether the first write beats the child to exit: it always did on an idle machine and did not
    on a loaded CI runner, which failed the 0.40.0 release with exactly this test.

    If this test ever FAILS, the guard got better -- update the module docstring and delete this.
    """
    await feed_stdin(["sh", "-c", "sleep 0.5; exit 0"], _emit(b"x" * size, chunk=64 * 1024))


@pytest.mark.asyncio
async def test_feed_stdin_does_not_false_positive_on_a_slow_but_legitimate_reader(tmp_path: Path) -> None:
    """The early-exit poll must not misread a child that is simply slow to start consuming."""
    sink = tmp_path / "slow.bin"
    payload = b"restore-payload-" * 64

    await feed_stdin(["sh", "-c", f"sleep 0.2; cat > {sink}"], _emit(payload))

    assert sink.read_bytes() == payload


@pytest.mark.asyncio
async def test_feed_stdin_timeout_kills_a_hung_child() -> None:
    import asyncio

    started = asyncio.get_running_loop().time()
    with pytest.raises(BackupToolError, match="timed out"):
        await feed_stdin(["sh", "-c", "sleep 5"], _emit(b"tiny"), timeout=0.3)
    assert asyncio.get_running_loop().time() - started < 3


class TestTheReadAheadBuffer:
    """the pipeline must not take turns.

    Without read-ahead the object store idles while gunzip runs, gunzip idles while the database
    commits, and a `drain()` after every chunk pins the chain to whichever stage is slowest at
    that instant. Measured on a 3 GB dump: the same restore ran at 3.7 MB/s fed from a local file
    and about 200 KB/s fed through this pipeline. The tool was starved, not slow.
    """

    async def test_it_bounds_by_bytes_not_by_chunk_count(self) -> None:
        """chunk sizes vary with compressibility, and the scarce resource here is memory."""
        buffer = ReadAhead(max_bytes=10)
        await buffer.put(b"1234567890")

        parked = asyncio.ensure_future(buffer.put(b"more"))
        await asyncio.sleep(0)
        assert not parked.done(), "a full buffer must hold the producer"

        assert await buffer.get() == b"1234567890"
        await asyncio.wait_for(parked, timeout=1)

    async def test_chunks_come_out_in_the_order_they_went_in(self) -> None:
        """the chunks wait in an asyncio.Queue behind the byte bound: first in, first out, then the clean end."""
        buffer = ReadAhead(max_bytes=1024)
        for chunk in (b"a", b"bb", b"ccc"):
            await buffer.put(chunk)
        await buffer.close()

        assert [await buffer.get() for _ in range(4)] == [b"a", b"bb", b"ccc", None]

    async def test_a_producer_failure_reaches_the_consumer(self) -> None:
        """a read error must not read as a clean end of stream, or a partial restore looks whole."""
        buffer = ReadAhead(max_bytes=1024)

        async def failing() -> AsyncIterator[bytes]:
            yield b"first"
            raise ConnectionResetError("the object store hung up")

        filler = asyncio.ensure_future(fill_read_ahead(buffer, failing()))
        assert await buffer.get() == b"first"
        with pytest.raises(ConnectionResetError):
            await buffer.get()
        await filler

    async def test_closing_releases_a_producer_parked_on_a_full_buffer(self) -> None:
        """otherwise cancelling the filler deadlocks against the buffer it is waiting on."""
        buffer = ReadAhead(max_bytes=4)
        await buffer.put(b"1234")
        parked = asyncio.ensure_future(buffer.put(b"5678"))
        await asyncio.sleep(0)
        assert not parked.done()

        await buffer.close()
        await asyncio.wait_for(parked, timeout=1)


class TestPipeThrough:
    """`pipe_through` feeds a child's stdin and reads its stdout at once (pg_restore -f -)."""

    async def test_a_large_stream_passes_through_without_deadlocking(self) -> None:
        """both pipes fill well past the OS buffer, so this hangs unless the two directions overlap."""
        payload = b"0123456789abcdef" * (512 * 1024)  # 8 MiB

        out = await asyncio.wait_for(_collect(pipe_through(["cat"], _emit(payload, chunk=64 * 1024))), timeout=30)

        assert out == payload

    async def test_the_child_transforms_what_it_is_fed(self) -> None:
        out = await _collect(pipe_through(["tr", "a-z", "A-Z"], _emit(b"archive to sql")))
        assert out == b"ARCHIVE TO SQL"

    async def test_a_nonzero_exit_raises_with_stderr(self) -> None:
        with pytest.raises(BackupToolError) as excinfo:
            await _collect(pipe_through(["sh", "-c", "cat >/dev/null; printf bad-archive >&2; exit 1"], _emit(b"x")))
        assert excinfo.value.returncode == 1
        assert "bad-archive" in excinfo.value.stderr

    async def test_a_child_that_exits_zero_without_reading_a_large_input_is_a_short_feed(self) -> None:
        with pytest.raises(BackupToolError, match="stdin closed before the archive was fully written") as excinfo:
            await _collect(pipe_through(["sh", "-c", "exit 0"], _emit(b"x" * (5 * 1024 * 1024), chunk=64 * 1024)))
        assert excinfo.value.returncode != 0

    async def test_a_source_failure_is_raised_and_the_child_does_not_hang(self) -> None:
        async def failing() -> AsyncIterator[bytes]:
            yield b"start of an archive\n"
            raise RuntimeError("object store read failed")

        with pytest.raises(RuntimeError, match="object store read failed"):
            await asyncio.wait_for(_collect(pipe_through(["cat"], failing())), timeout=10)

    async def test_a_timeout_kills_a_hung_child(self) -> None:
        started = asyncio.get_running_loop().time()
        with pytest.raises(BackupToolError, match="timed out"):
            await _collect(pipe_through(["sh", "-c", "sleep 5"], _emit(b"tiny"), timeout=0.3))
        assert asyncio.get_running_loop().time() - started < 3

    async def test_a_consumer_that_stops_early_does_not_hang(self) -> None:
        gen = pipe_through(["cat"], _emit(b"y" * (50 * 1024 * 1024), chunk=64 * 1024))
        assert await anext(gen)
        await asyncio.wait_for(gen.aclose(), timeout=5)

    async def test_a_consumer_that_stops_after_the_source_failed_gets_the_failure_and_leaves_no_pipe_open(
        self, tmp_path: Path
    ) -> None:
        """The source's failure was raised before the killed child was drained or waited on, so its stdout, paused
        on a full buffer, stayed open behind the error."""
        stopped = asyncio.Event()

        async def failing_once_the_consumer_stops() -> AsyncIterator[bytes]:
            yield b"start of an archive"
            await stopped.wait()
            raise RuntimeError("object store read failed")

        before = _open_pipes()
        # the child says its pid, then puts a megabyte on stdout at once, so its reader is paused on a full buffer
        # when the consumer stops
        pid_file = tmp_path / "pid"
        child = f"echo $$ > {pid_file}; head -c 1048576 /dev/zero; cat >/dev/null"
        gen = pipe_through(["sh", "-c", child], failing_once_the_consumer_stops())
        assert await anext(gen)
        pid = int(pid_file.read_text())
        stopped.set()
        # the pump kills the child in the same step it takes the failure, so once the child is gone the failure is
        # the pump's outcome. The deadline fails only a pump that never kills it, however slow the runner
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 60
        while Path(f"/proc/{pid}").exists():
            assert loop.time() < deadline, "the source failed and the pump never killed the child"
            await asyncio.sleep(0.01)
        with pytest.raises(RuntimeError, match="object store read failed"):
            await asyncio.wait_for(gen.aclose(), timeout=5)
        assert _open_pipes() - before == set()


def _uvloop_factory() -> Callable[[], asyncio.AbstractEventLoop] | None:
    # imported by name: uvloop is not a dependency of this repo, only of some that run it
    try:
        uvloop = importlib.import_module("uvloop")
    except ImportError:
        return None
    factory: Callable[[], asyncio.AbstractEventLoop] = uvloop.new_event_loop
    return factory


#: the loops a spawn is proven under: uvloop is the one whose spawn error carries no filename
_LOOPS = [
    pytest.param(None, id="asyncio"),
    pytest.param(
        _uvloop_factory(),
        id="uvloop",
        marks=pytest.mark.skipif(_uvloop_factory() is None, reason="uvloop is not installed"),
    ),
]


def _start_stream_stdout(argv: list[str], env: dict[str, str]) -> Awaitable[object]:
    return _collect(stream_stdout(argv, env=env))


def _start_feed_stdin(argv: list[str], env: dict[str, str]) -> Awaitable[object]:
    return feed_stdin(argv, _emit(b"SELECT 1;"), env=env)


def _start_pipe_through(argv: list[str], env: dict[str, str]) -> Awaitable[object]:
    return _collect(pipe_through(argv, _emit(b"archive"), env=env))


#: every primitive that spawns a child
_SPAWNS = [
    pytest.param(_start_stream_stdout, id="stream_stdout"),
    pytest.param(_start_feed_stdin, id="feed_stdin"),
    pytest.param(_start_pipe_through, id="pipe_through"),
]


def _raised_by(
    start: Callable[[list[str], dict[str, str]], Awaitable[object]],
    argv: list[str],
    env: dict[str, str],
    loop_factory: Callable[[], asyncio.AbstractEventLoop] | None,
) -> OSError:
    async def run() -> None:
        await start(argv, env)

    with asyncio.Runner(loop_factory=loop_factory) as runner:
        with pytest.raises(OSError) as excinfo:
            runner.run(run())
    return excinfo.value


class TestAToolThatCannotBeStartedIsNamed:
    """uvloop's spawn error carries no filename, so "[Errno 2] No such file or directory" reached the
    operator's status, alert and catalogue with nothing saying which tool was missing."""

    @pytest.mark.parametrize("loop_factory", _LOOPS)
    @pytest.mark.parametrize("start", _SPAWNS)
    def test_a_program_missing_from_path_is_named_with_the_path_searched(
        self,
        start: Callable[[list[str], dict[str, str]], Awaitable[object]],
        loop_factory: Callable[[], asyncio.AbstractEventLoop] | None,
        tmp_path: Path,
    ) -> None:
        env = {"PATH": f"{tmp_path / 'bin'}{os.pathsep}{tmp_path / 'sbin'}", "PGPASSWORD": "not-for-the-message"}

        error = _raised_by(start, ["ysqlsh", "--dbname", "postgresql://u@h/db"], env, loop_factory)

        assert isinstance(error, FileNotFoundError), "a caller catching FileNotFoundError still catches it"
        assert str(error) == f"[Errno 2] ysqlsh not found on PATH ({env['PATH']})"
        assert isinstance(error.__cause__, FileNotFoundError), "the spawn's own error is chained"

    @pytest.mark.parametrize("loop_factory", _LOOPS)
    def test_a_program_found_but_not_executable_is_named(
        self, loop_factory: Callable[[], asyncio.AbstractEventLoop] | None, tmp_path: Path
    ) -> None:
        (tmp_path / "ysql_dump").write_text("#!/bin/sh\n")
        (tmp_path / "ysql_dump").chmod(0o644)
        env = {"PATH": str(tmp_path)}

        error = _raised_by(_start_stream_stdout, ["ysql_dump"], env, loop_factory)

        assert isinstance(error, PermissionError)
        assert str(error) == f"[Errno 13] ysql_dump cannot be executed: permission denied (PATH: {tmp_path})"

    @pytest.mark.parametrize("loop_factory", _LOOPS)
    def test_a_program_whose_interpreter_is_missing_is_not_called_missing_itself(
        self, loop_factory: Callable[[], asyncio.AbstractEventLoop] | None, tmp_path: Path
    ) -> None:
        tool = tmp_path / "pg_restore"
        tool.write_text(f"#!{tmp_path / 'no-such-interpreter'}\n")
        tool.chmod(0o755)

        error = _raised_by(_start_pipe_through, ["pg_restore"], {"PATH": str(tmp_path)}, loop_factory)

        assert isinstance(error, FileNotFoundError)
        assert str(error) == f"[Errno 2] pg_restore is at {tool} but cannot start: its interpreter or loader is missing"

    @pytest.mark.parametrize("loop_factory", _LOOPS)
    def test_a_missing_program_given_as_a_path_names_the_path(
        self, loop_factory: Callable[[], asyncio.AbstractEventLoop] | None, tmp_path: Path
    ) -> None:
        tool = tmp_path / "yb" / "bin" / "ysqlsh"

        error = _raised_by(_start_feed_stdin, [str(tool)], {"PATH": "/usr/bin"}, loop_factory)

        assert isinstance(error, FileNotFoundError)
        assert str(error) == f"[Errno 2] {tool} does not exist", "a path is not looked up on PATH"

    async def test_a_spawn_error_without_a_filename_still_names_the_program(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """the shape uvloop raises, reproduced without uvloop: errno and strerror, no filename."""

        async def spawn_as_uvloop_does(*_argv: str, **_kwargs: object) -> asyncio.subprocess.Process:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT))

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_as_uvloop_does)

        with pytest.raises(FileNotFoundError) as excinfo:
            await feed_stdin(["ysqlsh"], _emit(b"SELECT 1;"), env={"PATH": str(tmp_path)})

        assert str(excinfo.value) == f"[Errno 2] ysqlsh not found on PATH ({tmp_path})"
        assert str(excinfo.value.__cause__) == "[Errno 2] No such file or directory"
