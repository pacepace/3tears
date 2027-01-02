"""what each command of ``3tears-connector`` does. :mod:`threetears.connector.cli` has their arguments."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Any, Final

from threetears.observe import get_logger

from threetears.connector.local import ask
from threetears.connector.people import People, Ticket, join
from threetears.connector.places import ConnectorError, Places, run_folder
from threetears.connector.plugin import PLUGIN, install_plugin, program_path, uninstall_plugin, write_plugin
from threetears.connector.service import NotReached, Refused, Service, read_key
from threetears.connector.words import doing

__all__ = ["run"]

log = get_logger(__name__)

_ROLES: Final[dict[str, str]] = {
    "write": "MessageSender",
    "work": "MessageWorker",
    "read": "MessageReader",
    "approve": "MessageApprover",
    "manage": "MessageManager",
}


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
    if asked.stdin:
        ticket = Ticket.read(sys.stdin.read())
        ticket.choose(places)
        asked.address, asked.code = ticket.url, ticket.code
    elif asked.address is None or asked.code is None:
        raise ConnectorError("join needs the service's address and a code, or --stdin")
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
    agent = await join(places, address, code)
    where = None if everywhere else Path.cwd()
    places.bind(where, agent.agent_id)
    _say(f"A session in {where or 'any folder without an agent of its own'} is {agent.name} now.")
    if plugin:
        _stays()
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


async def _leave(places: Places, _asked: argparse.Namespace) -> None:
    """``leave``."""
    agent = places.agent_for(Path.cwd())
    if agent is None:
        raise ConnectorError("no agent works in this folder")
    places.forget_agent(agent.agent_id)
    _say(f"{agent.name} is not on this machine any more. Messages to it wait for its next session.")


async def _install(places: Places, asked: argparse.Namespace) -> None:
    """``install``."""
    if asked.write_only:
        _say(str(write_plugin(places, program_path()) / PLUGIN))
        return
    install_plugin(places)
    _say("Claude Code has the hooks and tools, for every session that starts from now on.")


async def _uninstall(places: Places, _asked: argparse.Namespace) -> None:
    """``uninstall``."""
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

    found = []
    for path in sorted(run_folder().glob("*.sock")):
        try:
            found.append(await ask(path, "status") | {"socket": path})
        except ConnectorError:
            continue  # NOSILENT: a session that is no agent does not answer this, and one that is gone cannot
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
    code = sys.stdin.readline().strip() if asked.code == "-" else asked.code
    about = await People(places).sign_in(asked.address, code)
    _say(f"Signed in as {about['name']}. Your key is in {places.home / 'person'}.", *_PURPOSES[about["purpose"]])


async def _sign_out(places: Places, _asked: argparse.Namespace) -> None:
    """``sign-out``."""
    People(places).sign_out()
    _say("Your key is gone from this machine. If somebody else may have it, revoke it too.")


async def _add_agent(places: Places, asked: argparse.Namespace) -> None:
    """``add-agent``."""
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


async def _code(places: Places, asked: argparse.Namespace) -> None:
    """``code``."""
    code = await People(places).code(asked.purpose)
    _say(f"{code}" if asked.only else f"It works once, for 15 minutes: {code}")


async def _session_code(places: Places, asked: argparse.Namespace) -> None:
    """``session-code``."""
    _say((await People(places).session_code(asked.name, direct=asked.direct)).as_json())


async def _cut_off(places: Places, asked: argparse.Namespace) -> None:
    """``cut-off``."""
    await People(places).cut_off(asked.agent)
    _say(f"No session is {asked.agent} any more, until one joins again. Messages to it wait.")


async def _who(places: Places, _asked: argparse.Namespace) -> None:
    """``contacts``."""
    found = await People(places).contacts()
    _say(*(f"{one['name']}: {doing(one)}" for one in found) if found else ("There is nobody you may write to yet.",))


async def _agents(places: Places, _asked: argparse.Namespace) -> None:
    """``agents``."""
    found = await People(places).agents()
    _say(
        *(f"{one['name']}: {one.get('state') or 'not known'}" for one in found)
        if found
        else ("You have no agents yet.",)
    )


async def _let_in(places: Places, asked: argparse.Namespace) -> None:
    """``let-in``."""
    await People(places).let_in(asked.who, asked.agent, _ROLES[asked.to])
    _say(f"{asked.who} may {asked.to} {'to ' if asked.to == 'write' else ''}{asked.agent} now.")


async def _take_out(places: Places, asked: argparse.Namespace) -> None:
    """``take-out``."""
    await People(places).take_out(asked.who, asked.agent)
    _say(f"{asked.who} has nothing to do with {asked.agent} any more.")


#: what somebody who signed in has to know of their key, by what it is for
_PURPOSES: Final[dict[str, tuple[str, ...]]] = {
    "manage": (
        "It manages your agents and who may write to them, and it gives no approvals: an agent that runs as your user here could",
        "use it. To approve from a machine, sign in there with a code for that, from whoever runs the service or a machine that approves.",
    ),
    "approve": (
        "It may do all you may, approvals too. An agent that runs as your user here can read it, act as you and approve as you. If",
        "that is not what you want, sign in with another code, or keep your agents in containers.",
    ),
    "add-agents": ("It adds the agents of your sessions, and does nothing else.",),
}

#: how a command ends that may do better later, as sysexits.h has it (EX_TEMPFAIL). A program that makes sessions goes by it
_LATER: Final[int] = 75

_RUNS: Final = {
    "leave": _leave,
    "code": _code,
    "session-code": _session_code,
    "cut-off": _cut_off,
    "contacts": _who,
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


def run(places: Places, asked: argparse.Namespace) -> int:
    """run a command, and say in words what went wrong.

    :param places: where things are kept
    :ptype places: Places
    :param asked: the command and its arguments
    :ptype asked: argparse.Namespace
    :return: the exit status
    :rtype: int
    """
    status = 1
    try:
        return int(asyncio.run(_RUNS[asked.command](places, asked)) or 0)
    except FileNotFoundError as error:
        words = f"There is no file {error.filename}"
    except ConnectorError as error:
        words = f"{error}"
    except Refused as error:
        words, status = error.words, _LATER if error.try_again else 1
    except NotReached as error:
        status = _LATER
        words = f"The service could not be reached ({error}). Look at its address, and try again"
    log.debug("a command ended with a refusal")
    sys.stderr.write(f"{words[0].upper()}{words[1:].rstrip('.')}.\n")
    return status
