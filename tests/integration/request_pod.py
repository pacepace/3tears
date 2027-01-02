"""
one pod of an app on conversation requests, run as its own process by ``test_requests_two_processes``.

it holds nothing the other pod can see but the database and NATS: a registry with its invalidation listener, the
request collections, a broker, a sender and the stream's HTTP door, served by uvicorn. ``POST /say`` records a
message and ``POST /ask`` a question; ``POST /answer`` answers one and ``POST /look`` reads one. ``POST /gone`` tells
it whether an agent's session is over, ``POST /works`` who works an inbox now, ``POST /give_back`` has an inbox's messages
returned to it, and ``POST /reopen_claims`` the claims of a pod that died. it prints ``ready <port>`` once it serves.
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any
from uuid import UUID

import asyncpg
import uvicorn

from threetears.conversations.requests import (
    Address,
    Answerer,
    CollectionRequestStore,
    ConversationRequest,
    ConversationRequestsCollection,
    DeliverySender,
    Inboxes,
    NewRequest,
    RequestAnswersCollection,
    RequestBroker,
    RequestDeliveriesCollection,
    RequestKind,
    SessionVerifier,
    StreamChannel,
    stream_app,
)
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections import init_connection
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.nats import NatsClient

__all__ = ["serve"]


class _Everyone:
    """an address resolver for a pod whose requests name people and agents alone: each address is itself."""

    async def expand(self, customer_id: UUID, address: Address) -> tuple[Address, ...]:
        return (address,)

    async def fills(self, customer_id: UUID, address: Address, who: Address) -> bool:
        return False


class _Works(Inboxes):
    """who works which inbox, as the pod was started with, and which agents it was told are gone."""

    def __init__(self, works: Mapping[str, Sequence[str]]) -> None:
        self._works = {
            Address.parse(name): tuple(Address.parse(agent) for agent in agents) for name, agents in works.items()
        }
        self.gone: frozenset[Address] = frozenset()

    def now_works(self, inbox: Address, agents: Sequence[Address]) -> None:
        self._works = {**self._works, inbox: tuple(agents)}

    def names_inbox(self, address: Address) -> bool:
        return address in self._works

    async def worked_by(self, customer_id: UUID, agent: Address) -> Sequence[Address]:
        return [name for name, agents in self._works.items() if agent in agents]

    async def may_work(self, customer_id: UUID, inbox: Address, agent: Address) -> bool:
        return agent in self._works.get(inbox, ())

    async def agents_of(self, customer_id: UUID, inbox: Address) -> Sequence[Address]:
        return self._works.get(inbox, ())

    async def may_send(self, request: ConversationRequest, inbox: Address) -> bool:
        return True

    async def holds_back(self, request: ConversationRequest, reader: Address) -> str | None:
        return None

    async def is_gone(self, customer_id: UUID, agent: Address) -> bool:
        return agent in self.gone


async def serve(config: Mapping[str, Any]) -> None:
    """run the pod until it is killed.

    :param config: ``name``, ``database``, ``schema``, ``nats``, ``namespace``, ``customer``, ``look_every``,
        ``confirm_within``, ``works`` (the agents of each inbox) and ``inbox_unread`` (of
        questions, and of plain messages)
    :ptype config: Mapping[str, Any]
    :return: nothing
    :rtype: None
    """
    customer = UUID(config["customer"])
    pool = await asyncpg.create_pool(
        config["database"],
        min_size=1,
        max_size=5,
        server_settings={"search_path": f'"{config["schema"]}",public'},
        init=init_connection,
    )
    nats = await NatsClient.connect(
        nats_url=config["nats"], nats_subject_namespace=config["namespace"], client_name=config["name"]
    )
    registry = CollectionRegistry()
    registry.configure(l3_pool=SqlL3Backend(pool), l2_client=nats, kv_key_scope=config["name"])
    core = DefaultCoreConfig()
    store = CollectionRequestStore(
        requests=ConversationRequestsCollection(registry, core, pool, nats_client=nats),
        answers=RequestAnswersCollection(registry, core, pool, nats_client=nats),
        deliveries=RequestDeliveriesCollection(registry, core, pool, nats_client=nats),
    )
    inboxes = _Works(config["works"])
    broker = RequestBroker(
        store=store,
        resolver=_Everyone(),
        verifier=SessionVerifier(),
        stores_notices_for=lambda asker: asker.is_agent,
        inboxes=inboxes,
    )
    stream = StreamChannel(heartbeat=5, look_every=config["look_every"])
    sender = DeliverySender(
        broker=broker,
        store=store,
        routes={"agent": stream},
        worker=config["name"],
        confirm_within=timedelta(seconds=config["confirm_within"]),
        inbox_unread=config["inbox_unread"],
        inbox_unread_messages=config["inbox_unread"],
    )
    broker.add_listener(sender)
    await registry.start_invalidation_listener(nats)
    sender.follow_rows(registry)

    async def who(headers: Mapping[str, str]) -> tuple[UUID, Address] | None:
        return customer, Address.parse(headers["authorization"].removeprefix("Bearer "))

    door = stream_app(channel=stream, sender=sender, broker=broker, authenticate=who)

    async def control(path: str, said: dict[str, Any]) -> str:
        if path == "/answer":
            answerer = Answerer(address=Address.parse(said["by"]), proved_by="session")
            await broker.answer(
                customer, UUID(said["request_id"]), answerer, text=said["text"], handover=said.get("handover")
            )
            return str(said["request_id"])
        if path == "/gone":
            agent = {Address.parse(said["agent"])}
            inboxes.gone = inboxes.gone | agent if said.get("gone", True) else inboxes.gone - agent
            return ""
        if path == "/works":
            inboxes.now_works(Address.parse(said["inbox"]), [Address.parse(agent) for agent in said["agents"]])
            return ""
        if path == "/give_back":
            return str(len(await broker.give_back(customer, Address.parse(said["inbox"]))))
        if path == "/reopen_claims":
            return str(len(await broker.reopen_claims_of([said["worker"]])))
        if path == "/look":
            found = await store.get(customer, UUID(said["request_id"]))
            return found.status.value if found is not None else ""
        request = await broker.record(
            NewRequest(
                customer_id=customer,
                kind=RequestKind.MESSAGE if path == "/say" else RequestKind.QUESTION,
                asker=Address.parse(said["from"]),
                to=[Address.parse(said["to"])],
                text=said["text"],
                conversation_id=UUID(said["conversation"]),
            )
        )
        return str(request.request_id)

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"].startswith("/stream"):
            await door(scope, receive, send)
            return
        answer = await control(scope["path"], json.loads((await receive())["body"]))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": answer.encode()})

    listening = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
    serving = asyncio.create_task(server.serve(sockets=[listening]))
    while not server.started:
        await asyncio.sleep(0.01)
    sys.stdout.write(f"ready {listening.getsockname()[1]}\n")
    sys.stdout.flush()
    await serving


if __name__ == "__main__":
    asyncio.run(serve(json.loads(sys.argv[1])))
