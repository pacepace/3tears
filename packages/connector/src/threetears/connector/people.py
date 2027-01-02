"""a person's side: signing in on a machine, adding agents, and letting others in.

**A person's key belongs on a machine of theirs where no agent works that they would not let act as them.** An agent with a shell
can read what its user can, and with this key it would be the person. Signing in says so.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from threetears.connector.places import AgentRecord, ConnectorError, Places, read_json, write_private
from threetears.connector.service import Service, key_as_pem, machine_name, new_holder_key, read_key, web_address

__all__ = ["People", "Ticket", "join"]


@dataclass(frozen=True, slots=True)
class Ticket:
    """all a session needs to join: what :meth:`People.session_code` makes, and ``join --stdin`` takes. Good once, for minutes.

    :ivar url: the service
    :ivar code: the code
    :ivar agent: the agent's readable name
    :ivar state: what a session that is that agent now is doing; ``away`` for none
    :ivar ca: the service's own certificate authority, as PEM, or ``None``
    :ivar allow_http: whether the service may be called without encryption
    :ivar refuse_own_messages: whether Claude Code's own messages between sessions are refused
    :ivar direct: whether the session calls the service past the proxy its environment names
    """

    url: str
    code: str = field(repr=False)
    agent: str = ""
    state: str = "away"
    ca: str | None = None
    allow_http: bool = False
    refuse_own_messages: bool = True
    direct: bool = False

    def as_json(self) -> str:
        """itself as a program hands it on.

        :return: one line
        :rtype: str
        """
        return json.dumps({name: getattr(self, name) for name in self.__slots__})

    @classmethod
    def read(cls, text: str) -> Self:
        """what :meth:`as_json` made.

        :param text: it
        :ptype text: str
        :return: the ticket
        :rtype: Self
        :raises ConnectorError: when it is none
        """
        try:
            said = json.loads(text)
            return cls(**{name: said[name] for name in cls.__slots__ if name in said})
        except (TypeError, ValueError) as exc:
            raise ConnectorError("what came on the standard input is not what `session-code` prints") from exc

    def choose(self, places: Places) -> None:
        """set what the service needs to be reached here.

        :param places: where things are kept
        :ptype places: Places
        :return: nothing
        :rtype: None
        """
        held = places.home / "service-ca.pem"
        if self.ca is not None:
            write_private(held, self.ca.encode())
        places.choose("ca_file", None if self.ca is None else str(held))
        places.choose("allow_http", self.allow_http or None)
        places.choose("proxy", "none" if self.direct else None)
        places.choose("refuse_own_messages", None if self.refuse_own_messages else False)


async def join(places: Places, url: str, code: str) -> AgentRecord:
    """make this machine an agent's: a new key, registered with a code that works once.

    :param places: where the key is kept
    :ptype places: Places
    :param url: the service
    :ptype url: str
    :param code: the code
    :ptype code: str
    :return: the agent
    :rtype: AgentRecord
    :raises Refused: when the code does not work any more
    :raises NotReached: when the service could not be reached
    """
    settings, key = places.settings(), new_holder_key()
    address = web_address(url, allow_http=settings.allow_http)
    service = Service(address, key, settings=settings)
    try:
        said = await service.proves("/v1/agents/keys", {"code": code})
    finally:
        await service.close()
    agent = AgentRecord.of(address, said)
    places.keep_agent(agent, key_as_pem(key))
    return agent


@dataclass(frozen=True, slots=True)
class People:
    """what the person signed in on this machine can do.

    :ivar places: where their key is kept
    """

    places: Places

    @property
    def _folder(self) -> Path:
        """where their key is.

        :return: the folder
        :rtype: Path
        """
        return self.places.home / "person"

    async def sign_in(self, url: str, code: str) -> dict[str, str]:
        """sign in on this machine, with a code that works once.

        :param url: the service
        :ptype url: str
        :param code: the code
        :ptype code: str
        :return: ``name``, and what the key is for as ``purpose``
        :rtype: dict[str, str]
        :raises Refused: when the code does not work any more
        """
        settings, key = self.places.settings(), new_holder_key()
        address = web_address(url, allow_http=settings.allow_http)
        service = Service(address, key, settings=settings)
        try:
            said = await service.proves("/v1/people/keys", {"code": code, "name": machine_name()})
        finally:
            await service.close()
        write_private(self._folder / "key.pem", key_as_pem(key))
        about = {"url": address, **{name: str(said[name]) for name in ("person_id", "customer_id", "name")}}
        # a service from before keys had a purpose says none, and its keys may do all
        about |= {"purpose": str(said["key"].get("purpose") or "approve"), "thumbprint": str(said["key"]["thumbprint"])}
        write_private(self._folder / "person.json", json.dumps(about, indent=2).encode())
        return about

    def sign_out(self) -> None:
        """forget the key on this machine. The service is not told: that takes a call with it, which a revoked key cannot make.

        :return: nothing
        :rtype: None
        """
        if self._folder.exists():  # and when it cannot go, that is an error: a key that is still there is not "gone"
            shutil.rmtree(self._folder)

    def about(self) -> dict[str, Any]:
        """who is signed in here.

        :return: ``name``, ``url`` and their ids; empty for nobody
        :rtype: dict[str, Any]
        """
        return read_json(self._folder / "person.json")

    @asynccontextmanager
    async def _service(self) -> AsyncIterator[Service]:
        """the service, called as them.

        :return: it
        :rtype: AsyncIterator[Service]
        :raises ConnectorError: when nobody is signed in
        """
        about = self.about()
        if not about:
            raise ConnectorError(
                "nobody is signed in on this machine. `3tears-connector sign-in <address> <code>` does that"
            )
        service = Service(
            about["url"],
            read_key(self._folder / "key.pem"),
            token_path="/v1/people/token",  # noqa: S106 -- a path
            who={"customer_id": about["customer_id"], "person_id": about["person_id"]},
            settings=self.places.settings(),
        )
        try:
            yield service
        finally:
            await service.close()

    async def add_agent(self, name: str) -> str:
        """add an agent of theirs, or make another code for one.

        :param name: its name, without the person's
        :ptype name: str
        :return: the code
        :rtype: str
        :raises Refused: when the service says no
        """
        short = name.rsplit("/", 1)[-1]
        async with self._service() as service:
            had = {one["name"]: one["agent_id"] for one in await self._agents(service)}
            whole = f"{self.about()['name']}/{short}"
            agent_id = had.get(whole)
            if agent_id is None:
                agent_id = (await service.call("POST", "/v1/agents", {"name": short}))["agent_id"]
            return str((await service.call("POST", f"/v1/agents/{agent_id}/codes", {}))["code"])

    async def code(self, purpose: str) -> str:
        """a code for another machine, or program, of theirs.

        :param purpose: what its key is for: ``manage``, ``approve`` or ``add-agents``
        :ptype purpose: str
        :return: the code
        :rtype: str
        :raises Refused: when this machine's key may not
        """
        async with self._service() as service:
            return str((await service.call("POST", "/v1/me/codes", {"purpose": purpose}))["code"])

    async def session_code(self, name: str, *, direct: bool = False) -> Ticket:
        """what a session of theirs joins with: as the agent it was when it had this name before, or a new one.

        :param name: the session's name
        :ptype name: str
        :param direct: whether the session reaches the service past the proxy its environment names
        :ptype direct: bool
        :return: it
        :rtype: Ticket
        :raises Refused: when the service says no
        """
        settings = self.places.settings()
        async with self._service() as service:
            said = await service.call("POST", "/v1/agents/for-session", {"name": name})
        return Ticket(
            url=self.about()["url"],
            code=str(said["code"]),
            agent=str(said["agent"]["name"]),
            state=str(said["agent"]["state"]),
            ca=None if settings.ca_file is None else Path(settings.ca_file).read_text(encoding="utf-8"),
            allow_http=settings.allow_http,
            refuse_own_messages=settings.refuse_own_messages,
            direct=direct,
        )

    async def cut_off(self, name: str) -> None:
        """have every key of an agent of theirs refused. The agent stays, and so do its messages.

        :param name: the agent
        :ptype name: str
        :return: nothing
        :rtype: None
        :raises ConnectorError: when they have no such agent
        """
        whole = name if "/" in name else f"{self.about().get('name')}/{name}"
        async with self._service() as service:
            agent_id = next((one["agent_id"] for one in await self._agents(service) if one["name"] == whole), None)
            if agent_id is None:
                raise ConnectorError(f"you have no agent {whole}")
            await service.call("POST", f"/v1/agents/{agent_id}/revoke", {})

    async def contacts(self) -> list[dict[str, Any]]:
        """everybody they may write to, and what each is doing.

        :return: their inboxes, by name
        :rtype: list[dict[str, Any]]
        """
        found: list[dict[str, Any]] = []
        cursor = None
        async with self._service() as service:
            while True:
                more = "" if cursor is None else f"&cursor={cursor}"
                page = await service.call("GET", f"/v1/inboxes?may=send{more}")
                found += page["inboxes"]
                cursor = page.get("next")
                if cursor is None:
                    return sorted(found, key=lambda one: str(one["name"]))

    @staticmethod
    async def _agents(service: Service) -> list[dict[str, Any]]:
        """the person's agents."""
        found: list[dict[str, Any]] = (await service.call("GET", "/v1/agents"))["agents"]
        return found

    async def agents(self) -> list[dict[str, Any]]:
        """the person's agents, and what each is doing.

        :return: them
        :rtype: list[dict[str, Any]]
        """
        async with self._service() as service:
            return await self._agents(service)

    async def let_in(self, who: str, on: str, role: str) -> None:
        """let somebody write to an agent, or do more.

        :param who: a person, or an agent, by name
        :ptype who: str
        :param on: what: an agent's inbox by name, or everything of the person's
        :ptype on: str
        :param role: as what
        :ptype role: str
        :return: nothing
        :rtype: None
        """
        async with self._service() as service:
            await service.call("POST", "/v1/access", {"who": who, "on": on, "role": role})

    async def take_out(self, who: str, on: str) -> None:
        """let somebody in no more.

        :param who: who
        :ptype who: str
        :param on: what
        :ptype on: str
        :return: nothing
        :rtype: None
        """
        async with self._service() as service:
            await service.call("POST", "/v1/access/remove", {"who": who, "on": on})
