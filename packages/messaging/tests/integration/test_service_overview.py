"""what people look over, over HTTP: conversations, their messages in order, and what is paused or held and why."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid7

import pytest
import pytest_asyncio

from .service_pods import AgentSession, Person, Service, running_service

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def service(
    db_container: str, nats_container: str, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[Service]:
    """one pod."""
    async with running_service(db_container, nats_container, tmp_path_factory.mktemp("overview")) as running:
        await running.start()
        yield running


async def _pair(service: Service) -> tuple[Person, AgentSession, AgentSession]:
    """somebody and two agents of theirs."""
    owner = await service.person()
    return owner, await owner.agent("asks"), await owner.agent("helps")


async def _listed(who: Person, which: str = "all") -> dict[str, dict[str, Any]]:
    """every conversation somebody is shown, in the order shown, whatever the pages."""
    found: dict[str, dict[str, Any]] = {}
    cursor = ""
    while True:
        page = await who.does("GET", f"/v1/conversations?which={which}{cursor}")
        found |= {one["conversation_id"]: one for one in page["conversations"]}
        if page["next"] is None:
            return found
        cursor = f"&cursor={page['next']}"


async def test_conversations_are_listed_for_whoever_may_see_them(service: Service) -> None:
    """the last to be written in first, page after page, and nobody else's."""
    owner, asks, helps = await _pair(service)
    begun = [await asks.sends(helps.name, f"talk {at}", turn={"opened_by": "person"}) for at in range(53)]
    await asks.sends(helps.name, "once more", conversation_id=begun[0], turn={"opened_by": "person"})
    in_order = [begun[0], *reversed(begun[1:])]
    first = await owner.does("GET", "/v1/conversations")
    assert len(first["conversations"]) == 50 and first["next"] is not None
    assert list(await _listed(owner)) == in_order
    assert [one for one in await _listed(service.admin) if one in begun] == in_order
    assert await _listed(await service.person()) == {}
    shown = first["conversations"][0]
    assert {one["inbox_name"] for one in shown["between"]} == {asks.name, helps.name}
    assert [one["who_name"] for side in shown["between"] for one in side["spoke"]] == [asks.name]
    assert (shown["paused"], shown["held"], shown["closed_at"], shown["you_may_change"]) == (False, False, None, True)
    refused = await owner.call("GET", "/v1/conversations?which=mine")
    assert (refused.status_code, refused.json()["refusal"]["code"]) == (422, "bad_request")
    assert (await asks.call("GET", "/v1/conversations")).status_code == 401


async def test_a_conversation_is_read_in_order(service: Service) -> None:
    """with answers and how far each is, by who works it, may read it, or administers; to everybody else it is not there."""
    owner, asks, helps = await _pair(service)
    talk = await asks.sends(helps.name, "one", turn={"opened_by": "person"})
    more = [
        await asks.sends(helps.name, text, conversation_id=talk, turn={"opened_by": "person"})
        for text in ("two", "three")
    ]
    path = f"/v1/conversations/{talk}/messages"
    for who in (owner, service.admin):
        read = await who.does("GET", path)
        assert [one["message_id"] for one in read["messages"]] == [talk, *more]
        assert [(one["text"], one["how_far"]) for one in read["messages"]][0] == ("one", "waiting")
        assert read["conversation"]["conversation_id"] == talk and read["next"] is None
        assert (await who.does("GET", f"/v1/messages/{talk}"))["text"] == "one"
    reader = await service.person()
    for at in (path, f"/v1/conversations/{uuid7()}/messages"):
        refused = await reader.call("GET", at)
        assert (refused.status_code, refused.json()["refusal"]["code"]) == (404, "no_such_conversation")
    await owner.does("POST", "/v1/access", {"who": reader.name, "on": asks.inbox, "role": "MessageReader"})
    read = await reader.does("GET", path)
    assert len(read["messages"]) == 3 and read["conversation"]["you_may_change"] is False
    assert list(await _listed(reader)) == [talk]
    assert (await reader.call("POST", f"/v1/conversations/{talk}/pause", {"paused": True})).status_code == 404


async def test_people_see_what_waits_and_why_and_let_it_go_on(service: Service) -> None:
    """paused by somebody, or held because agents say the same again and again; from the list to the call that ends it."""
    owner, asks, helps = await _pair(service)
    paused = await asks.sends(helps.name, "wait", turn={"opened_by": "person"})
    await service.admin.does("POST", f"/v1/conversations/{paused}/pause", {"paused": True})
    held = await asks.sends(helps.name, "are you there?")
    for _ in range(2):
        await asks.sends(helps.name, "are you there?", conversation_id=held)
    assert list(await _listed(owner, "paused")) == [paused] and list(await _listed(owner, "held")) == [held]
    one = (await _listed(owner, "paused"))[paused]
    assert (one["paused_by"], one["paused_by_name"]) == (f"user:{service.administrator}", "root")
    one = (await _listed(owner, "held"))[held]
    assert (one["held_why"], one["held_in"]) == ("same_words", held)
    read = (await owner.does("GET", f"/v1/conversations/{held}/messages"))["messages"]
    assert [message["why"] for message in read][-1] == "held"
    await owner.does("POST", f"/v1/conversations/{held}/go-on")
    await owner.does("POST", f"/v1/conversations/{paused}/pause", {"paused": False})
    assert await _listed(owner, "held") == {} == await _listed(owner, "paused")
    await owner.does("POST", f"/v1/conversations/{held}/stop", {"note": "enough"})
    assert list(await _listed(owner, "open")) == [paused]
    closed = (await _listed(owner))[held]
    assert (closed["closed_by_name"], closed["you_may_change"]) == (owner.name, False)


async def test_agents_and_inboxes_that_wait_are_shown(service: Service) -> None:
    owner, asks, helps = await _pair(service)
    assert {one["agent_id"] for one in (await owner.does("GET", "/v1/agents"))["agents"]} == {asks.id, helps.id}
    assert (await owner.does("GET", "/v1/agents?waiting=true"))["agents"] == []
    await owner.does("POST", f"/v1/agents/{asks.id}/pause", {"paused": True})
    await owner.does("POST", f"/v1/inboxes/{helps.inbox}/pause", {"paused": True})
    for who in (owner, service.admin):
        [agent] = (await who.does("GET", "/v1/agents?waiting=true&everyone=true"))["agents"]
        assert (agent["agent_id"], agent["why"], agent["paused_by_name"]) == (asks.id, "agent_paused", owner.name)
        [inbox] = (await who.does("GET", "/v1/inboxes?paused=true"))["inboxes"]
        assert (inbox["inbox"], inbox["paused_by_name"]) == (helps.inbox, owner.name)
    # an administrator's own are none of them: their program looks for an agent of theirs by this list
    assert (await service.admin.does("GET", "/v1/agents"))["agents"] == []
    stranger = await service.person()
    assert (await stranger.does("GET", "/v1/agents?everyone=true"))["agents"] == []
    assert (await stranger.does("GET", "/v1/inboxes?paused=true"))["inboxes"] == []
    assert (await owner.call("GET", "/v1/agents?waiting=perhaps")).status_code == 422
