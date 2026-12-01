"""
``threetears-mcp``: the command line of 3tears' MCP package.

    threetears-mcp channel --url <request stream> --key-file <path> --name <name> [--instructions-file <path>]

``channel`` runs the stdio Claude Code channel bridge (``threetears.mcp.channel``). It writes only MCP
messages on stdout; what it logs goes through threetears.observe, never the key.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from pathlib import Path

from threetears.mcp.channel import DEFAULT_INSTRUCTIONS, ChannelBridge, read_key, run_stdio

__all__ = ["main"]


def main(argv: Sequence[str] | None = None) -> int:
    """
    run a ``threetears-mcp`` command.

    :param argv: the arguments, or ``None`` for the process's
    :ptype argv: Sequence[str] | None
    :return: the exit status
    :rtype: int
    """
    parser = argparse.ArgumentParser(prog="threetears-mcp", description="3tears' MCP tools")
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("channel", help="a stdio Claude Code channel fed by an app's request stream")
    c.add_argument("--url", required=True, help="the app's request stream (server-sent events)")
    c.add_argument("--key-file", required=True, help="a file holding the app key the stream takes")
    c.add_argument("--name", required=True, help="the server's name, as its .mcp.json entry calls it")
    c.add_argument("--instructions-file", help="what Claude reads when the channel connects (default: built in)")
    args = parser.parse_args(argv)
    instructions = Path(args.instructions_file).read_text() if args.instructions_file else DEFAULT_INSTRUCTIONS
    bridge = ChannelBridge(url=args.url, key=read_key(args.key_file), name=args.name, instructions=instructions)
    asyncio.run(run_stdio(bridge))
    return 0
