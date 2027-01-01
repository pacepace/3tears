"""
two processes, a real NATS and a real database: nothing recorded is lost, whoever dies.

each pod is ``request_pod`` in a process of its own; the receiver is the real channel bridge, over HTTP. what is
pinned: a message recorded in one process is delivered by the other in under a second, told by NATS alone; with NATS
gone it is delivered at the next look, and once NATS is back it is told by NATS again, with nothing stale cached; a process killed without warning, holding the receiver's stream or having
just recorded, loses nothing, repeats nothing to a receiver that stayed up, and keeps each conversation's order; a
receiver killed before it confirmed is given the message again; an answer waits for an asker who was away; two agents
on two pods share one inbox, and when one pod is killed with messages its agent had not read, the other agent gets them;
an agent given a message again under a new number is told that number, and can read and answer it.
"""

from __future__ import annotations

import asyncio
import json
import signal
import sys
import time
from urllib.parse import urlsplit
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4, uuid7

import asyncpg
import httpx
import pytest

from threetears.conversations.requests import Address, register_requests
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.fixtures import NATS_TEST_IMAGE
from threetears.core.testing.services import running_nats
from threetears.mcp.channel import ChannelBridge
from threetears.nats import NatsClient

pytestmark = pytest.mark.integration

_POD = Path(__file__).with_name("request_pod.py")
_ASKER, _HELPER = str(Address.agent(uuid7())), str(Address.agent(uuid7()))
_ALICE = str(Address.user(uuid7()))
_ANN, _BOB = str(Address.agent(uuid7())), str(Address.agent(uuid7()))
_REVIEWS = str(Address.right("message.work", "messages.reviews"))
#: a pod that looks this seldom delivers only what it is told of
_NEVER = 600.0


class _Store:
    """the two calls the migration runner makes, on one connection."""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn

    async def execute(self, sql: str, *params: Any) -> str:
        return str(await self._conn.execute(sql, *params))

    async def query(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in await self._conn.fetch(sql, *params)]


class _Pod:
    """a running pod process."""

    def __init__(
        self, process: asyncio.subprocess.Process, port: int, http: httpx.AsyncClient, tag: str, name: str
    ) -> None:
        self.process = process
        self.name = name
        self.namespace = f"rp{tag}"
        self.schema = f"reqpods_{tag}"
        self.base = f"http://127.0.0.1:{port}"
        self._http = http

    async def post(self, path: str, **said: Any) -> str:
        response = await self._http.post(f"{self.base}{path}", json=said)
        assert response.status_code == 200, response.text
        return response.text

    async def say(self, text: str, conversation: Any, to: str = _HELPER) -> str:
        return await self.post("/say", **{"from": _ASKER}, to=to, text=text, conversation=str(conversation))

    async def read(self, agent: str, meta: dict[str, str]) -> None:
        """say, as the agent, that it read what an inbox's event told it of."""
        said = {"request_id": meta["request_id"], "to": meta["to"], "handover": int(meta["handover"])}
        key = {"Authorization": f"Bearer {agent}"}
        async with asyncio.timeout(20):
            while (response := await self._http.post(f"{self.base}/stream/read", json=said, headers=key)).is_error:
                # the bridge confirms after it has passed the message on: a read that overtakes that is refused
                assert response.status_code == 409, (response.status_code, response.text, said)
                await asyncio.sleep(0.05)

    async def kill(self) -> None:
        """end it as a crash does: no handler runs."""
        if self.process.returncode is None:
            self.process.send_signal(signal.SIGKILL)
            await self.process.wait()


class _Receiver:
    """the channel bridge an agent's machine runs, following one pod at a time."""

    def __init__(self, pod: _Pod, address: str = _HELPER) -> None:
        self.bridge = ChannelBridge(url=f"{pod.base}/stream", key=address, name="requests", max_backoff=1)
        self.got: list[dict[str, Any]] = []
        self.on_event: Callable[[], None] = lambda: None
        self._task = asyncio.create_task(self.bridge.follow(self._write))

    async def _write(self, message: dict[str, Any]) -> None:
        self.got.append(message["params"])
        self.on_event()

    def move_to(self, pod: _Pod) -> None:
        self.bridge.url = f"{pod.base}/stream"

    async def until(self, count: int, *, within: float = 30) -> list[str]:
        """what it was told, once there are ``count``."""
        async with asyncio.timeout(within):
            while len(self.got) < count:
                await asyncio.sleep(0.005)
        return [params["content"] for params in self.got]

    async def leave(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


class _Worker(_Receiver):
    """an agent working an inbox: it reads each message as it comes, until it is told to leave them unread."""

    def __init__(self, pod: _Pod, address: str) -> None:
        self.read: list[str] = []
        self.reading = True
        self._pod, self._address = pod, address
        self._work = asyncio.create_task(self._read_on())
        super().__init__(pod, address)

    async def _read_on(self) -> None:
        while True:
            if self.reading and len(self.read) < len(self.got):
                params = self.got[len(self.read)]
                await self._pod.read(self._address, params["meta"])
                self.read.append(params["content"])
            else:
                await asyncio.sleep(0.005)

    def still_working(self) -> None:
        """raise what stopped it, if anything did."""
        if self._work.done():
            self._work.result()

    async def leave(self) -> None:
        self._work.cancel()
        await asyncio.gather(self._work, return_exceptions=True)
        await super().leave()


class _Wire:
    """the connection to NATS, which a test cuts and mends, to the same server or another."""

    def __init__(self, upstream: str) -> None:
        self.upstream = upstream
        self.up = True
        self._open: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    async def __aenter__(self) -> _Wire:
        self._server = await asyncio.start_server(self._join, "127.0.0.1", 0)
        self.url = f"nats://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *_: object) -> None:
        self._server.close()
        self.cut()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def cut(self) -> None:
        self.up = False
        for writer in self._open:
            writer.transport.abort()

    async def _join(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if not self.up:
            writer.transport.abort()
            return
        at = urlsplit(self.upstream)
        far_reader, far_writer = await asyncio.open_connection(at.hostname, at.port)
        for source, sink in ((reader, far_writer), (far_reader, writer)):
            self._open.add(sink)
            self._tasks.add(asyncio.create_task(self._carry(source, sink)))

    async def _carry(self, source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        try:
            while data := await source.read(65536):
                sink.write(data)
                await sink.drain()
        except ConnectionError:
            pass  # the cut, seen from this side
        finally:
            self._open.discard(sink)
            sink.close()


Start = Callable[..., Awaitable[_Pod]]


@pytest.fixture
async def start(db_container: str, nats_container: str) -> AsyncIterator[Start]:
    """starts pods on one fresh schema and one NATS namespace; kills what is left of them."""
    tag = uuid4().hex[:12]
    schema = f"reqpods_{tag}"
    conn = await asyncpg.connect(db_container)
    pods: list[_Pod] = []
    customer = str(uuid7())
    try:
        await conn.execute(f'CREATE SCHEMA "{schema}"')
        await conn.execute(f'SET search_path TO "{schema}", public')
        runner = MigrationRunner()
        register_requests(runner)
        await runner.apply_for_agent_schema(_Store(conn))
        async with httpx.AsyncClient(timeout=30, trust_env=False) as http:

            async def begin(
                *,
                look_every: float = 1.0,
                confirm_within: float = 2.0,
                nats: str | None = None,
                works: dict[str, list[str]] | None = None,
                inbox_unread: int = 1,
            ) -> _Pod:
                config = {
                    "name": f"pod-{len(pods)}",
                    "database": db_container,
                    "schema": schema,
                    "nats": nats or nats_container,
                    "namespace": f"rp{tag}",
                    "customer": customer,
                    "look_every": look_every,
                    "confirm_within": confirm_within,
                    "works": works or {},
                    "inbox_unread": inbox_unread,
                }
                process = await asyncio.create_subprocess_exec(
                    sys.executable, str(_POD), json.dumps(config), stdout=asyncio.subprocess.PIPE
                )
                assert process.stdout is not None
                async with asyncio.timeout(60):
                    line = (await process.stdout.readline()).decode()
                assert line.startswith("ready "), f"the pod did not start: {line!r}"
                pods.append(_Pod(process, int(line.split()[1]), http, tag, str(config["name"])))
                return pods[-1]

            yield begin
    finally:
        for pod in pods:
            await pod.kill()
        await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await conn.close()


def _in_order(texts: list[str]) -> None:
    """each conversation's messages (``<conversation>:<n>``) came in the order they were recorded."""
    for name in {text.split(":")[0] for text in texts}:
        numbers = [int(text.split(":")[1]) for text in texts if text.startswith(f"{name}:")]
        assert numbers == sorted(numbers), texts


async def test_it_crosses_in_under_a_second_told_by_nats_alone(start: Start) -> None:
    here, there = await start(look_every=_NEVER), await start(look_every=_NEVER)
    receiver = _Receiver(there)
    talk, took = uuid7(), []
    await here.say("0", talk)
    await receiver.until(1)
    for n in range(1, 10):
        began = time.monotonic()
        await here.say(str(n), talk)
        await receiver.until(n + 1)
        took.append(time.monotonic() - began)
    assert [params["content"] for params in receiver.got] == [str(n) for n in range(10)]
    # the middle one: a busy machine may hold up one of them, never half
    assert sorted(took)[len(took) // 2] < 1.0, took
    await receiver.leave()


async def test_it_arrives_with_nats_gone(start: Start) -> None:
    with running_nats("port: 4222\njetstream {}\n", image=NATS_TEST_IMAGE) as server:
        here, there = await start(nats=server.uri), await start(nats=server.uri)
        receiver = _Receiver(there)
        talk = uuid7()
        await here.say("with it", talk)
        await receiver.until(1)
    await here.say("without it", talk)
    assert await receiver.until(2) == ["with it", "without it"]
    await receiver.leave()


@pytest.mark.parametrize("back", ["the same server", "a new, empty server"])
async def test_nats_cut_and_back_loses_nothing(start: Start, nats_container: str, back: str) -> None:
    with running_nats("port: 4222\njetstream {}\n", image=NATS_TEST_IMAGE) as other:
        async with _Wire(nats_container) as wire:
            # a look this far apart delivers what the outage hid, and could not pass for NATS's own speed
            here, there = await start(look_every=15, nats=wire.url), await start(look_every=15, nats=wire.url)
            receiver = _Receiver(there)
            talk = uuid7()
            await here.say("a:0", talk)
            await receiver.until(1)
            wire.cut()
            for n in range(1, 4):
                await here.say(f"a:{n}", talk)
            await receiver.until(4, within=60)
            wire.upstream, wire.up = (other.uri if back.startswith("a new") else nats_container), True
            took: list[float] = []
            async with asyncio.timeout(120):  # the client's own pauses between tries to reconnect are up to 20 s
                while sum(each < 1.0 for each in took[-5:]) < 5:
                    began, count = time.monotonic(), len(receiver.got)
                    await here.say(f"a:{count}", talk)
                    await receiver.until(count + 1, within=60)
                    took.append(time.monotonic() - began)
            texts = [params["content"] for params in receiver.got]
            assert texts == [f"a:{n}" for n in range(len(texts))]  # each once, in order, across the outage
            await receiver.leave()


async def test_a_row_cached_before_the_outage_does_not_outlive_it(start: Start, nats_container: str) -> None:
    async with _Wire(nats_container) as wire:
        pod = await start(nats=wire.url)
        client = await NatsClient.connect(
            nats_url=nats_container, nats_subject_namespace=pod.namespace, client_name="onlooker"
        )
        async with client:
            l2 = await client.kv_bucket(name="collections")

            async def held() -> bool:
                return any("conversation_requests." in key and asked in key for key in await l2.list_keys())

            said = {"from": _ASKER, "to": _ALICE, "text": "which tile?", "conversation": str(uuid7())}
            asked = await pod.post("/ask", **said)
            await pod.post("/look", request_id=asked)
            assert await held()
            wire.cut()
            await pod.post("/answer", request_id=asked, by=_ALICE, text="tile 3")
            assert await held()  # the old row: its delete waits in the pod's client
            wire.up = True
            async with asyncio.timeout(60):
                while await held():
                    await asyncio.sleep(0.2)


@pytest.mark.parametrize("dies", ["the pod holding the stream", "the pod that recorded"])
async def test_a_pod_killed_part_way_loses_nothing(start: Start, dies: str) -> None:
    here, there = await start(), await start()
    receiver = _Receiver(there)
    talks = {name: uuid7() for name in ("a", "b", "c")}
    sent = [f"{name}:{n}" for n in range(8) for name in talks]
    at_risk, left = (there, here) if dies == "the pod holding the stream" else (here, there)
    reached = asyncio.Event()
    receiver.on_event = lambda: reached.set() if len(receiver.got) >= 5 else None
    for text in sent:
        await here.say(text, talks[text.split(":")[0]])
    async with asyncio.timeout(30):
        await reached.wait()
    await at_risk.kill()
    receiver.move_to(left)
    texts = await receiver.until(len(sent))
    await asyncio.sleep(3)  # past the time a claim lapses: a repeat would have come
    texts = [params["content"] for params in receiver.got]
    assert sorted(texts) == sorted(sent)  # all of them, each once
    _in_order(texts)
    await receiver.leave()


async def test_a_receiver_killed_before_it_confirmed_is_told_again(start: Start) -> None:
    here, there = await start(), await start()
    talk = uuid7()
    first = _Receiver(there)

    def die() -> None:
        raise asyncio.CancelledError  # it had the message in hand, and never said so

    first.on_event = die
    await here.say("a:1", talk)
    await here.say("a:2", talk)
    assert await first.until(1) == ["a:1"]
    await first.leave()
    second = _Receiver(here)
    assert await second.until(2) == ["a:1", "a:2"]
    await second.leave()


async def test_an_answer_waits_for_an_asker_who_was_away(start: Start) -> None:
    here, there = await start(), await start()
    asked = await here.post("/ask", **{"from": _ASKER}, to=_ALICE, text="which tile?", conversation=str(uuid7()))
    await here.post("/answer", request_id=asked, by=_ALICE, text="tile 3")
    await here.kill()
    asker = _Receiver(there, _ASKER)
    await asker.until(2)
    assert [params["meta"]["event"] for params in asker.got] == ["answered", "settled"]
    assert all("tile 3" in p["content"] and p["meta"]["request_id"] == asked for p in asker.got)
    await asker.leave()


async def test_two_agents_share_an_inbox_and_one_pod_is_killed(start: Start, db_container: str) -> None:
    """every message is read by one agent, once; what the killed pod's agent had and had not read goes to the other."""
    unread, works = 5, {_REVIEWS: [_ANN, _BOB]}
    here, there = [await start(works=works, inbox_unread=unread) for _ in range(2)]
    ann, bob = _Worker(here, _ANN), _Worker(there, _BOB)
    talks = {f"talk{n}": uuid7() for n in range(20)}
    sent: list[str] = []

    async def record(numbers: range, pods: list[_Pod]) -> None:
        """the next messages of every conversation, each conversation's in order."""

        async def one(at: int, name: str) -> None:
            for n in numbers:
                await pods[at % len(pods)].say(f"{name}:{n}", talks[name], _REVIEWS)
                sent.append(f"{name}:{n}")

        await asyncio.gather(*(one(at, name) for at, name in enumerate(talks)))

    conn = await asyncpg.connect(db_container)
    await conn.execute(f'SET search_path TO "{here.schema}", public')
    try:
        await record(range(5), [here, there])
        async with asyncio.timeout(120):
            while len(ann.read) < 10 or len(bob.read) < 10:
                ann.still_working()
                bob.still_working()
                await asyncio.sleep(0.01)
            ann.reading = False  # she goes on taking messages, and reads no more of them
            await record(range(5, 7), [here, there])
            while len(ann.got) < len(ann.read) + unread:
                ann.still_working()
                bob.still_working()
                await asyncio.sleep(0.01)
        await here.kill()
        await ann.leave()
        lost = [params["content"] for params in ann.got[len(ann.read) :]]
        assert len(lost) == unread and not set(lost) & set(bob.read)
        await there.post("/gone", agent=_ANN)
        await record(range(7, 10), [there])
        async with asyncio.timeout(120):
            while len(ann.read) + len(bob.read) < len(sent):
                bob.still_working()
                await asyncio.sleep(0.01)
        await asyncio.sleep(3)  # past the time a claim lapses: a repeat would have come
        assert sorted(ann.read + bob.read) == sorted(sent) and len(sent) == 200  # each once, by one of them
        assert set(lost) <= set(bob.read)
        _in_order(ann.read)
        _in_order(bob.read)
        rows = await conn.fetch(
            "SELECT r.payload->'request'->>'text' AS text, d.taken_by, d.handover FROM conversation_request_deliveries d"
            " JOIN conversation_requests r USING (customer_id, request_id) WHERE d.status = 'read'"
        )
        assert {row["text"]: row["taken_by"] for row in rows} == {
            **dict.fromkeys(ann.read, _ANN),
            **dict.fromkeys(bob.read, _BOB),
        }
        assert all(row["handover"] >= 2 for row in rows if row["text"] in lost)
    finally:
        await conn.close()
        await ann.leave()
        await bob.leave()


@pytest.mark.parametrize("how", ["left the inbox and came back", "was gone and came back", "its pod died"])
async def test_an_agent_given_its_message_again_can_finish_it(start: Start, how: str) -> None:
    """the bridge stays up all along: it tells the new number, which is the one that counts."""
    here, there = [await start(works={_REVIEWS: [_ANN]}, confirm_within=600) for _ in range(2)]
    ann, pod = _Receiver(here, _ANN), here
    if how == "its pod died":  # with the message told and not confirmed

        def die() -> None:
            ann.on_event = lambda: None
            here.process.send_signal(signal.SIGKILL)

        ann.on_event, pod = die, there
    asked = await there.post("/ask", **{"from": _ASKER}, to=_REVIEWS, text="which tile?", conversation=str(uuid7()))
    await ann.until(1)
    if how == "its pod died":
        await here.process.wait()
        assert await there.post("/reopen_claims", worker=here.name) == "1"
        ann.move_to(there)
    elif how == "was gone and came back":
        await here.post("/gone", agent=_ANN)
        assert await here.post("/give_back", inbox=_REVIEWS) == "0"
        await here.post("/gone", agent=_ANN, gone=False)
    else:
        await here.post("/works", inbox=_REVIEWS, agents=[])
        assert await here.post("/give_back", inbox=_REVIEWS) == "0"
        await here.post("/works", inbox=_REVIEWS, agents=[_ANN])
    await ann.until(2)
    first, again = [params["meta"] for params in ann.got]
    assert first["request_id"] == again["request_id"] == asked
    assert (first["handover"], again["handover"]) == ("1", "2")
    await pod.read(_ANN, again)
    await pod.post("/answer", request_id=asked, by=_ANN, text="tile 3", handover=int(again["handover"]))
    assert await pod.post("/look", request_id=asked) == "answered"
    await ann.leave()
