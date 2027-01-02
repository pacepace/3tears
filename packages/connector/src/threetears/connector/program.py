"""the process beside a session: its MCP server, its hooks' door and its connection, started and ended with it.

**The MCP server is the connector, and not a client of one.** Claude Code starts it with the session, in the same place, and ends
it with the session. So there is nothing to install as a service, nothing left running, and no doubt which session it is. Two
sessions in one folder are two of these, and the service lets one of them be the agent.

A session of a folder no agent works in gets no tools until one does, and a headless run (``claude -p``) is not the agent unless the settings say so:
it would take messages and be gone.
"""

from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from threetears.connector.local import HookDoor, claude_process
from threetears.connector.mcp_stdio import McpStdio
from threetears.connector.places import AgentRecord, ConnectorError, Places

if TYPE_CHECKING:
    from threetears.connector.beside import Beside

__all__ = ["SERVER_NAME", "serve"]

#: what the tools' server is called, and so the beginning of each tool's name
SERVER_NAME: Final[str] = "messages"

#: how often a session that is no agent looks whether it is one now, in seconds
_LOOK: Final[float] = 2


async def serve(places: Places) -> None:
    """be the connector of the session that started this process, until it ends.

    A session that is no agent becomes one as soon as its folder, or the agent its environment names, has a key here. One whose
    key is taken away is none again. Claude Code is not started again for either.

    :param places: where things are kept
    :ptype places: Places
    :return: nothing
    :rtype: None
    """
    folder = Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path.cwd())
    server = McpStdio(SERVER_NAME, "", (), _no_tool)
    agent, why = _agent_of(places, folder)
    program = None
    if agent is not None:
        program, why = await _beside(server, places, agent)
    if program is None:
        await server.offer(why, (), _no_tool)
    serving = asyncio.create_task(server.serve())
    for each in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        asyncio.get_running_loop().add_signal_handler(each, serving.cancel)
    while not serving.done():
        if program is None:
            program = await _joined(server, serving, places, folder)
            continue
        await program.run(serving)
        program = None
        if not serving.done():
            await server.offer("", (), _no_tool)


def _agent_of(places: Places, folder: Path) -> tuple[AgentRecord | None, str]:
    """which agent the session is, and what stands in the way of knowing it.

    :param places: where things are kept
    :ptype places: Places
    :param folder: where the session is
    :ptype folder: Path
    :return: the agent, or ``None``; and why, for the model, where something is wrong
    :rtype: tuple[AgentRecord | None, str]
    """
    try:
        return places.agent_for(folder), ""
    except ConnectorError as error:
        return None, f"The messages connector does not work here: {error}"


async def _beside(server: McpStdio, places: Places, agent: AgentRecord) -> tuple[Beside | None, str]:
    """an agent's connector, its tools offered.

    :param server: the session's server of tools
    :ptype server: McpStdio
    :param places: where things are kept
    :ptype places: Places
    :param agent: the agent
    :ptype agent: AgentRecord
    :return: it, or ``None`` and why not
    :rtype: tuple[Beside | None, str]
    """
    # a session of no agent starts this program too, and needs no HTTP client: it would be twice as large beside each
    from threetears.connector.beside import Beside

    try:
        program = Beside(server, places, agent)
    except ConnectorError as error:
        return None, f"The messages connector does not work here: {error}"
    await program.offer()
    return program, ""


async def _joined(server: McpStdio, serving: asyncio.Task[None], places: Places, folder: Path) -> Beside | None:
    """wait until the session is an agent. Its hooks are sent away meanwhile, but the one that waits.

    :param server: the session's server of tools
    :ptype server: McpStdio
    :param serving: that server, which ends with the session
    :ptype serving: asyncio.Task[None]
    :param places: where things are kept
    :ptype places: Places
    :param folder: where the session is
    :ptype folder: Path
    :return: the agent's connector, or ``None`` when the session ended
    :rtype: Beside | None
    """
    # one nobody sits at becomes no agent
    attended = not os.environ.get("CLAUDE_CODE_ENTRYPOINT", "cli").startswith("sdk") or places.settings().headless
    door = HookDoor(claude_process(), None, keeps=attended)
    await door.open()
    try:
        while not serving.done():
            await asyncio.wait([serving], timeout=_LOOK)
            agent = _agent_of(places, folder)[0] if attended and not serving.done() else None
            program = None if agent is None else (await _beside(server, places, agent))[0]
            if program is not None:
                return program
    finally:
        await door.close()
    return None


async def _no_tool(_name: str, _arguments: Mapping[str, Any]) -> tuple[str, bool]:
    """answer a call to a server with no tools."""
    return "There are no messages in this session.", True
