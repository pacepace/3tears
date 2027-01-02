"""the services an integration test talks to -- Postgres, NATS, S3 -- as child processes or as containers.

:mod:`threetears.core.testing.fixtures` starts its session services through these. Where a service
comes from is decided in one order:

1. an explicit URL (``THREETEARS_TEST_POSTGRES_URL``, ``THREETEARS_TEST_NATS_URL``): the fixture uses
   the server already running there (CI's service containers). The fixtures read those; nothing here
   does;
2. **process mode**, ``THREETEARS_TEST_SERVICES=process``: each service runs as a child process of the
   test process, from binaries the testament image installs (``docker/testament.Dockerfile``):
   Postgres from the PGDG packages under ``/usr/lib/postgresql/<major>/bin``, nats-server from
   ``/opt/nats/<version>/nats-server``, and S3 from moto's server (``moto[server]``, in the lockfile).
   The pool's container has no Docker daemon, so this is how the integration suite runs there;
3. otherwise a testcontainer, as on a laptop with Docker.

**Process mode, in detail.**

- Postgres: the first start of a major in a process runs ``initdb`` once (``--no-sync``, the
  ``en_US.UTF-8`` locale the ``pgvector/pgvector`` image's initdb uses, scram for TCP clients), and
  every start copies that cluster, so a start costs a copy and a server boot. The server runs in the
  foreground as a child, with durability off (``fsync``, ``synchronous_commit``,
  ``full_page_writes``) and nothing that needs ``/dev/shm`` (``dynamic_shared_memory_type=mmap``,
  ``jit=off``), since every batch in a person's pool container shares a 64 MB ``/dev/shm``. It
  listens on 127.0.0.1 on a free port, chosen again when another process took it first, and the URL
  is ``postgresql://test:test@127.0.0.1:<port>/test``, as the docker image's is.
- NATS: the image tag ``nats:<version>-alpine`` names the binary; a version the image lacks is a
  missing service. The server reads the test's configuration, and the command line moves its client
  and monitoring ports to free ones (``-p -1 -m -1``, read back from a ports file) and, when the
  configuration enables JetStream, its store into the service's own directory (``-sd``, or the
  configuration's own ``store_dir`` rewritten to it), so two servers never share a store.
- S3: ``python -m moto.server`` on a socket this process binds first and hands it, so what answers
  is that server and no other; ready once it answers an HTTP request, with the bucket created as
  the container route creates it.

Each process-mode service lives in its own directory under ``/tmp/threetears-svc/<owner pid>-<id>/``,
named for the test process that started it. A batch killed at its timeout leaves its servers running
in the person's long-lived pool container, so every start first sweeps the directories of owners
that are gone: it kills the servers each recorded (only while the pid still names the same process)
and removes the directory. The test process also raises its own soft limit on open files, which the
servers inherit: one pool host's is 1,024 (:mod:`threetears.core.testing.open_files`).

**Missing services.** :func:`require_services` is the one gate: a test that cannot get its service
skips, unless ``THREETEARS_REQUIRE_SERVICES=1`` (the pool's integration suite), where it fails,
since a skip reads like a pass.
"""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import contextlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Final, NoReturn

import asyncpg
import pytest

from threetears.core.testing.containers import check_docker_available, stagger_container_start
from threetears.core.testing.open_files import raise_open_files
from threetears.observe import contain, get_logger

if TYPE_CHECKING:
    from testcontainers.core.container import DockerContainer

log = get_logger(__name__)

__all__ = [
    "require_services",
    "running_nats",
    "running_postgres",
    "running_s3",
    "running_yugabyte",
]

#: ``process`` starts the services as child processes; unset (or empty) uses testcontainers.
_SERVICES_ENV = "THREETEARS_TEST_SERVICES"
_PROCESS = "process"
#: ``1`` turns a missing service from a skip into a failure.
_REQUIRE_ENV = "THREETEARS_REQUIRE_SERVICES"

#: where every process-mode service keeps its files. Short, because a Postgres socket path must fit
#: in 107 bytes, and shared by every test process in the container, so the sweep can find orphans.
_SERVICE_ROOT = Path("/tmp/threetears-svc")  # noqa: S108 - a fixed root is what lets one process sweep another's
_OWNER_NAME = re.compile(r"(\d+)-[0-9a-f]+")

_PG_ROOT = Path("/usr/lib/postgresql")
_PG_USER = "test"
_PG_PASSWORD = "test"  # noqa: S105 - the throwaway password the pgvector image's test user has too
_PG_DATABASE = "test"
_PG_LOCALE = "en_US.UTF-8"
#: the server's settings: durability off, and nothing that needs /dev/shm
_PG_SETTINGS: tuple[str, ...] = (
    "listen_addresses=127.0.0.1",
    "fsync=off",
    "synchronous_commit=off",
    "full_page_writes=off",
    "jit=off",
    "dynamic_shared_memory_type=mmap",
    "shared_buffers=32MB",
)

_NATS_ROOT = Path("/opt/nats")
#: a configured JetStream store directory, with its value, in each spelling nats-server reads: ``store_dir:
#: /tmp/js-store``, ``storedir = "x"``, ``store x``. Only as a key: not inside a name (``max_file_store``), a
#: subject (``kv.store.get``) or a quoted string.
_STORE_DIR = re.compile(r"""(?<![\w."'$-])(?:store_dir|storedir|store)(?:\s*[:=]\s*|\s+)(?:"[^"]*"|'[^']*'|[^\s,}]+)""")


def _code_of(line: str) -> str:
    """the part of a nats-server configuration line before its comment (``#`` or ``//``, outside quotes).

    ``//`` starts a comment only at the start of the line or after whitespace, so the ``//`` of an
    unquoted URL (``nats-route://host:6222``) is not one.

    :param line: one line
    :ptype line: str
    :return: the line up to its comment
    :rtype: str
    """
    quote = ""
    for index, char in enumerate(line):
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char == "#" or (line.startswith("//", index) and (index == 0 or line[index - 1].isspace())):
            return line[:index]
    return line


def _own_store(config: str, store: Path) -> tuple[str, bool]:
    """``config`` with every JetStream store it names, outside comments, made ``store``.

    The per-test configurations name the same store (``/tmp/js-store``), and nats-server refuses ``-sd``
    beside a configured one, so a named store is rewritten rather than overridden.

    :param config: the server configuration
    :ptype config: str
    :param store: this server's own store directory
    :ptype store: Path
    :return: the configuration, and whether it named a store
    :rtype: tuple[str, bool]
    """
    named = False
    lines: list[str] = []
    for line in config.splitlines(keepends=True):
        code = _code_of(line)
        rewritten, count = _STORE_DIR.subn(f'store_dir: "{store}"', code)
        named = named or count > 0
        lines.append(rewritten + line[len(code) :])
    return "".join(lines), named


_NATS_TAG = re.compile(r"(?:docker\.io/)?(?:library/)?nats:(\d+\.\d+\.\d+)(?:-alpine)?")

#: attempts at a free port before a Postgres start gives up, when another process keeps taking the one picked
_PORT_ATTEMPTS = 5
_START_TIMEOUT_S = 60.0
_STOP_TIMEOUT_S = 15.0


def _services_mode() -> str:
    """which way services start: ``process`` or ``docker``.

    :return: ``process`` under ``THREETEARS_TEST_SERVICES=process``, else ``docker``
    :rtype: str
    :raises ValueError: the variable names a mode that does not exist
    """
    mode = os.environ.get(_SERVICES_ENV, "")
    if mode == _PROCESS:
        return _PROCESS
    if mode == "":
        return "docker"
    raise ValueError(f"{_SERVICES_ENV}={mode!r}: the only mode is {_PROCESS!r} (unset uses testcontainers)")


def require_services(reason: str) -> NoReturn:
    """stop a test whose service is not there: skip it, or fail it under ``THREETEARS_REQUIRE_SERVICES=1``.

    The pool's integration suite sets the flag, because there a skip would read as a pass: every
    service it names is meant to be in the image.

    :param reason: what is missing, and where it was looked for
    :ptype reason: str
    :return: never
    :rtype: NoReturn
    """
    if os.environ.get(_REQUIRE_ENV) == "1":
        pytest.fail(f"{reason} ({_REQUIRE_ENV}=1 makes a missing service a failure, not a skip)", pytrace=False)
    pytest.skip(reason)


@dataclass(frozen=True, slots=True)
class RunningNats:
    """a nats-server that :func:`running_nats` started.

    :param uri: the ``nats://`` URI it serves clients on
    :ptype uri: str
    :param cluster_url: the ``nats://`` URL of its cluster listener, or None when it has none (or runs
        in a container, whose cluster port is not published)
    :ptype cluster_url: str | None
    """

    uri: str
    cluster_url: str | None
    _lame_duck: Callable[[], None] = field(repr=False)

    def enter_lame_duck(self) -> None:
        """put the server in lame-duck mode, as a rolling restart does: it stops accepting clients
        and closes the ones it has over its lame-duck duration, then exits.

        :return: None
        :rtype: None
        """
        self._lame_duck()


# --------------------------------------------------------------------------------------------------
# process mode: owner directories, the orphan sweep, child processes
# --------------------------------------------------------------------------------------------------


class _ProcessServices:
    """this process's share of ``/tmp/threetears-svc``: its owner directory and its Postgres templates."""

    def __init__(self) -> None:
        """start with no directory: the first service start makes it."""
        self.lock = threading.Lock()
        self.owner: Path | None = None
        self.owner_pid = 0
        self.templates: dict[int, Path] = {}


_STATE = _ProcessServices()


def _start_time(pid: int) -> str | None:
    """the kernel's start time of ``pid`` (``/proc/<pid>/stat`` field 22), or None when no live process has it.

    A zombie counts as gone: its pid is still taken, but it runs nothing.

    :param pid: the process id
    :ptype pid: int
    :return: the start time in clock ticks since boot, as written, or None
    :rtype: str | None
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except FileNotFoundError, ProcessLookupError:
        # NOSILENT: no /proc entry is the answer this asks for: no such process
        return None
    fields = stat.rsplit(")", 1)[1].split()
    if fields[0] in ("Z", "X"):
        return None
    return fields[19]


def _remove_tree(path: Path) -> None:
    """remove ``path`` and everything under it; a part already gone (another sweep took it) is fine.

    :param path: the directory
    :ptype path: Path
    :return: None
    :rtype: None
    """

    def gone_already(_function: Callable[..., object], _path: str, exc: BaseException) -> None:
        if not isinstance(exc, FileNotFoundError):
            raise exc

    shutil.rmtree(path, onexc=gone_already)


def _owner_alive(directory: Path, pid: int) -> bool:
    """whether the test process that owns ``directory`` still runs.

    :param directory: an owner directory
    :ptype directory: Path
    :param pid: the pid its name records
    :ptype pid: int
    :return: True while that very process (same pid, same start time) runs
    :rtype: bool
    """
    started = _start_time(pid)
    if started is None:
        return False
    try:
        recorded = (directory / "owner").read_text(encoding="ascii").strip()
    except FileNotFoundError:
        # NOSILENT: an owner that is still writing its file is alive, which the live pid says already
        return True
    return recorded == started


def _sweep_orphans() -> None:
    """stop the servers of every owner directory whose test process is gone, and remove the directory.

    A server is killed only while its pid still names the process that was recorded (same start
    time), so a pid the kernel has since handed to something else is left alone.

    :return: None
    :rtype: None
    """
    for directory in _SERVICE_ROOT.iterdir():
        name = _OWNER_NAME.fullmatch(directory.name)
        if name is None or directory == _STATE.owner:
            continue
        try:
            _sweep_one(directory, int(name.group(1)))
        except Exception as exc:  # noqa: BLE001 - contained: one bad orphan must not fail an unrelated test
            contain(exc, log=log, what=f"sweeping the orphaned test services in {directory}")


def _sweep_one(directory: Path, owner_pid: int) -> None:
    """stop the servers ``directory`` recorded and remove it, unless its owner still runs.

    :param directory: an owner directory other than this process's
    :ptype directory: Path
    :param owner_pid: the pid its name records
    :ptype owner_pid: int
    :return: None
    :rtype: None
    """
    if _owner_alive(directory, owner_pid):
        return
    try:
        recorded = (directory / "pids").read_text(encoding="ascii").split("\n")
    except FileNotFoundError:
        # NOSILENT: an owner that never started a server (or another sweep removed it) left none to stop
        recorded = []
    for line in recorded:
        if not line.strip():
            continue
        pid, started = line.split()
        if _start_time(int(pid)) == started:
            try:
                os.kill(int(pid), signal.SIGKILL)
            except ProcessLookupError:
                # NOSILENT: it exited between the check and the kill, which is the outcome wanted
                pass
            log.warning(
                "killed an orphaned test service",
                extra={"extra_data": {"pid": int(pid), "owner_dir": str(directory)}},
            )
    _remove_tree(directory)


def _remove_owner(owner: Path, pid: int) -> None:
    """remove this process's owner directory (its Postgres templates) as the process exits.

    Its servers have stopped by then, each with its fixture. A forked child inherits this exit hook
    but not the directory, so it does nothing there. A removal that fails is contained: the next
    start in the container sweeps the directory once this process is gone.

    :param owner: the owner directory
    :ptype owner: Path
    :param pid: the process that made it
    :ptype pid: int
    :return: None
    :rtype: None
    """
    if os.getpid() != pid:
        return
    try:
        _remove_tree(owner)
    except Exception as exc:  # noqa: BLE001 - contained: the sweep removes it later
        contain(exc, log=log, what=f"removing the test services' owner directory {owner}")


def _own_service_root() -> None:
    """make ``/tmp/threetears-svc`` this user's private directory, or refuse one that is not.

    The sweep kills the pids the directories under it record, so a root another user could write
    to would let them name any of this user's processes.

    :return: None
    :rtype: None
    :raises RuntimeError: the root is a symlink, not a directory, or another user's
    """
    try:
        _SERVICE_ROOT.mkdir(mode=0o700)
    except FileExistsError:
        # NOSILENT: an existing root is checked below, which is the point
        pass
    found = os.lstat(_SERVICE_ROOT)
    if stat.S_ISLNK(found.st_mode) or not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid():
        raise RuntimeError(
            f"{_SERVICE_ROOT} must be a directory of this user's (uid {os.getuid()}), not a symlink or another "
            f"user's (mode {stat.filemode(found.st_mode)}, uid {found.st_uid}); remove it, and the next start makes it"
        )
    if stat.S_IMODE(found.st_mode) != 0o700:
        os.chmod(_SERVICE_ROOT, 0o700)


def _service_dir(kind: str) -> Path:
    """a fresh directory for one service, under this process's owner directory; sweeps orphans first.

    :param kind: the service, for the directory's name (``pg``, ``nats``, ``s3``)
    :ptype kind: str
    :return: the new directory
    :rtype: Path
    """
    # the servers it starts inherit this process's limit (threetears.core.testing.open_files)
    raise_open_files()
    with _STATE.lock:
        _own_service_root()
        if _STATE.owner is None or _STATE.owner_pid != os.getpid():
            pid = os.getpid()
            owner = _SERVICE_ROOT / f"{pid}-{secrets.token_hex(6)}"
            owner.mkdir(mode=0o700)
            # written whole, then renamed into place: a sweep never reads a half-written start time
            # and takes a live owner for a dead one
            (owner / "owner.tmp").write_text(f"{_start_time(pid)}\n", encoding="ascii")
            os.replace(owner / "owner.tmp", owner / "owner")
            _STATE.owner, _STATE.owner_pid, _STATE.templates = owner, pid, {}
            atexit.register(_remove_owner, owner, pid)
        _sweep_orphans()
        return Path(tempfile.mkdtemp(prefix=f"{kind}-", dir=_STATE.owner))


def _spawn(
    argv: list[str], *, log_path: Path, env: dict[str, str] | None = None, pass_fds: tuple[int, ...] = ()
) -> subprocess.Popen[bytes]:
    """start a server as a child in its own session, its output in ``log_path``, and record it for the sweep.

    :param argv: the command
    :ptype argv: list[str]
    :param log_path: where its stdout and stderr go
    :ptype log_path: Path
    :param env: its environment, or None for this process's
    :ptype env: dict[str, str] | None
    :param pass_fds: descriptors it inherits
    :ptype pass_fds: tuple[int, ...]
    :return: the child
    :rtype: subprocess.Popen[bytes]
    """
    assert _STATE.owner is not None, "a service directory comes first"
    with log_path.open("ab") as out:
        child = subprocess.Popen(  # noqa: S603 - argv is built here from fixed binaries
            argv,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
            pass_fds=pass_fds,
        )
    with _STATE.lock, (_STATE.owner / "pids").open("a", encoding="ascii") as pids:
        pids.write(f"{child.pid} {_start_time(child.pid)}\n")
    return child


def _stop(child: subprocess.Popen[bytes], stop_signal: signal.Signals) -> None:
    """stop a server: ``stop_signal``, then a kill once :data:`_STOP_TIMEOUT_S` passes.

    :param child: the server
    :ptype child: subprocess.Popen[bytes]
    :param stop_signal: the signal that shuts it down cleanly
    :ptype stop_signal: signal.Signals
    :return: None
    :rtype: None
    """
    if child.poll() is not None:
        return
    try:
        child.send_signal(stop_signal)
        child.wait(timeout=_STOP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        log.warning("a test service ignored its stop signal; killing it", extra={"extra_data": {"pid": child.pid}})
        child.kill()
        child.wait(timeout=_STOP_TIMEOUT_S)


def _tail(path: Path, lines: int = 30) -> str:
    """the last ``lines`` lines of a server's log, for a failure message.

    :param path: the log
    :ptype path: Path
    :param lines: how many
    :ptype lines: int
    :return: the lines, or a note that there is no log
    :rtype: str
    """
    if not path.exists():
        return "(no log)"
    return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])


@contextlib.contextmanager
def _teardown(directory: Path, what: str) -> Iterator[None]:
    """remove a service's directory once the block (the server's stop) is done, whatever it raised.

    A failure to remove it is contained, not raised: the server is already stopped, and the next
    sweep cannot take a live owner's directory, so it is logged where the run shows it.

    :param directory: the service's directory
    :ptype directory: Path
    :param what: the service, for the log
    :ptype what: str
    :yield: nothing
    :rtype: Iterator[None]
    """
    try:
        yield
    finally:
        try:
            _remove_tree(directory)
        except Exception as exc:  # noqa: BLE001 - contained: teardown must not mask the test's own outcome
            contain(exc, log=log, what=f"removing the {what} test service's directory {directory}")


class _OffTheLoop[T](contextlib.AbstractContextManager[T]):
    """a service's context manager whose start and stop run on a thread of its own, never the caller's.

    An async fixture enters a service's block on its event loop's thread, and a start is work that thread would
    otherwise do on the loop: forking the test process for ``initdb`` and each server (a copy of a large heap's page
    tables), reading their output, copying the template cluster, polling the log. One Postgres start held a pool
    test's loop 0.31 s of CPU in one turn (``_run_checked``, ``_postgres_process``; past
    :mod:`threetears.core.testing.loop_stall`'s limit, 2026-11-26). On the thread the loop's thread only waits. A sync
    caller (a session fixture) waits the same way, with nothing else to run.

    One thread for the whole block, alive from the start to the end of the stop: the servers are forked on it, and
    a server may end with the thread that forked it (Linux's parent-death signal names the forking thread, not the
    process). A YugabyteDB cluster started on a thread that ended once the start returned was gone by the first
    statement, every test's connection closed by an administrator command (pool, 2026-11-26).
    """

    def __init__(self, inner: contextlib.AbstractContextManager[T]) -> None:
        self._inner = inner
        self._thread: concurrent.futures.ThreadPoolExecutor | None = None

    def __enter__(self) -> T:
        self._thread = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-service")
        try:
            return self._thread.submit(self._inner.__enter__).result()
        except BaseException:
            self._thread.shutdown(wait=True)
            self._thread = None
            raise

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> bool | None:
        thread = self._thread
        assert thread is not None, "a service's block ends only after it began"
        self._thread = None
        try:
            return thread.submit(self._inner.__exit__, exc_type, exc, tb).result()
        finally:
            thread.shutdown(wait=True)


def _free_port() -> int:
    """a TCP port on 127.0.0.1 that nothing listens on at this moment.

    :return: the port
    :rtype: int
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


# --------------------------------------------------------------------------------------------------
# Postgres
# --------------------------------------------------------------------------------------------------


def _postgres_major(image: str) -> int:
    """the Postgres major an image tag names: ``pgvector/pgvector:pg16``, ``pgvector/pgvector:1.0.0-pg16@sha256:...``
    and ``postgres:16-alpine`` are 16.

    :param image: the image the test asked for
    :ptype image: str
    :return: the major
    :rtype: int
    """
    found = re.fullmatch(
        r"(?:[\w.-]+/)*(?:postgres|pgvector):(?:[\d.]+-)?(?:pg)?(\d+)(?:[.-][\w.-]*)?(?:@sha256:[0-9a-f]{64})?", image
    )
    if found is None:
        pytest.fail(
            f"process-mode Postgres stands in for postgres:<major> and pgvector/pgvector:pg<major> images; "
            f"{image!r} is neither",
            pytrace=False,
        )
    return int(found.group(1))


def _postgres_bin(major: int) -> Path:
    """the directory holding Postgres ``major``'s server binaries, or the missing-service stop.

    :param major: the Postgres major
    :ptype major: int
    :return: the ``bin`` directory
    :rtype: Path
    """
    bin_dir = _PG_ROOT / str(major) / "bin"
    if not (bin_dir / "postgres").is_file() or not (bin_dir / "initdb").is_file():
        require_services(
            f"Postgres {major} is not installed here ({bin_dir}/postgres): process-mode services start "
            f"Postgres from the testament image's PGDG packages"
        )
    return bin_dir


def _run_checked(argv: list[str], *, what: str, stdin: str | None = None) -> None:
    """run a setup command to completion; fail with its output if it fails.

    :param argv: the command
    :ptype argv: list[str]
    :param what: what it does, for the failure
    :ptype what: str
    :param stdin: text for its standard input
    :ptype stdin: str | None
    :return: None
    :rtype: None
    :raises RuntimeError: the command exited non-zero
    """
    done = subprocess.run(  # noqa: S603 - argv is built here from fixed binaries
        argv, input=stdin, capture_output=True, text=True, timeout=_START_TIMEOUT_S, check=False
    )
    if done.returncode != 0:
        raise RuntimeError(f"{what} failed (exit {done.returncode}): {argv}\n{done.stdout}\n{done.stderr}")


def _postgres_template(major: int) -> Path:
    """this process's initdb'd Postgres ``major`` cluster, with the ``test`` database, made on first use.

    :param major: the Postgres major
    :ptype major: int
    :return: the cluster's data directory, which each start copies
    :rtype: Path
    """
    bin_dir = _postgres_bin(major)
    with _STATE.lock:
        cached = _STATE.templates.get(major)
        if cached is not None:
            return cached
        assert _STATE.owner is not None, "a service directory comes first"
        data = _STATE.owner / f"pg{major}-template"
        password = _STATE.owner / f"pg{major}-password"
        password.write_text(f"{_PG_PASSWORD}\n", encoding="ascii")
        try:
            _initdb(bin_dir, data, password, major)
        except BaseException:
            # a half-made cluster would make every later start in this process fail on a non-empty directory
            if data.exists():
                _remove_tree(data)
            raise
        _STATE.templates[major] = data
        return data


def _initdb(bin_dir: Path, data: Path, password: Path, major: int) -> None:
    """initdb a cluster into ``data`` and create the ``test`` database in it.

    :param bin_dir: Postgres ``major``'s binaries
    :ptype bin_dir: Path
    :param data: the data directory to make
    :ptype data: Path
    :param password: a file holding the ``test`` user's password
    :ptype password: Path
    :param major: the Postgres major, for failures
    :ptype major: int
    :return: None
    :rtype: None
    """
    _run_checked(
        [
            str(bin_dir / "initdb"),
            "-D",
            str(data),
            "-U",
            _PG_USER,
            f"--pwfile={password}",
            "--auth-local=trust",
            "--auth-host=scram-sha-256",
            f"--locale={_PG_LOCALE}",
            "--encoding=UTF8",
            "--no-sync",
            "--no-instructions",
        ],
        what=f"initdb (Postgres {major})",
    )
    # the database the URL names, as the image's POSTGRES_DB makes it
    _run_checked(
        [str(bin_dir / "postgres"), "--single", "-D", str(data), "-c", "fsync=off", "postgres"],
        what=f"creating the {_PG_DATABASE} database (Postgres {major})",
        stdin=f"CREATE DATABASE {_PG_DATABASE};\n",
    )


def _await_postgres(child: subprocess.Popen[bytes], log_path: Path) -> bool:
    """wait until the server says it accepts connections.

    :param child: the server
    :ptype child: subprocess.Popen[bytes]
    :param log_path: its log
    :ptype log_path: Path
    :return: True once ready; False when it exited because its port was taken (another start may retry)
    :rtype: bool
    """
    deadline = time.monotonic() + _START_TIMEOUT_S
    while True:
        said = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
        if "ready to accept connections" in said:
            return True
        if child.poll() is not None:
            if "Address already in use" in said:
                return False
            pytest.fail(f"Postgres exited (code {child.returncode}) before it was ready:\n{_tail(log_path)}")
        if time.monotonic() > deadline:
            _stop(child, signal.SIGQUIT)
            pytest.fail(f"Postgres was not ready within {_START_TIMEOUT_S:.0f}s:\n{_tail(log_path)}")
        time.sleep(0.05)


@contextlib.contextmanager
def _postgres_process(image: str) -> Iterator[str]:
    """a Postgres server as a child process, standing in for ``image``; yields its URL.

    :param image: the image the test asked for, which names the major
    :ptype image: str
    :yield: the ``postgresql://`` URL
    :rtype: Iterator[str]
    """
    major = _postgres_major(image)
    _postgres_bin(major)
    directory = _service_dir("pg")
    with _teardown(directory, f"Postgres {major}"):
        template = _postgres_template(major)
        bin_dir = _PG_ROOT / str(major) / "bin"
        data = directory / "data"
        shutil.copytree(template, data, symlinks=True)
        for attempt in range(_PORT_ATTEMPTS):
            log_path = directory / f"postgres-{attempt}.log"
            port = _free_port()
            argv = [str(bin_dir / "postgres"), "-D", str(data), "-c", f"port={port}"]
            argv += ["-c", f"unix_socket_directories={directory}"]
            for setting in _PG_SETTINGS:
                argv += ["-c", setting]
            child = _spawn(argv, log_path=log_path)
            try:
                ready = _await_postgres(child, log_path)
            except BaseException:
                _stop(child, signal.SIGQUIT)
                raise
            if ready:
                break
        else:
            pytest.fail(f"Postgres {major} found no free port in {_PORT_ATTEMPTS} tries:\n{_tail(log_path)}")
        try:
            yield f"postgresql://{_PG_USER}:{_PG_PASSWORD}@127.0.0.1:{port}/{_PG_DATABASE}"
        finally:
            # SIGINT is Postgres's fast shutdown: it ends every session and stops
            _stop(child, signal.SIGINT)


@contextlib.contextmanager
def _postgres_container(image: str) -> Iterator[str]:
    """a Postgres testcontainer running ``image``; yields its asyncpg-compatible URL.

    :param image: the image
    :ptype image: str
    :yield: the ``postgresql://`` URL (testcontainers' ``postgresql+psycopg2://`` normalised)
    :rtype: Iterator[str]
    """
    if not check_docker_available():
        require_services("Docker not available")
    stagger_container_start()

    from testcontainers.community.postgres import PostgresContainer  # noqa: PLC0415

    with PostgresContainer(image) as container:
        raw_url = container.get_connection_url()
        normalised = raw_url
        if normalised.startswith("postgresql+psycopg2://"):
            normalised = normalised.replace(
                "postgresql+psycopg2://",
                "postgresql://",
                1,
            )
        yield normalised


def running_postgres(image: str) -> contextlib.AbstractContextManager[str]:
    """a Postgres server for the block: a child process in process mode, else a testcontainer of ``image``.

    In process mode ``image`` names only the major (``pgvector/pgvector:pg16``, ``postgres:16``): the
    server is the image's PGDG Postgres of that major, which carries pgvector either way.

    :param image: the docker image the server stands for
    :ptype image: str
    :return: a context manager yielding the server's ``postgresql://`` URL
    :rtype: contextlib.AbstractContextManager[str]
    """
    if _services_mode() == _PROCESS:
        return _OffTheLoop(_postgres_process(image))
    return _OffTheLoop(_postgres_container(image))


# --------------------------------------------------------------------------------------------------
# YugabyteDB
# --------------------------------------------------------------------------------------------------

#: the YugabyteDB release the process-mode cluster is: the one production runs, copied into the testament image from
#: the ``yugabytedb/yugabyte`` image of this tag (docker/testament.Dockerfile, pinned by digest there;
#: tests/enforcement/test_testament_image_services.py holds the two to one release)
_YB_VERSION: Final = "2026.1.0.0-b118"
_YB_ROOT = Path("/opt/yugabyte")
_YB_USER = "yugabyte"
#: YSQL authentication is on, as in production (a local ``yugabyted`` runs without it): the cluster's superuser's
#: password is the one YugabyteDB gives it, and a client must give it. A wrong password is refused, as on the pool's
#: Postgres (scram), which a test of a refused password needs (test_pool_startup_survives_stalled_connects.py).
_YB_PASSWORD = "yugabyte"  # noqa: S105 - the throwaway password YugabyteDB gives its superuser
#: the database the URL names, made at start as the Postgres template's ``test`` is, so a test never works in the
#: cluster's own ``yugabyte`` database
_YB_DATABASE = "test"
#: every port a cluster listens on, each on the cluster's own loopback address: master RPC and web, tserver RPC and
#: web, YSQL, YCQL, and the YSQL and YCQL metrics servers
_YB_PORTS: Final[tuple[int, ...]] = (7100, 7000, 9100, 9000, 5433, 9042, 13000, 12000)
_YB_MASTER_PORT = 7100
_YB_TSERVER_PORT = 9100
_YB_YSQL_PORT = 5433
_YB_YCQL_PORT = 9042
#: what each server may hold. A runner takes a few of the suite's batches at once (``max_batches_per_runner``), each
#: with a cluster of its own; unbounded, each would size itself to the host's whole memory. A test process's
#: single-node cluster measured about 0.7 GB resident (2026-11-16, 2026.1.0.0-b118): these are its ceilings.
_YB_MASTER_MEMORY = 1 << 30
_YB_TSERVER_MEMORY = 2 << 30
#: the share of the tablet server's memory held for tablets' own overheads, which sets how many tablets the cluster
#: takes (1462 a GiB of it, the pinned release's ``tablet_replicas_per_gib_limit``). Its recommended share at this
#: memory is 10%, a ceiling of 292 tablet replicas, which the root integration suite's one migrated schema (every
#: package's tables, a tablet each and a tablet an index) passed (2026-11-26: "the total running tablet replica count
#: (293) [would] exceed the safe system maximum (292)" at ``datasource_columns``, every YugabyteDB rewrite proof
#: erroring at its setup). Measured once built (yb_local_tablets, the same day): 299 replicas, 286 of the schema's and
#: 13 of the system's. 20% is a ceiling of 584 within the same memory limit; YugabyteDB's own estimate a tablet (about
#: 0.7 MB) still holds for each.
_YB_TABLET_OVERHEAD_PERCENT = 20
#: a fresh cluster's start, master to first YSQL statement, took about 7 s alone; a runner's other batches slow it
_YB_START_TIMEOUT_S = 180.0
#: the settings ``yugabyted start`` gave the local YugabyteDB every earlier proof ran on (the integ095-yb container,
#: ``yugabyted start --tserver_flags=ysql_enable_packed_row=true,max_clock_skew_usec=5000000
#: --master_flags=max_clock_skew_usec=5000000``), read from its servers' command lines: one tablet per table (plans and
#: budgets depend on it), read committed, the memory defaults for YSQL, the clock-skew allowance
_YB_COMMON_FLAGS: Final[tuple[str, ...]] = (
    "--yb_num_shards_per_tserver=1",
    "--ysql_num_shards_per_tserver=1",
    "--yb_enable_read_committed_isolation=true",
    "--max_clock_skew_usec=5000000",
    "--use_memory_defaults_optimized_for_ysql=true",
    "--callhome_enabled=false",
    # the server exits when the test process does, as yugabyted's do when it does
    "--stop_on_parent_termination",
    "--undefok=stop_on_parent_termination",
)
#: tcmalloc's line saying whether its per-CPU caches run
_PER_CPU_LINE = re.compile(r"TCMalloc per cpu caches active: (\d+)")


def yugabyte_master_argv(address: str, data: Path) -> list[str]:
    """the master's command line: a one-node cluster's only master, on ``address``.

    :param address: the cluster's loopback address
    :ptype address: str
    :param data: its data directory
    :ptype data: Path
    :return: the command
    :rtype: list[str]
    """
    return [
        str(_YB_ROOT / "bin" / "yb-master"),
        f"--fs_data_dirs={data}",
        f"--master_addresses={address}:{_YB_MASTER_PORT}",
        f"--rpc_bind_addresses={address}:{_YB_MASTER_PORT}",
        f"--webserver_interface={address}",
        "--replication_factor=1",
        "--enforce_tablet_replica_limits=true",
        "--split_respects_tablet_replica_limits=true",
        f"--memory_limit_hard_bytes={_YB_MASTER_MEMORY}",
        *_YB_COMMON_FLAGS,
    ]


def yugabyte_tserver_argv(address: str, data: Path) -> list[str]:
    """the tablet server's command line, serving YSQL on ``address``:5433.

    :param address: the cluster's loopback address
    :ptype address: str
    :param data: its data directory
    :ptype data: Path
    :return: the command
    :rtype: list[str]
    """
    return [
        str(_YB_ROOT / "bin" / "yb-tserver"),
        f"--fs_data_dirs={data}",
        f"--tserver_master_addrs={address}:{_YB_MASTER_PORT}",
        f"--rpc_bind_addresses={address}:{_YB_TSERVER_PORT}",
        f"--webserver_interface={address}",
        "--start_pgsql_proxy",
        f"--pgsql_proxy_bind_address={address}:{_YB_YSQL_PORT}",
        f"--cql_proxy_bind_address={address}:{_YB_YCQL_PORT}",
        "--start_redis_proxy=false",
        "--ysql_enable_packed_row=true",
        "--ysql_pg_conf_csv=yb_enable_cbo=on",
        "--ysql_enable_auth=true",
        f"--memory_limit_hard_bytes={_YB_TSERVER_MEMORY}",
        f"--tablet_overhead_size_percentage={_YB_TABLET_OVERHEAD_PERCENT}",
        *_YB_COMMON_FLAGS,
    ]


def _random_loopback() -> str:
    """a loopback address other than 127.0.0.1, at random (Linux routes all of 127/8 to the loopback device).

    :return: the address
    :rtype: str
    """
    return f"127.{secrets.randbelow(254) + 1}.{secrets.randbelow(256)}.{secrets.randbelow(254) + 1}"


def ports_free(address: str, ports: tuple[int, ...] = _YB_PORTS) -> bool:
    """whether nothing listens on any of ``ports`` at ``address`` at this moment.

    :param address: the address
    :ptype address: str
    :param ports: the ports
    :ptype ports: tuple[int, ...]
    :return: True when every port binds
    :rtype: bool
    """
    for port in ports:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind((address, port))
            except OSError:
                # NOSILENT: a port that will not bind is the answer asked for
                return False
    return True


def yugabyte_address(pick: Callable[[], str] = _random_loopback, free: Callable[[str], bool] = ports_free) -> str:
    """a loopback address of a cluster's own: its every port free there.

    A cluster's servers each listen on fixed ports (the master's 7100, YSQL's 5433, ...); one address per cluster
    gives two clusters in one container (two batches) no port to share, with every port where YugabyteDB puts it.

    :param pick: draws a candidate address
    :ptype pick: Callable[[], str]
    :param free: whether every cluster port is free at an address
    :ptype free: Callable[[str], bool]
    :return: the address
    :rtype: str
    """
    for _ in range(_PORT_ATTEMPTS * 4):
        address = pick()
        if free(address):
            return address
    pytest.fail(f"no loopback address with YugabyteDB's ports {_YB_PORTS} free in {_PORT_ATTEMPTS * 4} tries")


def per_cpu_caches_off(log_path: Path) -> bool | None:
    """whether a server's log says tcmalloc's per-CPU caches are off; None when it has not said.

    :param log_path: the server's INFO log
    :ptype log_path: Path
    :return: True when off, False when on, None when the log has no such line (yet)
    :rtype: bool | None
    """
    if not log_path.exists():
        return None
    found = _PER_CPU_LINE.search(log_path.read_text(encoding="utf-8", errors="replace"))
    return None if found is None else found.group(1) == "0"


def _yugabyte_answers(url: str) -> bool:
    """whether the cluster at ``url``'s address takes a YSQL statement, making the URL's database on the first that
    does; False while it does not yet.

    :param url: the URL the cluster will be reached at
    :ptype url: str
    :return: True once the database is there
    :rtype: bool
    """
    admin = url.rsplit("/", 1)[0] + f"/{_YB_USER}"

    async def make() -> None:
        conn = await asyncpg.connect(admin, timeout=10)
        try:
            if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", _YB_DATABASE):
                await conn.execute(f"CREATE DATABASE {_YB_DATABASE}")
        finally:
            await conn.close()

    try:
        # on a thread of its own, so a session fixture asks it whether or not an event loop runs
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(asyncio.run, make()).result()
    except OSError, asyncpg.PostgresError, asyncpg.InterfaceError, TimeoutError:
        # NOSILENT: a cluster still starting refuses or fails its first statements; the caller waits and asks again
        return False
    return True


def _await_yugabyte(servers: dict[str, tuple[subprocess.Popen[bytes], Path]], url: str) -> None:
    """wait until the cluster takes statements and has its database, and its servers run no per-CPU caches.

    :param servers: each server's process and INFO log, by name
    :ptype servers: dict[str, tuple[subprocess.Popen[bytes], Path]]
    :param url: the URL the cluster will be reached at
    :ptype url: str
    :return: None
    :rtype: None
    """
    deadline = time.monotonic() + _YB_START_TIMEOUT_S
    while True:
        for name, (child, log_path) in servers.items():
            if child.poll() is not None:
                pytest.fail(
                    f"YugabyteDB's {name} exited (code {child.returncode}) before the cluster was ready:\n"
                    f"{_tail(log_path)}"
                )
        if _yugabyte_answers(url):
            break
        if time.monotonic() > deadline:
            logs = "\n".join(f"--- {name}\n{_tail(log_path)}" for name, (_, log_path) in servers.items())
            pytest.fail(f"YugabyteDB was not ready within {_YB_START_TIMEOUT_S:.0f}s:\n{logs}")
        time.sleep(0.25)
    # yugabyte-db #33458: on Linux kernels from 6.19 up to 7.0.14 on arm64, YugabyteDB's tcmalloc corrupts its heap
    # through its per-CPU caches (rseq), and the tserver SIGSEGVs under ordinary writes (docs/runbook-epoch-write-cost.md).
    # In this image they are off without asking: Debian's glibc registers rseq for every thread first, and this
    # tcmalloc does not share the registration. A cluster that runs them anyway is refused, not left to crash a batch.
    for name, (_, log_path) in servers.items():
        verdict = per_cpu_caches_off(log_path)
        if verdict is not True:
            said = "says they run" if verdict is False else "never said"
            pytest.fail(
                f"YugabyteDB's {name} {said} whether tcmalloc's per-CPU caches are off ({log_path}): on some kernels "
                f"they corrupt its heap (yugabyte-db #33458), so the cluster must run without them"
            )


def _yugabyte_bin() -> None:
    """stop the test unless the image's YugabyteDB servers are here.

    :return: None
    :rtype: None
    """
    for binary in ("yb-master", "yb-tserver"):
        if not (_YB_ROOT / "bin" / binary).is_file():
            require_services(
                f"YugabyteDB is not installed here ({_YB_ROOT}/bin/{binary}): process-mode services start the "
                f"servers the testament image copies from yugabytedb/yugabyte:{_YB_VERSION}"
            )


def _stop_group(child: subprocess.Popen[bytes]) -> None:
    """stop a YugabyteDB server and every process it started (the tserver's Postgres backends): SIGTERM, then the
    group's kill.

    :param child: the server, leader of its own process group
    :ptype child: subprocess.Popen[bytes]
    :return: None
    :rtype: None
    """
    _stop(child, signal.SIGTERM)
    # NOSILENT: no process left in the group is the outcome wanted
    with contextlib.suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGKILL)


@contextlib.contextmanager
def _yugabyte_process() -> Iterator[str]:
    """a one-node YugabyteDB cluster, master and tablet server as child processes on a loopback address of its own;
    yields its URL.

    :yield: the ``postgresql://`` URL of its ``test`` database
    :rtype: Iterator[str]
    """
    _yugabyte_bin()
    directory = _service_dir("yb")
    with _teardown(directory, "YugabyteDB"):
        address = yugabyte_address()
        servers: dict[str, tuple[subprocess.Popen[bytes], Path]] = {}
        try:
            for name, argv in (
                ("master", yugabyte_master_argv(address, directory / "master")),
                ("tserver", yugabyte_tserver_argv(address, directory / "tserver")),
            ):
                (directory / name).mkdir()
                child = _spawn(argv, log_path=directory / f"{name}.out")
                servers[name] = (child, directory / name / "yb-data" / name / "logs" / f"yb-{name}.INFO")
            # prawduct:allow prawduct/credential-shape -- YugabyteDB's stock superuser password, on a throwaway loopback test cluster this helper starts
            url = f"postgresql://{_YB_USER}:{_YB_PASSWORD}@{address}:{_YB_YSQL_PORT}/{_YB_DATABASE}"
            _await_yugabyte(servers, url)
            yield url
        finally:
            # the tablet server first: its Postgres backends end with it, and the master outlives every write
            for name in ("tserver", "master"):
                if name in servers:
                    _stop_group(servers[name][0])


def running_yugabyte() -> contextlib.AbstractContextManager[str]:
    """a YugabyteDB cluster for the block, in process mode: the image's YugabyteDB (:data:`_YB_VERSION`).

    Only process mode starts one. Elsewhere a run naming YugabyteDB names its server
    (``THREETEARS_TEST_POSTGRES_URL``), so this stops the run, as
    :func:`threetears.core.testing.fixtures.check_engine` does.

    :return: a context manager yielding the cluster's ``postgresql://`` URL
    :rtype: contextlib.AbstractContextManager[str]
    """
    if _services_mode() != _PROCESS:
        pytest.exit(
            f"THREETEARS_TEST_ENGINE=yugabyte names no server: set THREETEARS_TEST_POSTGRES_URL, or run where "
            f"{_SERVICES_ENV}={_PROCESS} starts one (the pool's integration_yugabyte suite)",
            returncode=2,
        )
    return _OffTheLoop(_yugabyte_process())


# --------------------------------------------------------------------------------------------------
# NATS
# --------------------------------------------------------------------------------------------------


def _nats_binary(image: str) -> Path:
    """the nats-server binary standing in for ``image`` (``nats:<version>-alpine``).

    :param image: the image the test asked for
    :ptype image: str
    :return: the binary
    :rtype: Path
    """
    found = _NATS_TAG.fullmatch(image)
    if found is None:
        pytest.fail(
            f"process-mode NATS runs {_NATS_ROOT}/<version>/nats-server, and {image!r} names no nats:<version> release",
            pytrace=False,
        )
    server = _NATS_ROOT / found.group(1) / "nats-server"
    if not server.is_file():
        require_services(
            f"nats-server {found.group(1)} ({image}) is not installed at {server}: docker/testament.Dockerfile "
            f"installs one per version the tests pin"
        )
    return server


def _read_ports(ports_dir: Path) -> dict[str, list[str]] | None:
    """the ports file nats-server writes once it is ready, or None before it has.

    :param ports_dir: the ``--ports_file_dir``
    :ptype ports_dir: Path
    :return: the parsed file
    :rtype: dict[str, list[str]] | None
    """
    for path in ports_dir.glob("*.ports"):
        try:
            ports: dict[str, list[str]] = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            # NOSILENT: a file still being written; the next poll reads it whole
            return None
        return ports
    return None


@contextlib.contextmanager
def _nats_process(config: str | None, image: str, keep: Path | None) -> Iterator[RunningNats]:
    """a nats-server as a child process, standing in for ``image``; yields it.

    :param config: the server configuration, or None for the defaults
    :ptype config: str | None
    :param image: the image the test asked for, which names the version
    :ptype image: str
    :param keep: where its JetStream store is, when a later start is to find it again
    :ptype keep: Path | None
    :yield: the running server
    :rtype: Iterator[RunningNats]
    """
    server = _nats_binary(image)
    directory = _service_dir("nats")
    with _teardown(directory, "NATS"):
        ports_dir = directory / "ports"
        ports_dir.mkdir()
        argv = [str(server), "-a", "127.0.0.1", "-p", "-1", "-m", "-1", "--ports_file_dir", str(ports_dir)]
        argv += ["-P", str(directory / "nats.pid")]
        if config is not None:
            store = keep or directory / "jetstream"
            config, named_a_store = _own_store(config, store)
            if not named_a_store and any(re.match(r"\s*jetstream\b", _code_of(line)) for line in config.splitlines()):
                # the server's own store, never the shared default /tmp/nats/jetstream
                argv += ["-sd", str(store)]
            conf = directory / "nats.conf"
            conf.write_text(config, encoding="utf-8")
            argv += ["-c", str(conf)]
        log_path = directory / "nats.log"
        child = _spawn(argv, log_path=log_path)
        try:
            deadline = time.monotonic() + _START_TIMEOUT_S
            while (ports := _read_ports(ports_dir)) is None or not ports.get("nats"):
                if child.poll() is not None:
                    pytest.fail(f"nats-server exited (code {child.returncode}) before it was ready:\n{_tail(log_path)}")
                if time.monotonic() > deadline:
                    pytest.fail(f"nats-server was not ready within {_START_TIMEOUT_S:.0f}s:\n{_tail(log_path)}")
                time.sleep(0.02)
            clusters = ports.get("cluster") or []

            def lame_duck() -> None:
                _run_checked([str(server), "--signal", f"ldm={child.pid}"], what="nats-server --signal ldm")

            yield RunningNats(uri=ports["nats"][0], cluster_url=clusters[0] if clusters else None, _lame_duck=lame_duck)
        finally:
            _stop(child, signal.SIGTERM)


@contextlib.contextmanager
def _nats_container(config: str | None, image: str) -> Iterator[RunningNats]:
    """a nats-server testcontainer of ``image``; yields it.

    :param config: the server configuration, or None for the image's defaults
    :ptype config: str | None
    :param image: the image; with ``config``, one that carries a shell
    :ptype image: str
    :yield: the running server
    :rtype: Iterator[RunningNats]
    """
    if not check_docker_available():
        require_services("Docker not available")
    stagger_container_start()

    from threetears.core.testing.fixtures import nats_server, nats_server_uri  # noqa: PLC0415 - fixtures imports this module

    container: DockerContainer = nats_server(image, config=config)
    with container:
        container_id = container.get_wrapped_container().id
        if container_id is None:
            raise RuntimeError("the nats container started without an id, so it cannot be signalled")

        def lame_duck() -> None:
            _run_checked(
                ["docker", "exec", container_id, "nats-server", "--signal", "ldm=1"],
                what="nats-server --signal ldm in the container",
            )

        yield RunningNats(uri=nats_server_uri(container), cluster_url=None, _lame_duck=lame_duck)


def running_nats(
    config: str | None, *, image: str, keep: Path | None = None
) -> contextlib.AbstractContextManager[RunningNats]:
    """a nats-server for the block: a child process in process mode, else a testcontainer of ``image``.

    In process mode the configuration's own ``port`` and ``http`` give way to free ports, so a
    configuration written for a container (``port: 4222``) serves as it is.

    :param config: the server configuration, or None for the defaults
    :ptype config: str | None
    :param image: the ``nats:<version>-alpine`` image the server stands for
    :ptype image: str
    :param keep: a directory for its JetStream store that outlives the block, so that a later start with it is the same
        server started again; process mode alone. ``None`` gives it a store of its own, which goes with it
    :ptype keep: Path | None
    :return: a context manager yielding the running server
    :rtype: contextlib.AbstractContextManager[RunningNats]
    :raises ValueError: for a store to keep outside process mode
    """
    if _services_mode() == _PROCESS:
        return _OffTheLoop(_nats_process(config, image, keep))
    if keep is not None:
        raise ValueError("a NATS server's store is kept only in process mode: no directory is mounted in a container")
    return _OffTheLoop(_nats_container(config, image))


# --------------------------------------------------------------------------------------------------
# S3
# --------------------------------------------------------------------------------------------------

#: the bucket every S3 service is created with
_S3_BUCKET = "threetears-test-objects"


@contextlib.contextmanager
def _direct_to(host: str) -> Iterator[None]:
    """Reach ``host`` without the environment's HTTP proxy while the block runs.

    A test talks to its own server, never through an egress proxy: behind one
    (a dev container with ``HTTP_PROXY`` set), urllib, boto3 and aiobotocore all
    sent the request for the S3 container's bridge address to the proxy, which
    cannot reach it, and the fixture failed with "never answered". Adding the
    host to ``NO_PROXY`` is what every one of those clients honours.

    :param host: the server's host address
    :ptype host: str
    :yield: nothing
    :rtype: Iterator[None]
    """
    saved = {name: os.environ.get(name) for name in ("NO_PROXY", "no_proxy")}
    for name, value in saved.items():
        os.environ[name] = f"{value},{host}" if value else host
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _s3_answers(endpoint: str, *, stopped: Callable[[], bool]) -> bool:
    """wait until the S3 server at ``endpoint`` answers an HTTP request.

    Readiness is "answers an S3 call", not "the port accepts a socket". The listener binds before the
    app is ready to route, so a bare connect check hands the first real request a 502.

    :param endpoint: the server's URL
    :ptype endpoint: str
    :param stopped: whether the server has exited (a child that lost its port), polled between tries
    :ptype stopped: Callable[[], bool]
    :return: True once it answers; False when it stopped first
    :rtype: bool
    """
    import urllib.error  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415

    deadline = time.monotonic() + _START_TIMEOUT_S
    while True:
        try:
            with urllib.request.urlopen(endpoint, timeout=5) as probe:  # noqa: S310
                if probe.status < 500:
                    return True
        except urllib.error.HTTPError as exc:
            # An HTTP error IS a served response: the app is up and simply
            # dislikes a bare GET at the root, which is all this probe
            # needed to learn.
            if exc.code < 500:
                return True
        except urllib.error.URLError, OSError:
            # NOSILENT: a refused or reset connection IS the not-ready
            # signal this loop polls for. Never becoming ready is the
            # failure that matters, and it is raised at the deadline.
            pass
        if stopped():
            return False
        if time.monotonic() > deadline:
            pytest.fail(f"S3 server at {endpoint} never answered")
        time.sleep(0.2)


def _create_bucket(endpoint: str, credentials: tuple[str, str]) -> None:
    """create the test bucket on the S3 server at ``endpoint``.

    :param endpoint: the server's URL
    :ptype endpoint: str
    :param credentials: the access and secret key
    :ptype credentials: tuple[str, str]
    :return: None
    :rtype: None
    """
    import boto3  # noqa: PLC0415

    access_key, secret_key = credentials
    boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="us-east-1",
    ).create_bucket(Bucket=_S3_BUCKET)


@contextlib.contextmanager
def _s3_process(credentials: tuple[str, str]) -> Iterator[tuple[str, str]]:
    """moto's S3 server as a child process; yields (endpoint, bucket).

    :param credentials: the access and secret key
    :ptype credentials: tuple[str, str]
    :yield: the endpoint URL and the created bucket
    :rtype: Iterator[tuple[str, str]]
    """
    if importlib.util.find_spec("moto") is None:
        require_services("moto is not installed (moto[server], in the workspace's dev dependencies)")
    directory = _service_dir("s3")
    with _teardown(directory, "S3"), _direct_to("127.0.0.1"):
        log_path = directory / "moto.log"
        # The listening socket is bound here and handed to the server, which werkzeug (moto's server)
        # takes through its reloader's protocol: WERKZEUG_RUN_MAIN=true and WERKZEUG_SERVER_FD. The port
        # is this process's from before the server starts, so whatever answers on it is this server,
        # never another batch's that won a race for a port both had probed as free.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(128)
            port: int = listener.getsockname()[1]
            env = {**os.environ, "WERKZEUG_RUN_MAIN": "true", "WERKZEUG_SERVER_FD": str(listener.fileno())}
            argv = [sys.executable, "-m", "moto.server", "-H", "127.0.0.1", "-p", str(port)]
            child = _spawn(argv, log_path=log_path, env=env, pass_fds=(listener.fileno(),))
        endpoint = f"http://127.0.0.1:{port}"
        try:
            if not _s3_answers(endpoint, stopped=lambda: child.poll() is not None):
                pytest.fail(f"moto's server exited (code {child.returncode}) before it answered:\n{_tail(log_path)}")
            _create_bucket(endpoint, credentials)
            yield endpoint, _S3_BUCKET
        finally:
            _stop(child, signal.SIGTERM)


@contextlib.contextmanager
def _s3_container(credentials: tuple[str, str]) -> Iterator[tuple[str, str]]:
    """moto's S3 server in a testcontainer; yields (endpoint, bucket).

    :param credentials: the access and secret key
    :ptype credentials: tuple[str, str]
    :yield: the endpoint URL and the created bucket
    :rtype: Iterator[tuple[str, str]]
    """
    if not check_docker_available():
        require_services("Docker not available")
    stagger_container_start()

    from testcontainers.core.container import DockerContainer  # noqa: PLC0415

    with (
        DockerContainer("motoserver/moto:latest").with_exposed_ports(5000) as container,
        _direct_to(container.get_container_host_ip()),
    ):
        host = container.get_container_host_ip()
        port = container.get_exposed_port(5000)
        endpoint = f"http://{host}:{port}"
        _s3_answers(endpoint, stopped=lambda: False)
        _create_bucket(endpoint, credentials)
        yield endpoint, _S3_BUCKET


def running_s3(credentials: tuple[str, str]) -> contextlib.AbstractContextManager[tuple[str, str]]:
    """an S3-compatible server (moto) for the block, with its bucket made: a child process in process
    mode, else a testcontainer.

    :param credentials: the access and secret key it accepts
    :ptype credentials: tuple[str, str]
    :return: a context manager yielding the endpoint URL and the bucket's name
    :rtype: contextlib.AbstractContextManager[tuple[str, str]]
    """
    if _services_mode() == _PROCESS:
        return _OffTheLoop(_s3_process(credentials))
    return _OffTheLoop(_s3_container(credentials))
