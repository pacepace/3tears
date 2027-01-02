"""the process beside a session: its MCP server, its hooks' door and its connection, started and ended with it.

**The MCP server is the connector, and not a client of one.** Claude Code starts it with the session, in the same place, and ends
it with the session. So there is nothing to install as a service, nothing left running, and no doubt which session it is. Two
sessions in one folder are two of these, and the service lets one of them be the agent.

A session of a folder no agent works in gets no tools, and a headless run (``claude -p``) is not the agent unless the settings say so:
it would take messages and be gone.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from threetears.connector.local import HookDoor, claude_process
from threetears.connector.mcp_stdio import McpStdio
from threetears.connector.places import ConnectorError, Places

__all__ = ["SERVER_NAME", "serve"]

#: what the tools' server is called, and so the beginning of each tool's name
SERVER_NAME: Final[str] = "messages"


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
    # a session of no agent starts this program too, and needs no HTTP client: it would be twice as large beside each
    from threetears.connector.beside import Beside

    try:
        program = Beside(SERVER_NAME, places, agent)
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
