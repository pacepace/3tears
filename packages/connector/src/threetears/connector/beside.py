"""an agent's connector, whole: its server of tools, its hooks' door, its connection and what it says of itself."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Mapping
from importlib.metadata import version
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from threetears.observe import contain, get_logger

from threetears.connector.deliver import Deliverer
from threetears.connector.lasting import Lasting
from threetears.connector.link import Link, LinkState
from threetears.connector.local import HookDoor, claude_process
from threetears.connector.mcp_stdio import McpStdio
from threetears.connector.places import AgentRecord, Places
from threetears.connector.service import NotReached, Refused, Service, machine_name, read_key
from threetears.connector.session import Session
from threetears.connector.spool import Spool, State
from threetears.connector.tools import INSTRUCTIONS, TOOLS, Tools

__all__ = ["Beside"]

log = get_logger(__name__)

#: how long hooks may be silent after the session's start before the agent is told, in seconds
_SILENT: Final[float] = 30


def _log_to(path: Path) -> None:
    """write this process's log to a file of its agent's. It holds ids and codes, and never words, tokens or keys.

    :param path: the file
    :ptype path: Path
    :return: nothing
    :rtype: None
    """
    handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=1)
    handler.setFormatter(_Line())
    path.chmod(0o600)
    # httpx writes a line for every call
    handler.addFilter(lambda record: record.levelno >= logging.WARNING or not record.name.startswith("http"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


class _Line(logging.Formatter):
    """one line of JSON for each record."""

    def format(self, record: logging.LogRecord) -> str:
        """a record as a line.

        :param record: the record
        :ptype record: logging.LogRecord
        :return: the line
        :rtype: str
        """
        said = {
            "at": self.formatTime(record),
            "pid": os.getpid(),
            "level": record.levelname,
            "said": record.getMessage(),
            **getattr(record, "extra_data", {}),
        }
        if record.exc_info:
            said["failure"] = self.formatException(record.exc_info)
        return json.dumps(said, default=str)


class Beside:
    """an agent's connector."""

    def __init__(self, server: McpStdio, places: Places, agent: AgentRecord) -> None:
        """put it together.

        :param server: the session's server of tools, which offers this agent's while it runs
        :ptype server: McpStdio
        :param places: where things are kept
        :ptype places: Places
        :param agent: the agent
        :ptype agent: AgentRecord
        :raises ConnectorError: when its key or its spool cannot be used
        """

        folder = places.agent_folder(agent.agent_id)
        _log_to(folder / "connector.log")
        settings = places.settings()
        entry = os.environ.get("CLAUDE_CODE_ENTRYPOINT", "cli")
        self._headless = entry.startswith("sdk")
        handed = bool(settings.deliver_command or settings.deliver_url)
        self._session = Session(
            Spool.load(folder / "spool.json"),
            now=time.time,
            name=agent.name,
            owner=agent.owner,
            refuse_own_messages=settings.refuse_own_messages,
            attended=not self._headless and not handed,
            turn_file=folder / "turn.json",
        )
        self._service = Service(
            agent.url,
            read_key(folder / "key.pem"),
            who={"customer_id": agent.customer_id, "agent_id": agent.agent_id},
            settings=settings,
        )
        self._client: Mapping[str, Any] = MappingProxyType({})
        self._tasks = Lasting()
        self._link: Link = Link(
            agent,
            self._service,
            self._session,
            facts=self._facts,
            keep=lambda said: places.keep_agent(said),
            tasks=self._tasks,
        )
        self._asked = not self._headless or settings.headless
        if not self._asked:
            self._link.state = LinkState.NOT_ASKED
        self._deliverer = None
        if handed:
            self._deliverer = Deliverer(settings, self._session)
        self._door = HookDoor(
            claude_process(),
            self._session,
            after=self._link.tell_soon,
            asked={"status": self._status, "check": self._check, "take-over": self._take_over},
            wakes=not handed and not self._headless,
        )
        self._met = asyncio.Event()
        self._tools = Tools(self._link, warning=self._warning)
        self._server = server
        self._key = folder / "key.pem"
        self._had = self._key_now()
        self._left = asyncio.Event()

    def _key_now(self) -> tuple[int, int] | None:
        """which key the agent has on this machine now.

        :return: what tells one from another, or ``None`` for none
        :rtype: tuple[int, int] | None
        """
        try:
            found = self._key.stat()
        except FileNotFoundError:
            return None  # NOSILENT: what the return says: there is no key
        return found.st_ino, found.st_mtime_ns

    async def offer(self) -> None:
        """have the server offer what this agent can do.

        :return: nothing
        :rtype: None
        """
        words = INSTRUCTIONS.replace("{name}", self._link.agent.name)
        await self._server.offer(words, TOOLS, self._tools.call, met=self._meet)

    def _meet(self, client: Mapping[str, Any]) -> None:
        """the client said who it is: connect.

        :param client: what it said
        :ptype client: Mapping[str, Any]
        :return: nothing
        :rtype: None
        """
        self._client = MappingProxyType(dict(client))
        self._session.version = str(client.get("version") or "")
        self._met.set()

    def _facts(self) -> dict[str, Any]:
        """what people are shown of this session.

        :return: the facts
        :rtype: dict[str, Any]
        """

        return {
            "machine": machine_name(),
            "folder": Path.cwd().name[:100],
            "session": self._session.session_id or os.environ.get("CLAUDE_CODE_SESSION_ID"),
            "client": f"{self._client.get('name', '')} {self._client.get('version', '')}".strip()[:100],
            "connector": version("3tears-connector"),
            "state": self._session.state,
        }

    async def run(self, serving: asyncio.Task[None]) -> None:
        """run until the session ends, or this machine is not the agent's any more.

        :param serving: the server of tools, which ends with the session
        :ptype serving: asyncio.Task[None]
        :return: nothing
        :rtype: None
        """
        await self._door.open()
        self._tasks.start("looking for what no hook tells of", self._tick)
        self._tasks.start("the connection to the service", self._connect)
        if self._deliverer is not None:
            self._tasks.start("handing messages to the program that takes them", self._deliverer.run)
        left = asyncio.create_task(self._left.wait())
        try:
            await asyncio.wait([serving, left], return_when=asyncio.FIRST_COMPLETED)
        finally:
            left.cancel()
            try:
                await self._last_words()
            except Exception as exc:  # noqa: BLE001 -- recorded; the claim is ended all the same
                contain(exc, log=log, what="the end of the session could not be told")
            finally:
                await self._tasks.end()
                await self._link.end()
                await self._service.close()

    async def _last_words(self) -> None:
        """tell how the session's turn ended, and what else the service does not know yet.

        :return: nothing
        :rtype: None
        """
        await self._door.close()
        if self._session.turn is not None:  # it was ended in the middle of one
            self._session.heard({"hook_event_name": "SessionEnd"})
        if self._key.exists():
            self._session.spool.save()
        self._link.tell_soon()
        until = time.monotonic() + 3  # what is left then goes with the agent's next session
        while self._session.spool.outgoing and self._service.claim is not None and time.monotonic() < until:
            await asyncio.sleep(0.05)

    async def _connect(self) -> None:
        """connect once the client is there.

        :return: nothing
        :rtype: None
        """
        await self._met.wait()
        if self._asked:
            await self._link.run()

    async def _tick(self) -> None:
        """look once a second at what no hook tells of: Esc, and a message that landed.

        :return: nothing: it runs until it is cancelled
        :rtype: None
        """
        while True:
            await asyncio.sleep(1)
            if self._key_now() != self._had:  # taken away, or another: it joined again
                self._left.set()
                return
            if self._session.look() or self._session.spool.trouble:  # what could not be written is tried again
                self._session.spool.save()
                self._session.changed()
                self._link.tell_soon()

    # ---- whether it works

    @property
    def _hooks(self) -> str:
        """whether the session's hooks run.

        :return: ``heard``, ``early``, ``silent`` (installed, and not heard) or ``not_known`` (not heard, and not installed as far
            as this process can tell)
        :rtype: str
        """
        if self._session.heard_at or self._door.waits:
            return "heard"
        if time.time() - self._session.began < _SILENT:
            return "early"
        return "silent" if os.environ.get("CLAUDE_PLUGIN_ROOT") else "not_known"

    def _warning(self) -> str | None:
        """what the agent has to know of this session.

        :return: a sentence, or ``None``
        :rtype: str | None
        """
        if self._hooks in ("silent", "not_known"):
            return (
                "Messages do not arrive by themselves in this session, as its hooks were not heard. Read them with the inbox"
                " tool, and tell your person to run `3tears-connector check`."
            )
        return None

    async def _status(self) -> dict[str, Any]:
        """how things are, for a person's command.

        :return: the facts
        :rtype: dict[str, Any]
        """
        now, items = time.time(), self._session.spool.items.values()
        return {
            "agent": self._link.agent.name,
            "agent_id": self._link.agent.agent_id,
            "link": self._link.seen[0].value,
            "says": self._link.sentence(),
            "hooks": self._hooks,
            "heard": {name: round(now - at) for name, at in self._session.heard_at.items()},
            "can_wake": self._door.waits or self._deliverer is not None,
            "state": self._session.state,
            "waiting": sum(item.state is State.WAITING for item in items),
            "unanswered": sum(item.open and item.state is State.LANDED for item in items),
            "untold": len(self._session.spool.outgoing),
            "client": self._client.get("version"),
            "connector": version("3tears-connector"),
        }

    async def _take_over(self) -> dict[str, Any]:
        """be the agent, whoever is.

        :return: how things are then
        :rtype: dict[str, Any]
        """
        await self._tools.call("connect", {"take_over": True})
        return await self._status()

    async def _check(self) -> dict[str, Any]:
        """have a test message sent to this session, and see whether it lands.

        :return: ``landed``, and ``why`` when it did not
        :rtype: dict[str, Any]
        """

        try:
            sent = await self._service.call("POST", "/v1/claim/check", {})
        except (Refused, NotReached) as exc:
            return {"landed": False, "why": f"it could not be sent: {exc}"}
        began = time.monotonic()
        while time.monotonic() - began < 75:
            await asyncio.sleep(0.2)
            item = next(
                (one for one in self._session.spool.items.values() if one.body.get("check") == sent["check"]), None
            )
            if item is not None and item.state is State.DONE:
                return {"landed": True, "seconds": round(time.monotonic() - began, 1)}
        return {
            "landed": False,
            "why": "it did not come"
            if item is None
            else f"it came, and the session did not take it ({item.state.value})",
        }
