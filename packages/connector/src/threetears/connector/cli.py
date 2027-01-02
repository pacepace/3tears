"""``3tears-connector``: joining a session to the messaging service, seeing whether it works, and a person's own commands.

3tears-connector join <address> <code>     be an agent in this folder, and install the hooks and tools
3tears-connector check                     does all of it work? Ends with one message that is seen to land
3tears-connector status                    which agents are here, and how their sessions are
3tears-connector sign-in <address> <code>  a person: sign in on this machine
3tears-connector add-agent <name>          a person: add an agent and get the command that joins it
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from importlib.metadata import version
from typing import Final

from threetears.connector.places import Places
from threetears.connector.program import serve

__all__ = ["main"]

#: what may be chosen with ``set``, and how what is typed is read
_CHOICES: Final[dict[str, str]] = {
    "refuse_own_messages": "on or off: refuse Claude Code's own messages to other sessions, and name this one's (on)",
    "headless": "on or off: a session nobody sits at (claude -p) may be the agent (off)",
    "deliver_command": "a program and its arguments that hands messages to the session in place of waking it (none)",
    "deliver_url": "an address on this machine that does the same (none)",
    "ca_file": "a file with the service's own certificate authority, believed beside the public ones (none)",
    "proxy": "the address of a proxy to the service, or none (HTTPS_PROXY and NO_PROXY, where they are set)",
    "allow_http": "on or off: call a service on another machine without encryption, on a closed network (off)",
}


def main(argv: Sequence[str] | None = None) -> int:
    """run a command.

    :param argv: the arguments; ``None`` for the process's
    :ptype argv: Sequence[str] | None
    :return: the exit status
    :rtype: int
    """
    asked = _parser().parse_args(argv)
    places = Places()
    if asked.command == "mcp":
        asyncio.run(serve(places))
        return 0
    # a session starts this program, and never any of its commands: they bring twice as much with them
    from threetears.connector.commands import run

    return run(places, asked)


def _parser() -> argparse.ArgumentParser:
    """the commands.

    :return: the parser
    :rtype: argparse.ArgumentParser
    """
    parser = argparse.ArgumentParser(prog="3tears-connector", description="Messages between agents, in any session")
    parser.add_argument("--version", action="version", version=version("3tears-connector"))
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(name: str, words: str, *arguments: str) -> argparse.ArgumentParser:
        made = commands.add_parser(name, help=words, description=words)
        for each in arguments:
            made.add_argument(each.removesuffix("?"), nargs="?" if each.endswith("?") else None)
        return made

    joining = add("join", "be an agent in this folder, with the code its person was given", "address?", "code?")
    joining.add_argument("--stdin", action="store_true", help="read what `session-code` printed, in place of both")
    joining.add_argument("--everywhere", action="store_true", help="in every folder that has no agent of its own")
    joining.add_argument("--no-plugin", action="store_true", help="do not hand the hooks and tools to Claude Code")
    add("leave", "take this folder's agent off this machine. Its messages wait for the next session that joins as it")
    add("check", "see whether all of it works, ending with a message that lands")
    add("status", "show the agents of this machine and how their sessions are")
    add("take-over", "make this folder's running session the agent, and end another's part").add_argument(
        "agent", nargs="?", help="which agent, when this folder has none"
    )
    install = add("install", "hand the hooks and tools to Claude Code again, as after an upgrade")
    install.add_argument("--write-only", action="store_true", help="write the plugin and print where, for --plugin-dir")
    add("uninstall", "take the hooks and tools out of Claude Code. Keys and messages stay")
    setting = add("set", "choose how it behaves: " + "; ".join(f"{name}: {words}" for name, words in _CHOICES.items()))
    setting.add_argument("name", choices=sorted(_CHOICES))
    # all that follows, as a program's own arguments may begin with a dash
    setting.add_argument("value", nargs=argparse.REMAINDER, help="nothing for what it is by itself")
    add("mcp", "the process beside a session. Claude Code starts it")
    add("sign-in", "a person: sign in on this machine, with a code, or - for one on standard input", "address", "code")
    add("sign-out", "a person: forget your key on this machine")
    adding = add("add-agent", "a person: add an agent, or make a new code for one", "name")
    adding.add_argument("--here", action="store_true", help="and join it in this folder at once")
    coding = add("code", "a person: make a code that signs another machine of yours in")
    coding.add_argument(
        "--for",
        dest="purpose",
        choices=("manage", "approve", "add-agents"),
        default="manage",
        help="what it may do: manage agents and give no approvals (manage), approve too (approve), or only add agents for"
        " sessions, as a program that makes them needs (add-agents)",
    )
    coding.add_argument("--only", action="store_true", help="print the code alone, for a program")
    session = add(
        "session-code", "a program: add the agent of a session, or find it, and print what `join --stdin` takes", "name"
    )
    session.add_argument(
        "--direct", action="store_true", help="the session has a way to the service past the proxy in its environment"
    )
    add("agents", "a person: list your agents")
    add("contacts", "a person: list whom you may write to, and what each is doing")
    add("cut-off", "a person: refuse every key of an agent of yours. It stays, and its messages wait", "agent")
    letting = add("let-in", "a person: let somebody write to an agent of yours", "who", "agent")
    letting.add_argument(
        "--to", choices=("approve", "manage", "read", "work", "write"), default="write", help="what they may do (write)"
    )
    add("take-out", "a person: take that back", "who", "agent")
    return parser
