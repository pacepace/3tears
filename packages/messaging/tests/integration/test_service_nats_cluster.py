"""the service on three NATS servers in operator mode, each bucket on all three in memory: one may stop, and then another."""

from __future__ import annotations

import asyncio
import contextlib
import random
import socket
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import nats
import pytest
from nats.js.api import StorageType, StreamConfig
from nats.js.errors import APIError, ServiceUnavailableError

from threetears.core.testing.fixtures import NATS_TEST_IMAGE
from threetears.core.testing.services import running_nats
from threetears.messaging.service.buckets import BUCKETS, Bucket

from .nats_operator import Operator
from .service_pods import AgentSession, Service, running_service

pytestmark = [
    pytest.mark.integration,
    pytest.mark.process_only,
    pytest.mark.asyncio(loop_scope="module"),
]

_MIB = 1024 * 1024
#: the account's limit, for which every replica counts
_MEMORY = 64 * _MIB
#: how many consumers a pod that just connected again may have, those it replaced included
_CONSUMERS = 50
#: how long a pod may take to end by itself once NATS is back and lost everything: services/messaging/README.md says so
_ENDS_WITHIN = 30


class _Door:
    """an address that stays while the server behind it comes and goes: one that starts again has another port."""

    def __init__(self) -> None:
        self.behind: int | None = None
        self._shut = False
        self._open: set[asyncio.StreamWriter] = set()
        self._server: asyncio.Server | None = None

    async def open(self) -> str:
        """listen; the address."""
        self._server = await asyncio.start_server(self._through, "127.0.0.1", 0)
        return f"nats://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def _through(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._open.add(writer)
        try:
            if self.behind is not None and not self._shut:
                there, back = await asyncio.open_connection("127.0.0.1", self.behind)
                self._open.add(back)
                await asyncio.wait(
                    [asyncio.create_task(_pour(reader, back)), asyncio.create_task(_pour(there, writer))],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                back.close()
                self._open.discard(back)
        except OSError:
            pass  # NOSILENT: the server is gone, and so is this connection
        finally:
            writer.close()
            self._open.discard(writer)

    def close(self) -> None:
        """listen no more, and end what is open."""
        if self._server is not None:
            self._server.close()
        self.shut()

    def shut(self) -> None:
        """end what is open and let nobody through, until :meth:`unshut`."""
        self._shut = True
        for writer in self._open:
            writer.close()

    def unshut(self) -> None:
        """let through again."""
        self._shut = False


async def _pour(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """write on whatever is read, until either end closes."""
    with contextlib.suppress(OSError):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()


def _free_ports(count: int) -> list[int]:
    """ports nobody listens on, below those the system hands out: a server that is stopped finds its own free again."""
    free: list[int] = []
    for port in random.sample(range(20000, 32000), 200):
        with socket.socket() as one, contextlib.suppress(OSError):
            one.bind(("127.0.0.1", port))
            free.append(port)
        if len(free) == count:
            return free
    raise RuntimeError("no free ports")


class _Cluster:
    """three servers that know of each other, each of which can be stopped and started again."""

    def __init__(self, operator: Operator, disks: Path) -> None:
        self._operator, self._disks = operator, disks
        self._running: dict[str, Any] = {}
        self._doors: dict[str, _Door] = {}
        self._others: dict[str, _Door] = {}
        self._addresses: dict[str, str] = {}
        self.urls: dict[str, str] = {}
        #: the same servers by addresses of their own, for one pod that is to lose them while the others do not
        self.other_urls: tuple[str, ...] = ()
        self._ports = {f"nats-{at}": port for at, port in enumerate(_free_ports(3))}

    async def start(self, name: str) -> None:
        """start one. Its disk is as it was left, and its memory empty."""
        routes = ", ".join(f'"nats-route://127.0.0.1:{port}"' for other, port in self._ports.items() if other != name)
        config = (
            f"{self._operator.config}server_name: {name}\n"
            f"jetstream {{ store_dir: /tmp/{name}, max_mem: 128M, max_file: 64M }}\n"
            f'cluster {{ name: three, listen: "127.0.0.1:{self._ports[name]}", routes: [{routes}], no_advertise: true }}\n'
        )
        self._running[name] = running_nats(config, image=NATS_TEST_IMAGE, keep=self._disks / name)
        server = await asyncio.to_thread(self._running[name].__enter__)
        self._doors[name].behind = self._others[name].behind = urlsplit(server.uri).port
        self.urls[name] = self._addresses[name]

    async def stop(self, name: str) -> None:
        """stop one at once, as a machine that is gone."""
        await asyncio.to_thread(self._running.pop(name).__exit__, None, None, None)
        del self.urls[name]

    def cut(self, off: bool) -> None:
        """part whoever came by :attr:`other_urls` from the servers, which go on, or join them again."""
        for door in self._others.values():
            if off:
                door.shut()
            else:
                door.unshut()

    async def __aenter__(self) -> _Cluster:
        for name in self._ports:
            self._doors[name], self._others[name] = _Door(), _Door()
            self.other_urls = (*self.other_urls, await self._others[name].open())
            self._addresses[name] = await self._doors[name].open()
            await self.start(name)
        return self

    async def __aexit__(self, *_why: object) -> None:
        for name in list(self._running):
            await self.stop(name)
        for door in (*self._doors.values(), *self._others.values()):
            door.close()


@contextlib.asynccontextmanager
async def _asked(cluster: _Cluster, credentials: Path) -> AsyncIterator[Any]:
    """JetStream as the account sees it."""
    connection = await nats.connect(list(cluster.urls.values()), user_credentials=f"{credentials}")
    try:
        yield connection.jetstream(timeout=5)
    finally:
        await connection.close()


async def _until_it_answers(cluster: _Cluster, credentials: Path) -> None:
    """wait until the three have agreed on who leads."""
    async with asyncio.timeout(60):
        while True:
            with contextlib.suppress(Exception):  # whatever it says before it is ready
                async with _asked(cluster, credentials) as js:
                    await js.account_info()
                    return
            await asyncio.sleep(0.2)


async def _tokens(agent: AgentSession, proof: dict[str, str] | None = None) -> tuple[int, str]:
    """what asking for a new token gives, with a new proof or one from before: the status, and the refusal's code."""
    who = {"customer_id": agent.added["customer_id"], "agent_id": agent.id}
    try:
        answer = await agent.pod.call("POST", "/v1/agents/token", proof or agent.proof("/v1/agents/token"), who)
    except httpx.TransportError:
        return 503, "away"
    return answer.status_code, "" if answer.status_code == 200 else answer.json()["refusal"]["code"]


async def _until_tokens(agent: AgentSession, within: float) -> None:
    """wait until a token is given again."""
    async with asyncio.timeout(within):
        while (await _tokens(agent))[0] != 200:
            await asyncio.sleep(0.5)


class _Talk:
    """one agent that sends and one that reads, for as long as the test likes."""

    def __init__(self, asks: AgentSession, helps: AgentSession) -> None:
        self.asks, self.helps = asks, helps
        self.sent: set[str] = set()
        self.read: set[str] = set()

    async def reads(self) -> None:
        """read whatever comes, over a new stream when one ends."""
        while True:
            with contextlib.suppress(AssertionError, StopAsyncIteration, OSError, httpx.TransportError):
                async with self.helps.stream() as events:
                    async for name, body in events:
                        if name == "delivery":
                            self.read.add(body["message_id"])
                            await self.helps.does("POST", "/v1/read", self.helps.of(body))
            await asyncio.sleep(0.2)

    async def sends(self, count: int) -> list[str]:
        """send some, five a second. Each is taken at once: a message needs no NATS."""
        mine = []
        for at in range(count):
            one = await self.asks.sends_however(self.helps.name, f"{at}", turn={"opened_by": "person"})
            self.sent.add(one)
            mine.append(one)
            await asyncio.sleep(0.2)
        return mine

    async def arrive(self, which: list[str], within: float) -> None:
        """wait for them."""
        async with asyncio.timeout(within):
            while not set(which) <= self.read:
                await asyncio.sleep(0.1)


async def _ready(service: Service) -> list[int]:
    """whether each pod says it is ready."""
    return [(await pod.call("GET", "/readyz")).status_code for pod in service.pods]


async def test_servers_may_stop_one_or_two_or_all_and_no_message_is_lost(db_container: str, tmp_path: Path) -> None:
    operator = Operator(_MEMORY)
    async with _Cluster(operator, tmp_path / "nats") as cluster:
        everything = operator.credentials(tmp_path / "all.creds", [">"])
        await _until_it_answers(cluster, everything)

        def login(namespace: str) -> dict[str, str]:
            more = {
                "THREETEARS_NATS_URL": ",".join(cluster.urls.values()),
                "THREETEARS_MESSAGING_NATS_REPLICAS": "3",
            }
            return operator.login(tmp_path)(namespace) | more

        async with running_service(db_container, "", tmp_path, login=login) as service:
            await service.start(restarts=True)
            other = await service.start(restarts=True)
            owner = await service.person()
            asks, helps = await owner.agent("asks"), await owner.agent("helps", pod=other)
            talk = _Talk(asks, helps)
            reading = asyncio.create_task(talk.reads())
            try:
                await talk.arrive(await talk.sends(3), 30)
                leaders = await _made_on_three(cluster, everything)
                # the server that leads the proofs, so that a new leader is needed for the next token
                await cluster.stop(leaders["messaging_proofs"])
                sending = asyncio.create_task(talk.sends(40))
                await _until_tokens(asks, 30)
                await talk.arrive(await sending, 30)
                assert await _ready(service) == [200, 200]

                used = [asks.proof("/v1/agents/token") for _ in range(3)]
                assert [(await _tokens(asks, proof))[0] for proof in used] == [200, 200, 200]
                await cluster.stop(next(iter(cluster.urls)))
                sending = asyncio.create_task(talk.sends(20))
                # that it cannot be told, and not that the proof is bad: the agent would think its key is
                assert await _tokens(asks) == (503, "try_again")
                no_code = await owner.call("POST", f"/v1/agents/{asks.id}/codes")
                assert (no_code.status_code, no_code.json()["refusal"]["code"]) == (503, "try_again")
                await asks.does("POST", "/v1/claim/renew")
                await talk.arrive(await sending, 90)
                assert await _ready(service) == [200, 200]

                for name in ("nats-0", "nats-1", "nats-2"):
                    if name not in cluster.urls:
                        await cluster.start(name)
                await _until_tokens(asks, 120)
                assert all(status != 200 for status, _ in [await _tokens(asks, proof) for proof in used])
                await talk.arrive(await talk.sends(5), 30)
                await _made_on_three(cluster, everything)
                assert talk.read == talk.sent

                # all three: NATS says the buckets are as old as before, and they are empty
                used = [asks.proof("/v1/agents/token") for _ in range(3)]
                assert [(await _tokens(asks, proof))[0] for proof in used] == [200, 200, 200]
                for name in list(cluster.urls):
                    await cluster.stop(name)
                sending = asyncio.create_task(talk.sends(5))
                for name in ("nats-0", "nats-1", "nats-2"):
                    await cluster.start(name)
                async with asyncio.timeout(60):
                    while (answers := [await _tokens(asks, proof) for proof in used])[0][0] == 503:
                        if await _holds_proofs(cluster, everything):
                            break
                        await asyncio.sleep(0.5)
                assert all(status != 200 for status, _ in answers)
                await talk.arrive(await sending, 90)
                # each of the two that ran ends, once, and is started again: it may have missed a right taken away
                for pod in service.pods:
                    await pod.ended_and_back(1, within=_ENDS_WITHIN)
                # a pod that starts now finds the log of changes empty, under the name it had, and begins from there
                async with asyncio.timeout(40):
                    await service.start(restarts=True)
                renewing = asyncio.create_task(_renewed(asks, helps))
                try:
                    await _until_tokens(asks, 150)
                finally:
                    renewing.cancel()
                await talk.arrive(await talk.sends(5), 30)
                await _made_on_three(cluster, everything, pods=3)
                assert talk.read == talk.sent
                assert [pod.outdated for pod in service.pods] == [1, 1, 0]
            finally:
                reading.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reading


async def _numbered(cluster: _Cluster, credentials: Path) -> int:
    """the last number the log of changes gave."""
    async with asyncio.timeout(60):
        while True:
            with contextlib.suppress(Exception):  # whatever it says before it is ready
                async with _asked(cluster, credentials) as js:
                    for info in await js.streams_info():
                        if str(info.config.name).endswith(BUCKETS[Bucket.CHANGES].name):
                            return int(info.state.last_seq)
            await asyncio.sleep(0.2)


async def test_a_right_taken_away_unheard_is_gone_after_every_server_restarted(
    db_container: str, tmp_path: Path
) -> None:
    """a pod that lost NATS, and hears of no right taken away meanwhile, finds the log empty or renumbered when it is
    back. It ends by itself, once, and refuses as soon as it is started again: with the new numbers past the last it knew,
    and with them below it."""
    operator = Operator(_MEMORY)
    async with _Cluster(operator, tmp_path / "nats") as cluster:
        everything = operator.credentials(tmp_path / "all.creds", [">"])
        await _until_it_answers(cluster, everything)

        def login(namespace: str) -> dict[str, str]:
            more = {
                "THREETEARS_NATS_URL": ",".join(cluster.urls.values()),
                "THREETEARS_MESSAGING_NATS_REPLICAS": "3",
            }
            return operator.login(tmp_path)(namespace) | more

        async with running_service(db_container, "", tmp_path, login=login) as service:
            here = await service.start(restarts=True)
            cut_off = await service.start(restarts=True, THREETEARS_NATS_URL=",".join(cluster.other_urls))
            owner, other = await service.person(), await service.person()
            asks = await owner.agent("asks")
            theirs = await other.agent("theirs", pod=cut_off)
            let, unlike = {"who": other.name, "on": asks.name}, {"who": "root", "on": asks.name}

            async def says() -> int:
                words = {"from": theirs.name, "to": asks.name, "text": "one"}
                return (await theirs.call("POST", "/v1/messages", words)).status_code

            async def until(status: int, within: float) -> None:
                async with asyncio.timeout(within):
                    while (said := await says()) != status:
                        assert said in {200, 403, 503}
                        await asyncio.sleep(0.2)

            renewing = asyncio.create_task(_renewed(theirs))
            try:
                for times, passes in enumerate((True, False), start=1):
                    before = await _numbered(cluster, everything)
                    await owner.does("POST", "/v1/access", let | {"role": "MessageSender"})
                    await until(200, 30)
                    known = await _numbered(cluster, everything)
                    assert known > before
                    cluster.cut(off=True)
                    await owner.does("POST", "/v1/access/remove", let)
                    assert await says() == 200, "the pod was to hear nothing of it"
                    for name in list(cluster.urls):
                        await cluster.stop(name)
                    for name in ("nats-0", "nats-1", "nats-2"):
                        await cluster.start(name)
                    await _until_it_answers(cluster, everything)
                    await here.ended_and_back(times, within=_ENDS_WITHIN)
                    async with asyncio.timeout(90):
                        while (since := await _numbered(cluster, everything)) <= known and passes:
                            await owner.does("POST", "/v1/access", unlike | {"role": "MessageSender"})
                            await owner.does("POST", "/v1/access/remove", unlike)
                    assert since > known if passes else since < before
                    cluster.cut(off=False)
                    await cut_off.ended_and_back(times, within=_ENDS_WITHIN)
                    assert await says() == 403
                # what is given from now on is followed, and nothing ends again
                await owner.does("POST", "/v1/access", let | {"role": "MessageSender"})
                await until(200, 10)
                await owner.does("POST", "/v1/access/remove", let)
                await until(403, 10)
                for pod in service.pods:
                    await pod.ready()
                assert (here.outdated, cut_off.outdated) == (2, 2)
            finally:
                renewing.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await renewing


async def _renewed(*agents: AgentSession) -> None:
    """keep their claims, as their connectors do."""
    while True:
        for agent in agents:
            with contextlib.suppress(httpx.TransportError):  # its pod is being started again
                await agent.does("POST", "/v1/claim/renew")
        await asyncio.sleep(20)


async def _holds_proofs(cluster: _Cluster, credentials: Path) -> bool:
    """whether the proofs' bucket is there again and was written to."""
    with contextlib.suppress(Exception):  # whatever it says before it is ready
        async with _asked(cluster, credentials) as js:
            return any(
                str(info.config.name).endswith(BUCKETS[Bucket.PROOFS].name) and info.state.messages > 1
                for info in await js.streams_info()
            )
    return False


async def _made_on_three(cluster: _Cluster, credentials: Path, *, pods: int = 2) -> dict[str, str]:
    """every stream there is: the five buckets, in memory on all three, with their limits; who leads each.

    Only the changes have consumers, no more for each pod than ``services/messaging/README.md`` says.
    """
    async with _asked(cluster, credentials) as js:
        # while the replicas of a stream have not chosen a leader, NATS answers late, or not, or leaves it out
        listed: list[Any] = []
        consumers: dict[str, int] = {}
        async with asyncio.timeout(60):
            while len(consumers) < len(BUCKETS):
                with contextlib.suppress(nats.errors.TimeoutError, ServiceUnavailableError):
                    listed = await js.streams_info()
                    consumers = {one.config.name: len(await js.consumers_info(one.config.name)) for one in listed}
                await asyncio.sleep(0.2)
        found = {str(info.config.name).split("-", 1)[1]: info for info in listed}
        assert {name: info.config.max_bytes for name, info in found.items()} == {
            made.name: made.max_bytes for made in BUCKETS.values()
        }
        for name, info in found.items():
            assert (info.config.num_replicas, info.config.storage) == (3, StorageType.MEMORY)
            most = pods * _CONSUMERS if name == BUCKETS[Bucket.CHANGES].name else 0
            assert consumers[info.config.name] <= most
        return {name: str(info.cluster.leader) for name, info in found.items()}


async def test_the_limit_of_an_account_counts_every_replica(tmp_path: Path) -> None:
    """what ``services/messaging/README.md`` says to set for three replicas is enough, and a little less is not."""
    needed = 3 * sum(made.max_bytes for made in BUCKETS.values())
    for memory, enough in ((needed, True), (needed - 1, False)):
        operator = Operator(memory)
        async with _Cluster(operator, tmp_path / f"nats-{memory}") as cluster:
            everything = operator.credentials(tmp_path / "all.creds", [">"])
            await _until_it_answers(cluster, everything)
            async with _asked(cluster, everything) as js:
                made = 0
                with contextlib.suppress(APIError):
                    for bucket in BUCKETS.values():
                        wanted = StreamConfig(
                            name=bucket.name,
                            subjects=[f"{bucket.name}.>"],
                            max_bytes=bucket.max_bytes,
                            num_replicas=3,
                            storage=StorageType.MEMORY,
                        )
                        await js.add_stream(wanted)
                        made += 1
                assert (made == len(BUCKETS)) is enough
