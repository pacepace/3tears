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
import json
import subprocess
import sys
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path
from typing import Any, Final

from threetears.connector.places import ConnectorError, Places

__all__ = ["main"]

_ROLES: Final[dict[str, str]] = {
    "write": "MessageSender",
    "work": "MessageWorker",
    "read": "MessageReader",
    "approve": "MessageApprover",
    "manage": "MessageManager",
}

#: what may be chosen with ``set``, and how what is typed is read
_CHOICES: Final[dict[str, str]] = {
    "refuse_own_messages": "on or off: refuse Claude Code's own messages to other sessions, and name this one's (on)",
    "headless": "on or off: a session nobody sits at (claude -p) may be the agent (off)",
    "deliver_command": "a program and its arguments that hands messages to the session in place of waking it (none)",
    "deliver_url": "an address on this machine that does the same (none)",
    "ca_file": "a file with the service's own certificate authority, believed beside the public ones (none)",
    "proxy": "the address of a proxy to the service (HTTPS_PROXY and NO_PROXY, where they are set)",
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
        from threetears.connector.program import serve

        asyncio.run(serve(places))
        return 0
    from threetears.connector.service import NotReached, Refused

    try:
        return int(asyncio.run(_RUNS[asked.command](places, asked)) or 0)
    except FileNotFoundError as error:
        sys.stderr.write(f"There is no file {error.filename}.\n")
    except (ConnectorError, Refused) as error:
        words = error.words if isinstance(error, Refused) else f"{error}"
        sys.stderr.write(f"{words[0].upper()}{words[1:].rstrip('.')}.\n")
    except NotReached as error:
        sys.stderr.write(f"The service could not be reached ({error}). Look at its address, and try again.\n")
    return 1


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
            made.add_argument(each)
        return made

    joining = add("join", "be an agent in this folder, with the code its person was given", "address", "code")
    joining.add_argument("--everywhere", action="store_true", help="in every folder that has no agent of its own")
    joining.add_argument("--no-plugin", action="store_true", help="do not hand the hooks and tools to Claude Code")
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
    add("sign-in", "a person: sign in on this machine, with a code", "address", "code")
    add("sign-out", "a person: forget your key on this machine")
    adding = add("add-agent", "a person: add an agent, or make a new code for one", "name")
    adding.add_argument("--here", action="store_true", help="and join it in this folder at once")
    add("agents", "a person: list your agents")
    letting = add("let-in", "a person: let somebody write to an agent of yours", "who", "agent")
    letting.add_argument("--to", choices=sorted(_ROLES), default="write", help="what they may do (write)")
    add("take-out", "a person: take that back", "who", "agent")
    return parser


def _say(*lines: str) -> None:
    """print for a person.

    :param lines: what
    :ptype lines: str
    :return: nothing
    :rtype: None
    """
    sys.stdout.write("\n".join(lines) + "\n")


# ---- an agent


async def _join(places: Places, asked: argparse.Namespace) -> None:
    """``join``."""
    await _joined(places, asked.address, asked.code, everywhere=asked.everywhere, plugin=not asked.no_plugin)


async def _joined(places: Places, address: str, code: str, *, everywhere: bool, plugin: bool) -> None:
    """join an agent, and install what its sessions need.

    :param places: where things are kept
    :ptype places: Places
    :param address: the service
    :ptype address: str
    :param code: the code
    :ptype code: str
    :param everywhere: whether it is the agent of every folder that has none of its own
    :ptype everywhere: bool
    :param plugin: whether Claude Code gets the plugin
    :ptype plugin: bool
    :return: nothing
    :rtype: None
    """
    from threetears.connector.people import join

    agent = await join(places, address, code)
    where = None if everywhere else Path.cwd()
    places.bind(where, agent.agent_id)
    _say(f"A session in {where or 'any folder without an agent of its own'} is {agent.name} now.")
    if plugin:
        _stays()
        from threetears.connector.plugin import install_plugin

        install_plugin(places)
        _say("Claude Code has the hooks and tools. Start a new session there, then run `3tears-connector check`.")


def _stays() -> None:
    """when this runs from a cache (``uvx``), install it where it stays, and go on from there.

    Hooks name files of the installation, and a cache may be emptied.

    :return: nothing: it does not return when it goes on elsewhere
    :rtype: None
    :raises ConnectorError: when it could not be installed
    """
    if "/archive-v" not in sys.prefix and "/environments-v" not in sys.prefix:
        return
    wanted = f"3tears-connector=={version('3tears-connector')}"
    try:
        subprocess.run(["uv", "tool", "install", "--quiet", wanted], check=True, timeout=300)  # noqa: S603, S607
        bin_folder = subprocess.run(
            ["uv", "tool", "dir", "--bin"],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()
        done = subprocess.run([f"{bin_folder}/3tears-connector", "install"], check=False, timeout=300)  # noqa: S603
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConnectorError(
            "it could not be installed. Run `uv tool install 3tears-connector`, then `3tears-connector install`"
        ) from exc
    raise SystemExit(done.returncode)


async def _install(places: Places, asked: argparse.Namespace) -> None:
    """``install``."""
    from threetears.connector.plugin import PLUGIN, install_plugin, program_path, write_plugin

    if asked.write_only:
        _say(str(write_plugin(places, program_path()) / PLUGIN))
        return
    install_plugin(places)
    _say("Claude Code has the hooks and tools, for every session that starts from now on.")


async def _uninstall(places: Places, _asked: argparse.Namespace) -> None:
    """``uninstall``."""
    from threetears.connector.plugin import uninstall_plugin

    uninstall_plugin(places)
    _say("Claude Code has the hooks and tools no more. The keys and messages are still here.")


async def _set(places: Places, asked: argparse.Namespace) -> None:
    """``set``."""
    name, said = asked.name, asked.value
    value: Any = None
    if said:
        if name in ("refuse_own_messages", "headless", "allow_http"):
            if said not in (["on"], ["off"]):
                raise ConnectorError(f"{name} is on or off")
            value = said == ["on"]
        else:
            value = said if name == "deliver_command" else said[0]
            if name == "ca_file":  # sessions start in other folders
                value = str(Path(value).expanduser().resolve(strict=True))
    places.choose(name, value)
    _say(f"{name} is {json.dumps(getattr(places.settings(), name))}. Sessions that start from now on go by it.")


# ---- whether it works


async def _running() -> list[dict[str, Any]]:
    """how every session of this user's is that has a connector, each with its socket.

    :return: them
    :rtype: list[dict[str, Any]]
    """
    from threetears.connector.local import ask
    from threetears.connector.places import run_folder

    found = []
    for path in sorted(run_folder().glob("*.sock")):
        try:
            found.append(await ask(path, "status") | {"socket": path})
        except ConnectorError:
            continue  # a session that is no agent, or one that is gone
    return found


async def _status(places: Places, _asked: argparse.Namespace) -> None:
    """``status``."""
    agents, running = places.agents(), await _running()
    bound: dict[str, list[str]] = {}
    for folder, agent_id in places.bound().items():
        bound.setdefault(agent_id, []).append("every other folder" if folder == "*" else folder)
    if not agents:
        _say(
            "This machine has no agent. Somebody who is signed in runs `3tears-connector add-agent <name>` and gives you a code."
        )
    for agent in agents:
        _say(f"{agent.name}, in {' and '.join(bound.get(agent.agent_id, ['no folder']))}")
        here = [one for one in running if one["agent_id"] == agent.agent_id]
        _say(*(f"  a session: {_how(one)}" for one in here) if here else ("  no session",))


def _how(one: dict[str, Any]) -> str:
    """how a session is, in a line.

    :param one: what its connector says
    :ptype one: dict[str, Any]
    :return: the line
    :rtype: str
    """
    hooks = {
        "heard": "its hooks run",
        "early": "its hooks were not heard yet",
        "silent": "its hooks are installed but were never heard: start the session again",
        "not_known": "its hooks were never heard: it may have been started before they were installed. Start it again",
    }[one["hooks"]]
    return f"{one['says']}; {hooks}; {one['state'].replace('_', ' ')}; {one['waiting']} waiting, {one['unanswered']} not answered"


async def _take_over(places: Places, asked: argparse.Namespace) -> None:
    """``take-over``."""
    one = await _session_here(places, asked.agent)
    from threetears.connector.local import ask

    _say(f"That session is {(await ask(one['socket'], 'take-over'))['says']}.")


async def _session_here(places: Places, called: str | None = None) -> dict[str, Any]:
    """the running session of this folder's agent.

    :param places: where things are kept
    :ptype places: Places
    :param called: another agent, by name
    :ptype called: str | None
    :return: what its connector says
    :rtype: dict[str, Any]
    :raises ConnectorError: when there is none
    """
    agent = places.agent_called(called) if called else places.agent_for(Path.cwd())
    if agent is None:
        raise ConnectorError("No agent works in this folder. `3tears-connector join <address> <code>` makes one do so")
    here = [one for one in await _running() if one["agent_id"] == agent.agent_id]
    if not here:
        raise ConnectorError(
            f"No session of {agent.name} is running with its tools. Start one in its folder. One that was started before the"
            " plugin was installed has to be started again"
        )
    return next((one for one in here if one["link"] == "connected"), here[0])


async def _check(places: Places, _asked: argparse.Namespace) -> int:
    """``check``."""
    from threetears.connector.local import ask
    from threetears.connector.service import NotReached, Refused, Service, read_key

    def line(good: bool, what: str) -> bool:
        _say(f"{'ok ' if good else 'NO '} {what}")
        return good

    agent = places.agent_for(Path.cwd())
    if not line(agent is not None, f"this folder's agent: {'none' if agent is None else agent.name}") or agent is None:
        _say("Run `3tears-connector join <address> <code>` in this folder.")
        return 1
    service = Service(
        agent.url,
        read_key(places.agent_folder(agent.agent_id) / "key.pem"),
        who={"customer_id": agent.customer_id, "agent_id": agent.agent_id},
        settings=places.settings(),
    )
    try:
        await service.headers()
        line(True, f"the service answers at {agent.url}")
        line(True, "it accepts this agent's key")
    except NotReached as exc:
        line(False, f"the service at {agent.url} cannot be reached ({exc}). Look at the address and the network")
        return 1
    except Refused as refused:
        line(True, f"the service answers at {agent.url}")
        line(False, f"it refuses this agent's key: {refused.words}. Ask its person for a new code, and join again")
        return 1
    finally:
        await service.close()
    try:
        one = await _session_here(places)
    except ConnectorError as error:
        line(False, f"{error}")
        return 1
    if not line(one["link"] == "connected", f"a running session: {one['says']}"):
        return 1
    if one["hooks"] != "heard":
        line(False, _how(one).split("; ")[1])
        return 1
    last = min(one["heard"].items(), key=lambda each: each[1], default=("the waiting hook", 0))
    line(
        True,
        f"its hooks run: {last[0]} was heard {last[1]} seconds ago (Claude Code {one['client'] or 'of unknown version'})",
    )
    line(
        one["can_wake"],
        "it can be woken"
        if one["can_wake"]
        else "its waiting hook is not there: it can be woken from its next turn on",
    )
    _say("    sending it a test message. An idle session wakes for it, and a working one reads it at its next step...")
    done = await ask(one["socket"], "check")
    if not line(
        done["landed"],
        f"the message landed after {done['seconds']} seconds" if done["landed"] else f"it did not land: {done['why']}",
    ):
        return 1
    _say("All of it works.")
    return 0


# ---- a person


async def _sign_in(places: Places, asked: argparse.Namespace) -> None:
    """``sign-in``."""
    from threetears.connector.people import People

    name = await People(places).sign_in(asked.address, asked.code)
    _say(
        f"Signed in as {name}. Your key is in {places.home / 'person'}.",
        "An agent that runs as your user here can read it and act as you, and give approvals as you. If that is not what you",
        "want, sign in on another machine, or keep your agents in containers.",
    )


async def _sign_out(places: Places, _asked: argparse.Namespace) -> None:
    """``sign-out``."""
    from threetears.connector.people import People

    People(places).sign_out()
    _say("Your key is gone from this machine. If somebody else may have it, revoke it too.")


async def _add_agent(places: Places, asked: argparse.Namespace) -> None:
    """``add-agent``."""
    from threetears.connector.people import People

    people = People(places)
    code = await people.add_agent(asked.name)
    url = people.about()["url"]
    if asked.here:
        await _joined(places, url, code, everywhere=False, plugin=True)
        return
    _say(
        "Run this in the folder the agent works in, on its machine. It works once, for 15 minutes:",
        "",
        f"  uvx 3tears-connector join {url} {code}",
    )


async def _agents(places: Places, _asked: argparse.Namespace) -> None:
    """``agents``."""
    from threetears.connector.people import People

    found = await People(places).agents()
    _say(
        *(f"{one['name']}: {one.get('state') or 'not known'}" for one in found)
        if found
        else ("You have no agents yet.",)
    )


async def _let_in(places: Places, asked: argparse.Namespace) -> None:
    """``let-in``."""
    from threetears.connector.people import People

    await People(places).let_in(asked.who, asked.agent, _ROLES[asked.to])
    _say(f"{asked.who} may {asked.to} {'to ' if asked.to == 'write' else ''}{asked.agent} now.")


async def _take_out(places: Places, asked: argparse.Namespace) -> None:
    """``take-out``."""
    from threetears.connector.people import People

    await People(places).take_out(asked.who, asked.agent)
    _say(f"{asked.who} has nothing to do with {asked.agent} any more.")


_RUNS: Final = {
    "join": _join,
    "check": _check,
    "status": _status,
    "take-over": _take_over,
    "install": _install,
    "uninstall": _uninstall,
    "set": _set,
    "sign-in": _sign_in,
    "sign-out": _sign_out,
    "add-agent": _add_agent,
    "agents": _agents,
    "let-in": _let_in,
    "take-out": _take_out,
}
