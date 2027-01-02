"""what the service keeps and what it can lose: its record, its words, and everything it has in NATS.

Each pod is a process of its own. NATS is emptied while they run, as happens where its servers keep everything in memory and
all of them restart.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import asyncpg
import nats
import pytest
import pytest_asyncio

from threetears.messaging.service.buckets import BUCKETS

from .service_pods import AgentSession, Machine, Person, Service, drop_schema, event, running_service

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def service(
    db_container: str, nats_container: str, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[Service]:
    """two pods that look after things every second."""
    async with running_service(db_container, nats_container, tmp_path_factory.mktemp("keeps")) as running:
        running.environ["THREETEARS_MESSAGING_UPKEEP_SECONDS"] = "1"
        await running.start()
        await running.start()
        yield running


@pytest_asyncio.fixture(loop_scope="module")
async def rows(service: Service) -> AsyncIterator[asyncpg.Connection]:
    """the service's own tables."""
    schema = service.environ["THREETEARS_MESSAGING_DATABASE_SCHEMA"]
    conn = await asyncpg.connect(
        service.environ["THREETEARS_TEST_MESSAGING_DATABASE"], server_settings={"search_path": f'"{schema}"'}
    )
    try:
        yield conn
    finally:
        await conn.close()


async def _until(holds: Callable[[], Awaitable[Any]], *, within: float = 30) -> None:
    """wait for something to be so."""
    async with asyncio.timeout(within):
        while not await holds():
            await asyncio.sleep(0.2)


async def _pair(service: Service) -> tuple[Person, AgentSession, AgentSession]:
    """somebody and two agents of theirs, each on a pod of its own."""
    owner = await service.person()
    return owner, await owner.agent("asks"), await owner.agent("helps", pod=service.pods[1])


async def test_what_was_done_and_refused_is_in_the_database(service: Service, rows: asyncpg.Connection) -> None:
    """ids, and no words."""
    owner, asks, helps = await _pair(service)
    await asks.sends(helps.name, "the words of it")
    stranger = await service.person()
    assert (await stranger.call("POST", f"/v1/agents/{asks.id}/pause", {"paused": True})).status_code == 403
    found = await rows.fetch("SELECT action, t::text AS whole FROM audit_events t ORDER BY timestamp")
    assert {"add_agent", "register_key", "claim", "set_agent_paused"} <= {row["action"] for row in found}
    whole = "".join(row["whole"] for row in found)
    assert "security.request.created" in whole and owner.name not in whole and "the words of it" not in whole


async def test_one_pod_at_a_time_ends_what_ran_out(service: Service, rows: asyncpg.Connection) -> None:
    _, asks, helps = await _pair(service)
    soon = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
    asked = await asks.sends(helps.name, "quickly?", kind="question", expires_at=soon)

    async def expired() -> bool:
        return bool((await asks.does("GET", f"/v1/messages/{asked}"))["status"] == "expired")

    await _until(expired)
    runs = await rows.fetch("SELECT scheduled_fire_at, status FROM job_fires WHERE status <> 'dispatching'")
    assert {row["status"] for row in runs} == {"succeeded"}
    assert len({row["scheduled_fire_at"] for row in runs}) == len(runs)


async def test_words_and_runs_and_events_go_when_they_are_old(service: Service, rows: asyncpg.Connection) -> None:
    """the message is still there, with who and when."""
    _, asks, helps = await _pair(service)
    sent = await asks.sends(helps.name, "long ago")
    async with helps.stream() as events:
        await event(events, "hello")
        await helps.does("POST", "/v1/read", helps.of(await event(events, "delivery")))
    await rows.execute(
        "UPDATE conversation_requests SET date_settled = now() - interval '91 days' WHERE request_id = $1::uuid", sent
    )
    await rows.execute("UPDATE audit_events SET timestamp = now() - interval '91 days' WHERE action = 'claim'")
    await rows.execute("UPDATE job_fires SET actual_fired_at = now() - interval '2 days'")

    async def gone() -> bool:
        return not await rows.fetchval(
            "SELECT (SELECT count(*) FROM conversation_requests WHERE request_id = $1::uuid AND date_words_gone IS NULL)"
            " + (SELECT count(*) FROM audit_events WHERE action = 'claim')"
            " + (SELECT count(*) FROM job_fires WHERE actual_fired_at < now() - interval '1 day')",
            sent,
        )

    await _until(gone)
    left = await asks.does("GET", f"/v1/messages/{sent}")
    assert (left["text"], left["from"], bool(left["words_removed_at"])) == (None, f"agent:{asks.id}", True)


async def test_what_nobody_took_ends_and_its_sender_is_told(service: Service, rows: asyncpg.Connection) -> None:
    """a message as undelivered, and a question by the deadline it was given: the words of both go at once. No digest stays."""
    _, asks, helps = await _pair(service)
    sent = await asks.sends(helps.name, "is anybody there")
    asked = await asks.sends(helps.name, "and now?", kind="question")
    ends = datetime.fromisoformat((await asks.does("GET", f"/v1/messages/{asked}"))["expires_at"])
    assert timedelta(days=89) < ends - datetime.now(UTC) < timedelta(days=91)
    both = "WHERE request_id = ANY($1::uuid[])"
    long_ago = "now() - interval '91 days'"
    await rows.execute(
        f"UPDATE conversation_requests SET date_created = {long_ago}, date_settled = date_settled - interval '91 days',"  # noqa: S608
        f" expires_at = expires_at - interval '91 days' {both}",
        [sent, asked],
    )
    talks = "message_conversations WHERE conversation_id = ANY($1::uuid[])"
    assert await rows.fetchval(f"SELECT count(*) FROM {talks} AND words <> '{{}}'::jsonb", [sent, asked]) == 2  # noqa: S608
    await rows.execute(
        f"UPDATE message_conversations SET date_words = {long_ago} WHERE conversation_id = ANY($1::uuid[])",  # noqa: S608
        [sent, asked],
    )

    async def over() -> bool:
        return not await rows.fetchval(
            f"SELECT (SELECT count(*) FROM conversation_requests {both} AND date_words_gone IS NULL)"  # noqa: S608
            f" + (SELECT count(*) FROM {talks} AND words <> '{{}}'::jsonb)",
            [sent, asked],
        )

    await _until(over)
    far = await asks.does("GET", f"/v1/messages/{sent}/how-far")
    assert (far["how_far"], far["why"], far["text"]) == ("failed", "nobody took it in 90 days", None)
    assert (await asks.does("GET", f"/v1/messages/{asked}"))["status"] == "expired"
    told: dict[str, str] = {}
    async with asks.stream() as events:
        await event(events, "hello")
        while len(told) < 2:
            body = await event(events, "notice")
            told[body["message_id"]] = body["event"]
    assert told == {sent: "failed", asked: "expired"}


async def test_two_pods_may_migrate_at_once_and_a_running_one_goes_on(service: Service) -> None:
    """a first install and an upgrade alike: an init container of each pod runs it."""
    new = {"THREETEARS_MESSAGING_DATABASE_SCHEMA": f"msgsvc_{uuid4().hex[:12]}"}
    try:
        await asyncio.gather(*(service.says("migrate", **new) for _ in range(3)))
        await service.says("add-customer", f"{uuid4()}", "--administrator", f"{uuid4()}=root", **new)
        _, asks, helps = await _pair(service)
        sending = asyncio.gather(*(asks.sends(helps.name, f"{at}") for at in range(20)))
        await asyncio.gather(*(service.says("migrate") for _ in range(2)))
        assert len(set(await sending)) == 20
    finally:
        await drop_schema(
            service.environ["THREETEARS_TEST_MESSAGING_DATABASE"], new["THREETEARS_MESSAGING_DATABASE_SCHEMA"]
        )


async def _streams(service: Service, *, emptied: bool = False) -> dict[str, tuple[int, int]]:
    """every stream of the service in NATS, its limit and its replicas; each deleted when asked."""
    namespace = service.environ["THREETEARS_NATS_SUBJECT_NAMESPACE"]
    connection = await nats.connect(service.environ["THREETEARS_NATS_URL"])
    try:
        js = connection.jetstream()
        mine = [info for info in await js.streams_info() if f"KV_{namespace}-" in str(info.config.name)]
        for info in mine if emptied else ():
            await js.delete_stream(str(info.config.name))
        return {
            str(info.config.name).removeprefix(f"KV_{namespace}-"): (
                info.config.max_bytes or -1,
                info.config.num_replicas or 1,
            )
            for info in mine
        }
    finally:
        await connection.close()


async def test_all_of_nats_may_be_emptied_while_it_runs(service: Service) -> None:
    """no message is lost, a right taken away is gone on every pod, every bucket is back with its limit, and a proof or a
    code from before is no good."""
    owner, asks, helps = await _pair(service)
    away = await service.says("person-code", f"{service.administrator}", "--customer", f"{service.customer}")
    other = await service.person()
    theirs = await other.agent("theirs", pod=service.pods[1])
    used = asks.proof("/v1/agents/token")
    who = {"customer_id": asks.added["customer_id"], "agent_id": asks.id}
    assert (await asks.pod.call("POST", "/v1/agents/token", used, who)).status_code == 200
    unused = asks.proof("/v1/agents/token")
    waiting = await asks.sends(helps.name, "before")
    limits = {made.name: made.max_bytes for made in BUCKETS.values()}
    assert {name: size for name, (size, _) in (await _streams(service)).items()} == limits

    async with helps.stream() as events:
        await event(events, "hello")
        assert (await event(events, "delivery"))["message_id"] == waiting
        await _streams(service, emptied=True)
        # the one not read yet comes again, and the next one comes too
        after = await asks.sends(helps.name, "after")
        seen: set[str] = set()
        async with asyncio.timeout(30):
            while seen < {waiting, after}:
                name, body = await anext(events)
                if name == "delivery":
                    seen.add(body["message_id"])
                    await helps.does("POST", "/v1/read", helps.of(body))
    for proof in (used, unused):
        answer = await asks.pod.call("POST", "/v1/agents/token", proof, who)
        # neither is taken: for about a minute none is, and by then these are too old
        assert answer.status_code == 503 and answer.json()["refusal"]["code"] == "try_again", answer.text
    with pytest.raises(AssertionError, match="try_again"):
        await Machine.registered(service, away, "late")
    # a right is taken away on one pod, and the other does not go on by what it knew
    let = {"who": other.name, "on": asks.name}
    await owner.does("POST", "/v1/access", let | {"role": "MessageSender"})
    await theirs.sends(asks.name, "let in")
    await owner.does("POST", "/v1/access/remove", let)
    refused = await theirs.call("POST", "/v1/messages", {"from": theirs.name, "to": asks.name, "text": "again"})
    assert refused.status_code == 403, refused.text
    for pod in service.pods:
        await pod.ready()

    async def back() -> bool:
        return {name: size for name, (size, _) in (await _streams(service)).items()} == limits

    # the last of them is made again by the next code
    await service.says("person-code", f"{service.administrator}", "--customer", f"{service.customer}")
    await _until(back)


#: how long a pod may take from its start until it is ready, its imports included, on a machine that does much else
_READY_WITHIN = 20


async def test_a_pod_started_before_any_customer_is_ready_and_serves_the_first(
    db_container: str, nats_container: str, tmp_path: Path
) -> None:
    async with running_service(db_container, nats_container, tmp_path, customer_added=False) as new:
        began = time.monotonic()
        await new.start()
        assert time.monotonic() - began < _READY_WITHIN
        await new.start()
        await new.add_customer()
        _, asks, helps = await _pair(new)
        async with helps.stream() as events:
            await event(events, "hello")
            sent = await asks.sends(helps.name, "the first")
            assert (await event(events, "delivery"))["message_id"] == sent


async def test_a_pod_started_after_nats_was_emptied_is_ready_and_follows_rights(service: Service) -> None:
    """nothing is written between the two: the new pod finds no buckets, or empty ones, and begins from there."""

    async def takes_proofs() -> bool:
        """whether the minute without tokens is over, if another test emptied NATS just before."""
        try:
            await (await service.person()).agent("first")
        except AssertionError as refused:
            assert "try_again" in str(refused)
            return False
        return True

    await _until(takes_proofs, within=90)
    owner, asks, _ = await _pair(service)
    other = await service.person()
    # signed in before: for about a minute after it no proof is taken
    theirs = await other.agent("theirs")
    let = {"who": other.name, "on": asks.name}
    await _streams(service, emptied=True)
    began = time.monotonic()
    new = await service.start()
    assert time.monotonic() - began < _READY_WITHIN
    theirs.pod = new
    for _ in range(3):
        await owner.does("POST", "/v1/access", let | {"role": "MessageSender"})
        await theirs.sends(asks.name, "let in")
        await owner.does("POST", "/v1/access/remove", let)
        refused = await theirs.call("POST", "/v1/messages", {"from": theirs.name, "to": asks.name, "text": "again"})
        assert refused.status_code == 403, refused.text
    await new.ready()
