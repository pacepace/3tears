"""the process beside a session: its MCP server, its hooks' door and its connection, started and ended with it.

**The MCP server is the connector, and not a client of one.** Claude Code starts it with the session, in the same place, and ends
it with the session. So there is nothing to install as a service, nothing left running, and no doubt which session it is. Two
sessions in one folder are two of these, and the service lets one of them be the agent.

A session of a folder no agent works in gets no tools, and a headless run (``claude -p``) is not the agent unless the settings say so:
it would take messages and be gone.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from collections.abc import Mapping
from importlib.metadata import version
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from threetears.observe import cancel_and_wait

from threetears.connector.local import HookDoor, claude_process
from threetears.connector.mcp_stdio import McpStdio
from threetears.connector.places import AgentRecord, ConnectorError, Places
from threetears.connector.session import Session
from threetears.connector.spool import Spool, State

if TYPE_CHECKING:
    from threetears.connector.link import Link

__all__ = ["SERVER_NAME", "serve"]

#: what the tools' server is called, and so the beginning of each tool's name
SERVER_NAME: Final[str] = "messages"

#: how long hooks may be silent after the session's start before the agent is told, in seconds
_SILENT: Final[float] = 30


async def serve(places: Places) -> None:
    """be the connector of the session that started this process, until it ends.

    :param places: where things are kept
    :ptype places: Places
    :return: nothing
    :rtype: None
    """
    folder = Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path.cwd())
    try:
        agent = places.agent_for(folder)
    except ConnectorError as error:
        await _serve_nothing(f"The messages connector does not work here: {error}")
        return
    if agent is None:
        await _serve_nothing("")
        return
    _log_to(places.agent_folder(agent.agent_id) / "connector.log")
    try:
        program = _Program(places, agent)
    except ConnectorError as error:
        await _serve_nothing(f"The messages connector does not work here: {error}")
        return
    await program.run()


async def _serve_nothing(why: str) -> None:
    """serve no tools, and send the hooks away.

    :param why: what the model is told; empty for nothing
    :ptype why: str
    :return: nothing
    :rtype: None
    """
    door = HookDoor(claude_process(), None)
    await door.open()
    try:
        await McpStdio(SERVER_NAME, why, (), _no_tool).serve()
    finally:
        await door.close()


async def _no_tool(_name: str, _arguments: Mapping[str, Any]) -> tuple[str, bool]:
    """answer a call to a server with no tools."""
    return "There are no messages in this session.", True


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
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # a line for every call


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


class _Program:
    """an agent's connector."""

    def __init__(self, places: Places, agent: AgentRecord) -> None:
        """put it together.

        :param places: where things are kept
        :ptype places: Places
        :param agent: the agent
        :ptype agent: AgentRecord
        :raises ConnectorError: when its key or its spool cannot be used
        """
        # not at the top: a session of no agent starts this program too, and needs no HTTP client
        from threetears.connector.link import Link, LinkState
        from threetears.connector.service import Service, read_key
        from threetears.connector.tools import INSTRUCTIONS, TOOLS, Tools

        folder = places.agent_folder(agent.agent_id)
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
        self._client: dict[str, Any] = {}
        self._link: Link = Link(
            agent, self._service, self._session, facts=self._facts, keep=lambda said: places.keep_agent(said)
        )
        self._asked = not self._headless or settings.headless
        if not self._asked:
            self._link.state = LinkState.NOT_ASKED
        self._deliverer = None
        if handed:
            from threetears.connector.deliver import Deliverer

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
        self._server = McpStdio(
            SERVER_NAME, INSTRUCTIONS.replace("{name}", agent.name), TOOLS, self._tools.call, met=self._meet
        )

    def _meet(self, client: Mapping[str, Any]) -> None:
        """the client said who it is: connect.

        :param client: what it said
        :ptype client: Mapping[str, Any]
        :return: nothing
        :rtype: None
        """
        self._client = dict(client)
        self._session.version = str(client.get("version") or "")
        self._met.set()

    def _facts(self) -> dict[str, Any]:
        """what people are shown of this session.

        :return: the facts
        :rtype: dict[str, Any]
        """
        from threetears.connector.service import machine_name

        return {
            "machine": machine_name(),
            "folder": Path.cwd().name[:100],
            "session": self._session.session_id or os.environ.get("CLAUDE_CODE_SESSION_ID"),
            "client": f"{self._client.get('name', '')} {self._client.get('version', '')}".strip()[:100],
            "connector": version("3tears-connector"),
            "state": self._session.state,
        }

    async def run(self) -> None:
        """run until the session ends.

        :return: nothing
        :rtype: None
        """
        loop = asyncio.get_running_loop()
        serving = asyncio.create_task(self._server.serve())
        for each in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            loop.add_signal_handler(each, serving.cancel)
        await self._door.open()
        beside = [asyncio.create_task(self._tick()), asyncio.create_task(self._connect())]
        if self._deliverer is not None:
            beside.append(asyncio.create_task(self._deliverer.run()))
        try:
            await asyncio.wait([serving])
        finally:
            await self._door.close()
            if self._session.turn is not None:  # it was ended in the middle of one
                self._session.heard({"hook_event_name": "SessionEnd"})
            self._session.spool.save()
            self._link.tell_soon()
            until = time.monotonic() + 3  # what is left then goes with the agent's next session
            while self._session.spool.outgoing and self._service.claim is not None and time.monotonic() < until:
                await asyncio.sleep(0.05)
            for task in beside:
                await cancel_and_wait(task)
            await self._link.end()
            await self._service.close()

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
            if self._session.look():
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
            "link": self._link.state.value,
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
        from threetears.connector.service import NotReached, Refused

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
