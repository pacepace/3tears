"""a person's side: signing in on a machine, adding agents, and letting others in.

**A person's key belongs on a machine of theirs where no agent works that they would not let act as them.** An agent with a shell
can read what its user can, and with this key it would be the person. Signing in says so.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from threetears.connector.places import AgentRecord, ConnectorError, Places, read_json, write_private
from threetears.connector.service import Service, key_as_pem, machine_name, new_holder_key, read_key, web_address

__all__ = ["People", "join"]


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

    async def sign_in(self, url: str, code: str) -> str:
        """sign in on this machine, with a code that works once.

        :param url: the service
        :ptype url: str
        :param code: the code
        :ptype code: str
        :return: the person's name
        :rtype: str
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
        write_private(self._folder / "person.json", json.dumps(about, indent=2).encode())
        return str(said["name"])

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
