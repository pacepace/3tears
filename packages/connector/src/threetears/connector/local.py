"""the socket the session's hooks talk to: one a session, named after its Claude Code process.

Claude Code starts both this program and the hooks, so its process id is what the two have in common, and no other session has it.
A hook hands over its input and gets what it is to print. The waiting hook stays until the session is to be woken, one at a time.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, Final

from threetears.observe import contain, get_logger

from threetears.connector.places import ConnectorError, run_folder
from threetears.connector.session import Session

__all__ = ["HookDoor", "ask", "claude_process"]

log = get_logger(__name__)

#: programs that may stand between Claude Code and this one
_BETWEEN: Final[frozenset[str]] = frozenset({"uv", "uvx", "sh", "bash", "dash", "zsh", "env", "3tears-connector"})

#: the longest hook input that is read: a step's holds what its tools printed
_LONGEST: Final[int] = 64 * 1024 * 1024

#: how often the waiting hook looks by itself, in seconds: what it waits for may be a time and no event
_LOOK: Final[float] = 1.0


def claude_process() -> int:
    """the Claude Code process that started this one, past any program in between.

    :return: its process id
    :rtype: int
    """
    pid = os.getppid()
    for _ in range(4):
        above, name = _process(pid)
        if name not in _BETWEEN or above <= 1:
            return pid
        pid = above
    return pid


def _process(pid: int) -> tuple[int, str]:
    """what started a process, and what it is called. ``ps`` is asked only where there is no ``/proc``: a container may lack it.

    :param pid: the process
    :ptype pid: int
    :return: its parent's id and its name; 0 and nothing when that cannot be known
    :rtype: tuple[int, str]
    """
    try:
        if Path("/proc/self").exists():
            # "pid (name) state parent ...", and a name may hold spaces and brackets
            head, _, rest = Path(f"/proc/{pid}/stat").read_text().rpartition(")")
            return int(rest.split()[1]), head.partition("(")[2]
        found = subprocess.run(  # noqa: S603 -- fixed arguments
            ["/bin/ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True, timeout=5, check=True
        ).stdout.split(None, 1)
        return int(found[0]), Path(found[1].strip()).name.lstrip("-")
    except OSError, subprocess.SubprocessError, ValueError, IndexError:
        return 0, ""


class HookDoor:
    """answers a session's hooks. See the module."""

    def __init__(
        self,
        pid: int,
        session: Session | None,
        *,
        after: Callable[[], None] = lambda: None,
        asked: Mapping[str, Callable[[], Awaitable[dict[str, Any]]]] | None = None,
        wakes: bool = True,
        keeps: bool = False,
    ) -> None:
        """answer for a session.

        :param pid: its Claude Code process
        :ptype pid: int
        :param session: the session; ``None`` for one that is no agent, whose hooks are sent away
        :ptype session: Session | None
        :param after: called when a hook may have changed something
        :ptype after: Callable[[], None]
        :param asked: what else may be asked here, by name: a person's commands ask a running session
        :ptype asked: Mapping[str, Callable[[], Awaitable[dict[str, Any]]]] | None
        :param wakes: whether the waiting hook wakes the session: not when another program hands it its messages
        :ptype wakes: bool
        :param keeps: whether the waiting hook of a session that is no agent is kept, for it may become one: when this door
            closes, the hook goes to the next, and the session can be woken
        :ptype keeps: bool
        """
        self.path = run_folder() / f"{pid}.sock"
        self._session = session
        self._after = after
        self._asked = dict(asked or {})
        self._wakes = wakes
        self._keeps = keeps
        self._waiter: asyncio.StreamWriter | None = None
        self._changed = asyncio.Event()
        self._server: asyncio.Server | None = None
        if session is not None:
            session.changed = self._changed.set

    async def open(self) -> None:
        """listen.

        :return: nothing
        :rtype: None
        """
        self.path.unlink(missing_ok=True)  # of a process that had this id before
        self._server = await asyncio.start_unix_server(self._serve, self.path, limit=_LONGEST)
        self.path.chmod(0o600)

    async def close(self) -> None:
        """listen no more.

        :return: nothing
        :rtype: None
        """
        if self._server is not None:
            self._server.close()  # which takes the socket away, unless another has put its own there
        if self._waiter is not None:
            self._waiter.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """answer one caller.

        :param reader: what it says
        :ptype reader: asyncio.StreamReader
        :param writer: what it is told
        :ptype writer: asyncio.StreamWriter
        :return: nothing
        :rtype: None
        """
        try:
            mode, size = (await reader.readline()).decode().split()
            said = await reader.readexactly(min(int(size), _LONGEST))
            if mode == "wait":
                await self._wait(json.loads(said), reader, writer)
            elif mode == "hook":
                answer = None if self._session is None else self._session.heard(json.loads(said))
                await _answer(writer, b"" if answer is None else json.dumps(answer, ensure_ascii=False).encode())
                self._settle()
            elif mode in self._asked:
                await _answer(writer, json.dumps(await self._asked[mode]()).encode())
        except (ValueError, OSError, asyncio.IncompleteReadError) as exc:
            log.info("a hook was not understood, or went away", extra={"extra_data": {"why": type(exc).__name__}})
        except Exception as exc:  # noqa: BLE001 -- recorded; the hook prints nothing and Claude goes on
            contain(exc, log=log, what="a hook could not be answered")
        finally:
            writer.close()

    def _settle(self) -> None:
        """keep what a hook changed, once it has its answer: nobody waits for the disk.

        :return: nothing
        :rtype: None
        """
        if self._session is not None:
            self._session.spool.save()
        self._after()

    async def _wait(self, event: Mapping[str, Any], reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """keep the waiting hook until the session is to be woken.

        :param event: the hook's input
        :ptype event: Mapping[str, Any]
        :param reader: its connection, which ends when it is stopped
        :ptype reader: asyncio.StreamReader
        :param writer: what it is told
        :ptype writer: asyncio.StreamWriter
        :return: nothing
        :rtype: None
        """
        session = self._session
        if session is None and self._keeps and self._waiter is None and not event.get("agent_id"):
            self._waiter = writer
            try:
                await reader.read()
            finally:
                self._waiter = None
            return
        if session is not None and not event.get("agent_id") and session.missed_start(event):
            session.heard(event)
            self._settle()
        if session is None or not self._wakes or self._waiter is not None or event.get("agent_id"):
            await _answer(writer, b"")
            return
        self._waiter = writer
        gone = asyncio.create_task(reader.read())
        try:
            while not gone.done():
                words = session.wake()
                if words is not None:
                    try:
                        await _answer(writer, words.encode())
                    except OSError:
                        session.not_woken()
                    return
                self._changed.clear()
                changed = asyncio.create_task(self._changed.wait())
                await asyncio.wait({gone, changed}, timeout=_LOOK, return_when=asyncio.FIRST_COMPLETED)
                changed.cancel()
        finally:
            gone.cancel()
            self._waiter = None
            self._settle()

    @property
    def waits(self) -> bool:
        """whether the waiting hook is here, so that the session can be woken.

        :return: whether
        :rtype: bool
        """
        return self._waiter is not None


async def _answer(writer: asyncio.StreamWriter, body: bytes) -> None:
    """answer a caller, with the length first, so that it can tell an answer from a connection that broke.

    :param writer: its connection
    :ptype writer: asyncio.StreamWriter
    :param body: the answer
    :ptype body: bytes
    :return: nothing
    :rtype: None
    """
    writer.write(f"{len(body)}\n".encode() + body)
    await writer.drain()


async def ask(path: Path, what: str) -> dict[str, Any]:
    """ask a running session's connector something.

    :param path: its socket
    :ptype path: Path
    :param what: what
    :ptype what: str
    :return: what it says
    :rtype: dict[str, Any]
    :raises ConnectorError: when none answers
    """
    try:
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(f"{what} 0\n".encode())
        size, _, body = (await reader.read()).partition(b"\n")
        writer.close()
        if int(size or -1) != len(body):
            raise ConnectorError("the connector of that session did not answer")
        found: dict[str, Any] = json.loads(body)
        return found
    except (OSError, ValueError) as exc:
        raise ConnectorError("the connector of that session is not running") from exc
