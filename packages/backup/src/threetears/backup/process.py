"""Subprocess plumbing shared by every dump driver.

Three primitives: :func:`stream_stdout` runs a command and yields its stdout in chunks (the *dump*
side — pg_dump/ysql_dump write the archive to stdout), :func:`feed_stdin` runs a command and
streams bytes into its stdin (the *restore* side — psql/ysqlsh read SQL from stdin), and
:func:`pipe_through` does both at once (pg_restore turns a custom-format archive into SQL).

All three drain stderr concurrently (so a chatty tool can't deadlock on a full stderr pipe), enforce an
optional wall-clock ``timeout``, and — critically — **never leave a child running**: if the caller
aborts, the operation times out, or the input stream errors, the child is killed before the helper
returns (otherwise a child blocked on a full stdout pipe would wedge ``proc.wait()`` forever). A
non-zero exit raises :class:`BackupToolError` carrying the captured stderr; when a restore child
dies early and breaks the stdin pipe, the exit-code diagnosis wins over the raw ``BrokenPipeError``
-- and if that child nonetheless exited ``0``, the short feed is itself raised, because an archive
that was only partly written must never be reported as a completed restore.

**The limit of that guarantee.** A short feed is detected only when the write side actually
breaks, which needs the unwritten remainder to exceed the OS pipe buffer (~64 KiB). Below that the
kernel absorbs the whole archive, a child that never reads a byte exits cleanly, and nothing here
can tell that apart from a successful restore. Detecting it by polling for a child that exited
before EOF was tried and does NOT work: ``pg_restore`` legitimately exits ``0`` at the archive's
end-of-archive marker without waiting for EOF, so that check failed every real restore. From
outside the process, "ignored the archive" and "consumed it and exited early" are the same
observation. A caller that needs certainty for small archives must verify the restored database --
which is what :mod:`threetears.backup.verify` is for.

A program that cannot be started raises the spawn's own FileNotFoundError or PermissionError, its
message naming the program and the PATH searched, because uvloop drops the filename and callers
record only the message.

No child is started with a password on its command line, which every process on the host can read
(``ps``, ``/proc/<pid>/cmdline``) for as long as the dump or restore runs: a ``--dbname`` connection
string's password is taken out of it and handed to the child as ``PGPASSWORD``, which libpq reads and
only the child's own user can read (:func:`threetears.backup.conninfo.without_password`).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
from collections.abc import AsyncGenerator, AsyncIterator, Mapping

from threetears.backup.conninfo import without_password
from threetears.observe import cancel_and_wait, contain, get_logger

__all__ = [
    "READ_AHEAD_BYTES",
    "BackupToolError",
    "ReadAhead",
    "feed_stdin",
    "fill_read_ahead",
    "pipe_through",
    "stream_stdout",
]

log = get_logger(__name__)

_READ_CHUNK = 1 << 16  # 64 KiB
_TIMED_OUT = -1  # synthetic returncode used in the timeout message
_SHORT_FEED = -2  # synthetic returncode: the child exited 0 without consuming the whole archive


class BackupToolError(RuntimeError):
    """A dump/restore subprocess exited non-zero (or timed out).

    :param tool: the command that failed (argv[0]).
    :param returncode: the process exit code, or a synthetic sentinel: ``-1`` for a timeout,
        ``-2`` for a child that exited without consuming the whole archive.
    :param stderr: the captured standard error (decoded, best-effort).
    """

    def __init__(self, tool: str, returncode: int, stderr: str) -> None:
        super().__init__(f"{tool} failed (exit {returncode}): {stderr.strip()}")
        self.tool = tool
        self.returncode = returncode
        self.stderr = stderr


def _cannot_start(program: str, exc: FileNotFoundError | PermissionError, env: Mapping[str, str] | None) -> str:
    """Say which program could not be started, and where it was looked for.

    uvloop raises the spawn's error with no filename, so without this the operator reads only
    "[Errno 2] No such file or directory" and cannot tell which tool is missing. Only the program
    and the PATH directories are named: the rest of ``env`` can hold a password.

    :param program: the command that failed to start (argv[0])
    :param exc: what the spawn raised
    :param env: the child's environment, whose PATH the spawn searched; ``None`` is this process's
    :return: the message
    """
    if os.sep in program:
        # a path is run as given; PATH is never searched for it
        path: str | None = None
        found: str | None = program if os.path.exists(program) else None
    else:
        path = os.pathsep.join(os.get_exec_path(env))
        found = shutil.which(program, path=path)
    if isinstance(exc, PermissionError):
        where = "" if path is None else f" (PATH: {path})"
        return f"{program} cannot be executed: permission denied{where}"
    if found is not None:
        # the file is there, so ENOENT came from what it needs to start: a missing interpreter or loader
        return f"{program} is at {found} but cannot start: its interpreter or loader is missing"
    if path is None:
        return f"{program} does not exist"
    return f"{program} not found on PATH ({path})"


_DBNAME = "--dbname"


def _password_off_argv(argv: list[str], env: Mapping[str, str] | None) -> tuple[list[str], Mapping[str, str] | None]:
    """``argv`` with the password out of each ``--dbname`` connection string, and ``env`` carrying it.

    The password goes to the child as ``PGPASSWORD``, set over any the caller's environment holds: the
    connection string's password was the one the tool used, since libpq reads a connection string's
    password ahead of ``PGPASSWORD``. A command naming no password is returned as given.

    :param argv: the command and its arguments
    :ptype argv: list[str]
    :param env: environment for the child; ``None`` inherits
    :ptype env: Mapping[str, str] | None
    :return: the command, and the child's environment
    :rtype: tuple[list[str], Mapping[str, str] | None]
    """
    out = list(argv)  # function-local: the command as the child is started with it
    password: str | None = None
    for at, arg in enumerate(argv):
        if arg == _DBNAME and at + 1 < len(argv):
            out[at + 1], found = without_password(argv[at + 1])
        elif arg.startswith(f"{_DBNAME}="):
            dsn, found = without_password(arg.removeprefix(f"{_DBNAME}="))
            out[at] = f"{_DBNAME}={dsn}"
        else:
            continue
        password = found if found is not None else password
    if password is None:
        return argv, env
    child = dict(env) if env is not None else dict(os.environ)
    child["PGPASSWORD"] = password
    return out, child


async def _spawn(
    argv: list[str],
    *,
    env: Mapping[str, str] | None,
    stdin: int | None = None,
    stdout: int | None = None,
    stderr: int | None = None,
) -> asyncio.subprocess.Process:
    """Start ``argv`` in its own process group, naming the program when it cannot be started.

    The error keeps its type (FileNotFoundError, PermissionError) so a caller that caught it before
    still catches it; only the message changes, because callers record ``str(exc)``.

    :param argv: the command and its arguments
    :param env: environment for the child; ``None`` inherits
    :param stdin: the child's stdin disposition; ``None`` inherits
    :param stdout: the child's stdout disposition; ``None`` inherits
    :param stderr: the child's stderr disposition; ``None`` inherits
    :return: the started process
    :raises FileNotFoundError: when the program, or what it needs to start, does not exist
    :raises PermissionError: when the program exists but cannot be executed
    """
    argv, env = _password_off_argv(argv, env)
    try:
        return await asyncio.create_subprocess_exec(
            *argv,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            env=dict(env) if env is not None else None,
            start_new_session=True,  # own process group, so _kill can take down the whole tree
        )
    except (FileNotFoundError, PermissionError) as exc:
        raise type(exc)(exc.errno, _cannot_start(argv[0], exc, env)) from exc


async def _drain(stream: asyncio.StreamReader | None) -> bytes:
    return b"" if stream is None else await stream.read()


async def _discard_to_eof(stream: asyncio.StreamReader) -> None:
    """Read a killed child's stdout to its end, dropping what is left in it.

    ``Process.wait()`` returns at once only when the loop has already seen the child exit; otherwise
    it returns once every one of the child's pipes has closed. A consumer that stopped early leaves
    stdout's reader paused on a full buffer, so that pipe's end is never read, and a ``wait()`` that
    starts before the loop sees the kill land never returns (#1168: the abort waited out its test's
    5 s on a loaded runner). Reading on resumes the reader; the writers are dead, so the end comes
    after at most what was already in flight.
    """
    while await stream.read(_READ_CHUNK):
        pass


def _kill(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL the whole child process group if it is still running.

    Killing the *group* (children are spawned with ``start_new_session=True``) ensures no
    grandchild is orphaned — and, critically, that no descendant keeps the stderr pipe's write end
    open, which would otherwise wedge the concurrent stderr drain on an abort/timeout.
    """
    if proc.returncode is None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            # NOSILENT: the group is already gone, which is the state killpg was called to reach
            pass


async def stream_stdout(
    argv: list[str], *, env: Mapping[str, str] | None = None, timeout: float | None = None
) -> AsyncGenerator[bytes]:
    """Run ``argv`` and yield its stdout in chunks; raise on a non-zero exit or timeout.

    :param argv: the command and its arguments.
    :param env: environment for the child (e.g. ``PGPASSWORD``); ``None`` inherits.
    :param timeout: wall-clock ceiling in seconds; ``None`` disables it.
    :raises BackupToolError: when the command exits non-zero or exceeds ``timeout``.
    :raises FileNotFoundError: when the program cannot be found; the message names it and the PATH searched.
    :raises PermissionError: when the program exists but cannot be executed; the message names it.
    """
    proc = await _spawn(argv, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stderr_task = asyncio.ensure_future(_drain(proc.stderr))
    deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
    assert proc.stdout is not None
    reached_eof = False
    try:
        while True:
            try:
                chunk = await _read_within(proc.stdout, deadline)
            except TimeoutError:
                _kill(proc)
                stderr = (await stderr_task).decode(errors="replace")
                raise BackupToolError(argv[0], _TIMED_OUT, f"timed out after {timeout}s. {stderr}") from None
            if not chunk:
                reached_eof = True
                break
            yield chunk
    finally:
        # if the consumer aborted (GeneratorExit) or we errored before EOF, the child may be
        # blocked writing to a now-undrained stdout pipe — kill it so wait() can't hang.
        if not reached_eof:
            _kill(proc)
            await _discard_to_eof(proc.stdout)
        stderr_final = (await stderr_task).decode(errors="replace")
        returncode = await proc.wait()
    if returncode != 0:
        raise BackupToolError(argv[0], returncode, stderr_final)


async def _read_within(stream: asyncio.StreamReader, deadline: float | None) -> bytes:
    if deadline is None:
        return await stream.read(_READ_CHUNK)
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise TimeoutError
    return await asyncio.wait_for(stream.read(_READ_CHUNK), timeout=remaining)


async def feed_stdin(
    argv: list[str],
    source: AsyncIterator[bytes],
    *,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> None:
    """Run ``argv`` and stream ``source`` into its stdin; raise on a non-zero exit or timeout.

    :param argv: the command and its arguments.
    :param source: async iterator of bytes to write to the child's stdin.
    :param env: environment for the child; ``None`` inherits.
    :param timeout: wall-clock ceiling in seconds; ``None`` disables it.
    :raises BackupToolError: when the command exits non-zero or exceeds ``timeout``.
    :raises FileNotFoundError: when the program cannot be found; the message names it and the PATH searched.
    :raises PermissionError: when the program exists but cannot be executed; the message names it.
    """
    proc = await _spawn(
        argv,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr_task = asyncio.ensure_future(_drain(proc.stderr))
    pumped = False
    fully_fed = False
    try:
        if timeout is None:
            fully_fed = await _pump_stdin(proc, source)
        else:
            fully_fed = await asyncio.wait_for(_pump_stdin(proc, source), timeout=timeout)
        pumped = True
    except TimeoutError:
        _kill(proc)
        stderr = (await stderr_task).decode(errors="replace")
        raise BackupToolError(argv[0], _TIMED_OUT, f"timed out after {timeout}s. {stderr}") from None
    finally:
        # only kill on the abnormal path (source raised / timed out); on success let the child
        # finish and exit cleanly rather than SIGKILLing it out from under a good run.
        if not pumped:
            _kill(proc)
        stderr_final = (await stderr_task).decode(errors="replace")
        returncode = await proc.wait()
    if returncode != 0:
        raise BackupToolError(argv[0], returncode, stderr_final)
    if not fully_fed:
        # Exit 0 on a short feed: the tool is happy, but it never received the whole archive, so
        # the restore is partial. Reporting success here would lose data with nothing to show it.
        # _SHORT_FEED rather than the real (zero) exit code: a consumer branching on
        # ``exc.returncode`` would read 0 as "no failure", which is precisely the reading this
        # error exists to prevent. Mirrors the _TIMED_OUT convention already in this module.
        raise BackupToolError(
            argv[0], _SHORT_FEED, f"stdin closed before the archive was fully written. {stderr_final}"
        )


async def pipe_through(
    argv: list[str],
    source: AsyncIterator[bytes],
    *,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> AsyncGenerator[bytes]:
    """Run ``argv``, stream ``source`` into its stdin, and yield its stdout; raise on failure.

    The two directions run concurrently, so a tool that writes while it reads (``pg_restore -f -``
    converting an archive to SQL) can never deadlock on a full pipe either way. The guarantees are
    :func:`feed_stdin`'s and :func:`stream_stdout`'s together: the child is killed if the consumer
    stops early, the source fails, or ``timeout`` passes; a non-zero exit raises; and a child that
    exits ``0`` without taking the whole of ``source`` raises as a short feed.

    :param argv: the command and its arguments.
    :param source: async iterator of bytes to write to the child's stdin.
    :param env: environment for the child; ``None`` inherits.
    :param timeout: wall-clock ceiling in seconds; ``None`` disables it.
    :raises BackupToolError: when the command exits non-zero, exceeds ``timeout``, or closes its
        stdin before ``source`` is fully written.
    :raises FileNotFoundError: when the program cannot be found; the message names it and the PATH searched.
    :raises PermissionError: when the program exists but cannot be executed; the message names it.
    """
    proc = await _spawn(
        argv,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr_task = asyncio.ensure_future(_drain(proc.stderr))

    async def pump_or_kill() -> bool:
        # a source that fails mid-stream leaves the child's stdin open, so it would wait for
        # input forever and the stdout read below with it; killing it ends both.
        try:
            return await _pump_stdin(proc, source)
        except BaseException:
            _kill(proc)
            raise

    pump = asyncio.ensure_future(pump_or_kill())
    deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
    assert proc.stdout is not None
    reached_eof = False
    try:
        while True:
            try:
                chunk = await _read_within(proc.stdout, deadline)
            except TimeoutError:
                _kill(proc)
                stderr = (await stderr_task).decode(errors="replace")
                raise BackupToolError(argv[0], _TIMED_OUT, f"timed out after {timeout}s. {stderr}") from None
            if not chunk:
                reached_eof = True
                break
            yield chunk
    finally:
        if not reached_eof:
            # the consumer stopped, or the read timed out: the child may be blocked on a full
            # stdout pipe and the pump on a full stdin one, so neither would ever finish alone.
            _kill(proc)
            try:
                # a source failure the pump already hit is raised from here rather than lost.
                await cancel_and_wait(pump)
            finally:
                # and the killed child is still drained and waited on when it is, so neither its pipes
                # nor its transport are left open behind the error.
                await _discard_to_eof(proc.stdout)
                await stderr_task
                await proc.wait()
        stderr_final = (await stderr_task).decode(errors="replace")
        returncode = await proc.wait()
    # the child closed stdout, so the pump has written all it ever will; a source failure is
    # raised from here, as feed_stdin raises one.
    fully_fed = await pump
    if returncode != 0:
        raise BackupToolError(argv[0], returncode, stderr_final)
    if not fully_fed:
        raise BackupToolError(
            argv[0], _SHORT_FEED, f"stdin closed before the archive was fully written. {stderr_final}"
        )


#: How many bytes of decrypted, decompressed dump may sit between the object store and the
#: restore tool.
#:
#: Without a buffer the stages take turns: the store idles while gunzip runs, gunzip idles while
#: the database commits, and `drain()` after every chunk pins the whole chain to whichever stage
#: is slowest at that instant. Measured on a 3 GB dump, the same restore ran at 3.7 MB/s fed from
#: a local file and about 200 KB/s fed through this pipeline -- the tool was starved, not slow.
#:
#: Bounded in BYTES rather than chunks because chunk sizes vary with compressibility, and the
#: constraint here is memory: these pods have no room to spool a dump to disk, so read-ahead has
#: to be a window, not a copy.
READ_AHEAD_BYTES = 64 * 1024 * 1024


class ReadAhead:
    """A byte-bounded hand-off between a producer coroutine and a consumer.

    `asyncio.Queue` bounds by item COUNT, which is the wrong unit when one item can be a
    megabyte and the next a kilobyte. This bounds by summed length instead, so the ceiling means
    what an operator reading it thinks it means: the chunks wait, in order, in an unbounded
    `asyncio.Queue` (the approved hand-off between coroutines, never a container changed in
    place) behind the byte bound the condition keeps.
    """

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._chunks: asyncio.Queue[bytes] = asyncio.Queue()
        self._size = 0
        self._closed = False
        self._failure: BaseException | None = None
        self._room = asyncio.Condition()

    async def put(self, chunk: bytes) -> None:
        """Add a chunk, waiting while the buffer is full."""
        async with self._room:
            await self._room.wait_for(lambda: self._size < self._max_bytes or self._closed)
            if self._closed:
                return
            self._chunks.put_nowait(chunk)
            self._size += len(chunk)
            self._room.notify_all()

    async def get(self) -> bytes | None:
        """Take the next chunk, or None once the producer has finished.

        :raises BaseException: whatever the producer failed with, so a read error surfaces to
            the caller rather than looking like a clean end of stream.
        """
        async with self._room:
            await self._room.wait_for(lambda: not self._chunks.empty() or self._closed)
            if not self._chunks.empty():
                chunk = self._chunks.get_nowait()
                self._size -= len(chunk)
                self._room.notify_all()
                return chunk
            if self._failure is not None:
                raise self._failure
            return None

    async def close(self, failure: BaseException | None = None) -> None:
        """Signal that no more chunks are coming, optionally carrying the producer's failure."""
        async with self._room:
            self._closed = True
            self._failure = failure
            self._room.notify_all()


async def fill_read_ahead(buffer: ReadAhead, source: AsyncIterator[bytes]) -> None:
    """Drain ``source`` into ``buffer`` until it ends or raises."""
    try:
        async for chunk in source:
            await buffer.put(chunk)
    except asyncio.CancelledError as exc:
        # a consumer still waiting on the buffer sees the stop rather than a clean end, and the
        # filler itself ends cancelled, as asked
        await buffer.close(exc)
        raise
    except Exception as exc:  # noqa: BLE001 -- re-raised to the consumer through the buffer
        # not absorbed: the consumer re-raises it from get(); recorded here because this task ends quietly
        contain(exc, log=log, what="backup source failed mid-stream; the consumer re-raises it")
        await buffer.close(exc)
    else:
        await buffer.close()


async def _pump_stdin(proc: asyncio.subprocess.Process, source: AsyncIterator[bytes]) -> bool:
    """Write ``source`` into the child's stdin.

    :return: True if the whole source reached the child; False if the child closed the pipe first.
    """
    assert proc.stdin is not None
    fully_fed = True
    buffer = ReadAhead(READ_AHEAD_BYTES)
    filler = asyncio.ensure_future(fill_read_ahead(buffer, source))
    try:
        while True:
            chunk = await buffer.get()
            if chunk is None:
                break
            proc.stdin.write(chunk)
            await proc.stdin.drain()
        # The child cannot have finished reading yet: EOF is delivered by the close() below, and a
        # tool that consumes an archive reads to EOF. So an ALREADY-EXITED child here did not read
        # what we wrote.
        #
        # This is what catches a short feed the pipe buffer swallowed. Below ~64 KiB the writes sit
        # in the kernel buffer, the child never reads them, and no BrokenPipeError is ever raised --
        # so BrokenPipeError alone reported a partial restore of a small archive as a clean one,
        # which is the exact failure the guard was added for. `proc.returncode` is not usable here
        # (it stays None until the child is reaped), hence the bounded poll.
        proc.stdin.close()
        await proc.stdin.wait_closed()
    except (BrokenPipeError, ConnectionResetError) as exc:
        # The child died early. Its exit code + stderr are the better diagnosis, so the pipe error
        # itself is not raised -- but the caller is told the feed was short, because a child that
        # dies early and still exits 0 would otherwise pass off a partial archive as a full restore.
        # This is the ONLY signal available: it needs the unwritten remainder to exceed the pipe
        # buffer. See the module docstring for why the obvious alternative does not work.
        log.warning(
            "restore child closed its stdin before the archive was fully written",
            extra={"extra_data": {"pid": proc.pid, "error": str(exc), "error_type": type(exc).__name__}},
        )
        fully_fed = False
    finally:
        # The filler holds the object store's read open. A consumer that stopped early -- a dead
        # child, a cancellation, a timeout -- must not leave it pulling the rest of a multi-gigabyte
        # object into a buffer nobody will drain. Closing first unblocks a producer parked on a
        # full buffer, so the cancel lands rather than deadlocking against it.
        await buffer.close()
        # A real producer failure already reached the consumer through `buffer.close(failure)`
        # and was raised out of `get()`. This await only reaps the task.
        # NOSILENT: awaiting a task we just cancelled raises CancelledError by definition, and
        # that is the acknowledgement rather than an error.
        await cancel_and_wait(filler)
    # wait for the child to finish INSIDE the timed region, so ``timeout`` bounds the whole
    # restore (a child that reads its stdin fast but then processes for a long time is still capped).
    await proc.wait()
    return fully_fed
