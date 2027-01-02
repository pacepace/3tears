"""where the connector keeps what it has, and which agent a session is.

Everything is in one directory, ``~/.3tears-connector`` or what ``THREETEARS_CONNECTOR_HOME`` names, readable by its user alone:

- ``agents/<id>/``: ``agent.json`` (who it is and where its service is), ``key.pem``, ``spool.json`` (what it was given and what
  landed), ``turn.json`` (what opened its turn) and ``connector.log``.
- ``folders.json``: which agent works in which folder.
- ``settings.json``, and ``person/``: the person signed in on this machine.

**The key beside an agent is the agent's.** It can read it, so nothing that needs a person rests on it.

The sockets are in ``/tmp/3tears-connector-<user id>`` or what ``THREETEARS_CONNECTOR_RUN`` names: a path to one may have about 100
characters, and a home folder may be shared between machines.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

__all__ = ["AgentRecord", "ConnectorError", "Places", "Settings", "read_json", "run_folder", "write_private"]

_HOME: Final[str] = "THREETEARS_CONNECTOR_HOME"
#: names the agent this session is, by its readable name or its id, whatever folder it is in
_AGENT: Final[str] = "THREETEARS_CONNECTOR_AGENT"
#: the folder that stands for every other in ``folders.json``
_ANYWHERE: Final[str] = "*"


class ConnectorError(Exception):
    """something a person has to know and can do something about. Its words are for them."""


def write_private(path: Path, content: bytes, *, sync: bool = True) -> None:
    """put a file in place whole, readable by its user alone.

    :param path: the file
    :ptype path: Path
    :param content: what goes in it
    :ptype content: bytes
    :param sync: whether to wait until it is on the disk, as a loss of power would find it. That may take a second
    :ptype sync: bool
    :return: nothing
    :rtype: None
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    new = path.with_name(f".{path.name}.{os.getpid()}")
    with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:
        out.write(content)
        out.flush()
        if sync:
            os.fsync(out.fileno())
    new.replace(path)


def read_json(path: Path) -> dict[str, Any]:
    """a file's JSON.

    :param path: the file
    :ptype path: Path
    :return: it; empty when there is no such file
    :rtype: dict[str, Any]
    :raises ConnectorError: when it cannot be read
    """
    try:
        found = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ConnectorError(f"{path} cannot be read ({type(exc).__name__}). Move it away and try again") from exc
    return found if isinstance(found, dict) else {}


def run_folder() -> Path:
    """where this user's connectors listen: made here, and refused when somebody else made it.

    :return: the folder
    :rtype: Path
    :raises ConnectorError: when it is not this user's alone
    """
    # as hook.py finds it
    folder = Path(os.environ.get("THREETEARS_CONNECTOR_RUN") or f"/tmp/3tears-connector-{os.getuid()}")  # noqa: S108
    folder.mkdir(mode=0o700, exist_ok=True)
    found = folder.lstat()
    if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid() or found.st_mode & 0o077:
        raise ConnectorError(f"{folder} is not yours alone, so it is not used. Remove it")
    return folder


@dataclass(frozen=True, slots=True)
class AgentRecord:
    """an agent this machine has the key of.

    :ivar url: its service
    :ivar customer_id: its customer
    :ivar agent_id: its id
    :ivar name: its readable name, as it was when it was last told
    :ivar owner: the address of the person it works for, or ``None``
    :ivar owner_name: that person's name, or ``None``
    """

    url: str
    customer_id: str
    agent_id: str
    name: str
    owner: str | None = None
    owner_name: str | None = None

    @classmethod
    def of(cls, url: str, said: dict[str, Any]) -> AgentRecord:
        """an agent as its service describes it.

        :param url: the service
        :ptype url: str
        :param said: what it said
        :ptype said: dict[str, Any]
        :return: the record
        :rtype: AgentRecord
        """
        owner = said.get("owner")
        return cls(
            url=url,
            customer_id=str(said["customer_id"]),
            agent_id=str(said["agent_id"]),
            name=str(said["name"]),
            owner=None if owner is None else f"user:{owner}",
            owner_name=said.get("owner_name"),
        )

    def as_json(self) -> bytes:
        """the record as it is kept.

        :return: the JSON
        :rtype: bytes
        """
        return json.dumps({name: getattr(self, name) for name in self.__slots__}, indent=2).encode()


@dataclass(frozen=True, slots=True)
class Settings:
    """what a person may choose.

    :ivar refuse_own_messages: whether Claude Code's own messages to other sessions are refused and this one's named instead
    :ivar headless: whether a session nobody sits at (``claude -p``) may be the agent
    :ivar deliver_command: a program that hands a message to the session in place of waking it: it gets JSON on its standard input
    :ivar deliver_url: an address on this machine that does the same
    :ivar ca_file: a certificate authority the service has of its own
    :ivar proxy: a proxy to the service; what the environment names when ``None``, and no proxy at all for ``none``
    :ivar allow_http: whether a service on another machine may be called without encryption
    """

    refuse_own_messages: bool = True
    headless: bool = False
    deliver_command: tuple[str, ...] = ()
    deliver_url: str | None = None
    ca_file: str | None = None
    proxy: str | None = None
    allow_http: bool = False

    @property
    def direct(self) -> bool:
        """whether the service is called past every proxy.

        :return: whether it is
        :rtype: bool
        """
        return self.proxy == "none"


class Places:
    """the directory, and what is in it."""

    def __init__(self, home: Path | None = None) -> None:
        """use a directory.

        :param home: it; ``None`` for this user's
        :ptype home: Path | None
        """
        named = os.environ.get(_HOME)
        self.home = home or (Path(named).expanduser() if named else Path.home() / ".3tears-connector")

    def agent_folder(self, agent_id: str) -> Path:
        """where an agent's files are.

        :param agent_id: the agent
        :ptype agent_id: str
        :return: the folder
        :rtype: Path
        """
        return self.home / "agents" / agent_id

    def agents(self) -> list[AgentRecord]:
        """every agent this machine has a key of.

        :return: them, by name
        :rtype: list[AgentRecord]
        """
        found = [read_json(path) for path in (self.home / "agents").glob("*/agent.json")]
        return sorted((AgentRecord(**each) for each in found if each), key=lambda one: one.name)

    def keep_agent(self, agent: AgentRecord, key: bytes | None = None) -> None:
        """keep an agent, and its key when it is new.

        :param agent: the agent
        :ptype agent: AgentRecord
        :param key: its private key, as PEM
        :ptype key: bytes | None
        :return: nothing
        :rtype: None
        """
        folder = self.agent_folder(agent.agent_id)
        if key is not None:
            write_private(folder / "key.pem", key)
        write_private(folder / "agent.json", agent.as_json())

    def forget_agent(self, agent_id: str) -> None:
        """take an agent off this machine: its key, what it was given, and the folders it works in.

        :param agent_id: the agent
        :ptype agent_id: str
        :return: nothing
        :rtype: None
        """
        bound = {folder: agent for folder, agent in self.bound().items() if agent != agent_id}
        write_private(self.home / "folders.json", json.dumps(bound, indent=2).encode())
        folder = self.agent_folder(agent_id)
        (folder / "key.pem").unlink(missing_ok=True)  # first, should the rest fail
        if folder.exists():
            shutil.rmtree(folder)

    def agent_called(self, called: str) -> AgentRecord:
        """an agent by its name or id.

        :param called: either
        :ptype called: str
        :return: the agent
        :rtype: AgentRecord
        :raises ConnectorError: when this machine has no key of one
        """
        for agent in self.agents():
            if called in (agent.name, agent.agent_id):
                return agent
        raise ConnectorError(f"this machine has no agent {called}. `3tears-connector status` lists those it has")

    def bind(self, folder: Path | None, agent_id: str) -> None:
        """say which agent works in a folder and everything in it.

        :param folder: the folder; ``None`` for every folder that has none of its own
        :ptype folder: Path | None
        :param agent_id: the agent
        :ptype agent_id: str
        :return: nothing
        :rtype: None
        """
        bound = self.bound() | {_ANYWHERE if folder is None else str(folder.resolve()): agent_id}
        write_private(self.home / "folders.json", json.dumps(bound, indent=2).encode())

    def bound(self) -> dict[str, str]:
        """which agent works in which folder; ``*`` is every other one.

        :return: agents' ids by folder
        :rtype: dict[str, str]
        """
        return {str(folder): str(agent) for folder, agent in read_json(self.home / "folders.json").items()}

    def agent_for(self, folder: Path) -> AgentRecord | None:
        """the agent a session in a folder is: the one its environment names, or the nearest folder's.

        :param folder: where the session is
        :ptype folder: Path
        :return: the agent, or ``None`` when it is none
        :rtype: AgentRecord | None
        :raises ConnectorError: when one is named that this machine has no key of
        """
        if named := os.environ.get(_AGENT):
            return self.agent_called(named)
        bound, here = self.bound(), folder.resolve()
        for at in (*map(str, (here, *here.parents)), _ANYWHERE):
            if at in bound:
                return self.agent_called(bound[at])
        return None

    def settings(self) -> Settings:
        """what was chosen.

        :return: the settings
        :rtype: Settings
        """
        said = read_json(self.home / "settings.json")
        command = said.get("deliver_command") or ()
        return Settings(
            refuse_own_messages=said.get("refuse_own_messages", True) is not False,
            headless=said.get("headless") is True,
            deliver_command=tuple(map(str, command)) if isinstance(command, list) else (),
            deliver_url=said.get("deliver_url"),
            ca_file=said.get("ca_file"),
            proxy=said.get("proxy"),
            allow_http=said.get("allow_http") is True,
        )

    def choose(self, name: str, value: Any) -> None:
        """change one setting.

        :param name: which
        :ptype name: str
        :param value: to what; ``None`` for what it is by itself
        :ptype value: Any
        :return: nothing
        :rtype: None
        """
        said = read_json(self.home / "settings.json")
        said.pop(name, None)
        if value is not None:
            said[name] = value
        write_private(self.home / "settings.json", json.dumps(said, indent=2).encode())
