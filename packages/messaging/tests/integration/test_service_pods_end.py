"""what becomes of messages and streams when a pod ends, by a crash or because it was told to."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from .service_pods import AgentSession, Service, event, running_service

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _everything(agent: AgentSession, got: list[str], service: Service, *, leave_out: int = -1) -> None:
    """be an agent that reads its stream, from the next pod when one ends, and confirms all but the one it is told not to."""
    while True:
        try:
            async with agent.stream() as events:
                async for name, body in events:
                    if name != "delivery":
                        continue
                    if len(got) == leave_out and agent.pod is service.pods[0]:
                        # the pod dies with this one handed over and not confirmed, and the rest waiting
                        await agent.pod.kill()
                        break
                    answer = await agent.call("POST", "/v1/read", agent.of(body))
                    if answer.status_code == 200:
                        got.append(body["text"])
        except httpx.TransportError, AssertionError:
            pass  # the pod is gone
        agent.pod = service.pods[1]
        await asyncio.sleep(0.05)


async def test_a_pod_killed_with_messages_waiting_loses_none_and_doubles_none(
    db_container: str, nats_container: str, tmp_path: Path
) -> None:
    async with running_service(db_container, nats_container, tmp_path) as service:
        first, second = await service.start(), await service.start()
        owner = await service.person()
        asks, helps = await owner.agent("asks", pod=second), await owner.agent("helps", pod=first)
        sent = [f"{n}" for n in range(20)]
        for text in sent[:10]:
            await asks.sends(helps.name, text)
        got: list[str] = []
        reading = asyncio.create_task(_everything(helps, got, service, leave_out=3))
        try:
            for text in sent[10:]:
                await asks.sends(helps.name, text)
            async with asyncio.timeout(60):
                while len(got) < len(sent):
                    assert not reading.done(), reading
                    await asyncio.sleep(0.05)
            assert first.process.returncode is not None
            await asyncio.sleep(3)  # longer than an unconfirmed one waits before it is sent again
        finally:
            reading.cancel()
            await asyncio.gather(reading, return_exceptions=True)
        assert sorted(got, key=int) == sent


async def test_a_pod_told_to_stop_closes_its_streams_at_once(
    db_container: str, nats_container: str, tmp_path: Path
) -> None:
    async with running_service(db_container, nats_container, tmp_path) as service:
        pod = await service.start(THREETEARS_MESSAGING_HEARTBEAT_SECONDS="0.2")
        agent = await (await service.person()).agent("one")
        headers = agent.headers | {"x-confirm-receipt": "yes"}
        async with asyncio.timeout(10), pod.http.stream("GET", f"{pod.base}/v1/stream", headers=headers) as quiet:
            # a header of HTTP/1.1 alone would end the stream at a proxy that speaks HTTP/2
            assert not {"connection", "keep-alive", "upgrade"} & set(quiet.headers)
            # so that a dead connection is told from one with nothing to say
            async for line in quiet.aiter_lines():
                if line == ": still here":
                    break
        async with agent.stream() as events:
            await event(events, "hello")
            stopping = asyncio.create_task(pod.stop())
            closed = (await event(events, "closed", within=5))["refusal"]
            assert (closed["code"], closed["try_again"]) == ("stopping", True)
            # the agent's side stays open: the pod does not wait for it
            assert await stopping < 10
        assert pod.process.returncode in (0, -15)
        assert "the messaging service is closed" in pod.log.read_text()


async def test_a_proxy_may_keep_its_connection_between_two_calls(
    db_container: str, nats_container: str, tmp_path: Path
) -> None:
    """a service that closes first cuts off the call a proxy is just sending on it."""
    async with running_service(db_container, nats_container, tmp_path) as service:
        pod = await service.start()
        limits = httpx.Limits(keepalive_expiry=60)
        async with httpx.AsyncClient(base_url=pod.base, limits=limits, trust_env=False) as proxy:
            used = []
            for wait in (0, 7):
                await asyncio.sleep(wait)
                answer = await proxy.get("/healthz/live")
                assert answer.status_code == 200
                used.append(answer.extensions["network_stream"].get_extra_info("client_addr"))
        assert used[0] is not None and used[0] == used[1]
