"""what becomes of a message, over HTTP: how far it is, what wakes an agent, and what people in charge do about it.

What each act does is tested where it is written. Here: that every call reaches its act with what the caller said, that the
stream's events say what the act decided, and that somebody it is not for is refused.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import uuid7

import pytest
import pytest_asyncio

from .service_pods import AgentSession, Person, Service, event, running_service

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def service(
    db_container: str, nats_container: str, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[Service]:
    """two pods."""
    async with running_service(db_container, nats_container, tmp_path_factory.mktemp("becomes")) as running:
        await running.start()
        await running.start()
        yield running


async def _pair(service: Service) -> tuple[Person, AgentSession, AgentSession]:
    """somebody and two agents of theirs, each on a pod of its own."""
    owner = await service.person()
    return owner, await owner.agent("asks"), await owner.agent("helps", pod=service.pods[1])


async def test_an_event_says_whether_it_wakes_and_whether_it_may_have_started(service: Service) -> None:
    _, asks, helps = await _pair(service)
    await asks.sends(helps.name, "no hurry")
    async with helps.stream() as events:
        await event(events, "hello")
        first = await event(events, "delivery")
        assert (first["wakes"], first["may_have_started"], bool(first["sent_at"])) == (False, False, True)
        # not confirmed, it comes again, and then somebody may have acted on it
        again = await event(events, "delivery")
        assert (again["message_id"], again["may_have_started"]) == (first["message_id"], True)
        assert await helps.does("POST", "/v1/read", helps.of(again)) == {"read": True}
        await asks.sends(helps.name, "look at this now", wake=True, turn={"opened_by": "person"})
        woken = await event(events, "delivery")
        assert woken["wakes"] is True
        for _ in range(2):
            assert await helps.does("POST", "/v1/read", helps.of(woken) | {"woke": True}) == {"read": True}
    stale = helps.of(woken) | {"handover": woken["handover"] + 1}
    assert (await helps.call("POST", "/v1/read", stale)).json()["refusal"]["code"] == "old_handover"


async def test_a_message_sent_again_is_sent_once_and_other_words_need_another_id(service: Service) -> None:
    _, asks, helps = await _pair(service)
    sent = {"from": asks.name, "to": helps.name, "text": "once", "message_id": f"{uuid7()}"}
    said = [await asks.does("POST", "/v1/messages", sent) for _ in range(2)]
    assert said[0]["message_id"] == said[1]["message_id"] == sent["message_id"]
    other = await asks.call("POST", "/v1/messages", sent | {"text": "twice"})
    assert (other.status_code, other.json()["refusal"]["code"]) == (409, "request_exists")
    waiting = (await helps.does("GET", f"/v1/inboxes/{helps.inbox}/messages"))["messages"]
    assert [one["text"] for one in waiting] == ["once"]


async def test_whoever_asked_sees_how_far_it_is(service: Service) -> None:
    _, asks, helps = await _pair(service)
    asked = await asks.sends(helps.name, "how long?", kind="question")
    path = f"/v1/messages/{asked}"
    far = await asks.does("GET", f"{path}/how-far")
    assert (far["how_far"], far["why"], far["text"]) == ("waiting", "busy", "how long?")
    async with asks.stream() as asking, helps.stream() as helping:
        await event(asking, "hello")
        await event(helping, "hello")
        came = await event(helping, "delivery")
        number = {"handover": came["handover"]}
        assert await helps.does("POST", f"{path}/progress", {"text": "half way", **number}) == {"told": True}
        told = await event(asking, "notice")
        assert (told["event"], told["said"], told["wakes"]) == ("progress", "half way", False)
        await asks.does("POST", "/v1/read", asks.of(told))

        [held] = (await helps.does("GET", "/v1/me/holding"))["deliveries"]
        same = ("message_id", "delivery_id", "handover", "to", "text", "from_name", "sent_at")
        assert {key: held[key] for key in same} == {key: came[key] for key in same}
        [waits] = (await asks.does("GET", f"/v1/me/waiting-for?to={helps.name}"))["messages"]
        assert (waits["message_id"], waits["how_far"]) == (asked, "landed")
        assert (await asks.does("GET", f"/v1/me/waiting-for?to={asks.name}"))["messages"] == []

        end = {"end": "turn_failed", "failure": "usage_limit", "until": "2027-01-02T10:00:00+00:00", "text": "I had"}
        assert await helps.does("POST", f"{path}/turn-ended", end | number) == {"told": True}
        assert await helps.does("POST", f"{path}/turn-ended", end | number) == {"told": False}
        told = await event(asking, "notice")
        assert (told["event"], told["turn_failure"], told["incomplete"]) == ("turn_failed", "usage_limit", True)
        assert told["until"].startswith("2027-01-02T10:00")
    assert await asks.does("POST", f"{path}/take-back") == {"outcome": "landed"}
    unread = await asks.sends(helps.name, "never mind", kind="question")
    for who in (helps, service.admin):
        for act in ("take-back", "how-far"):
            method = "GET" if act == "how-far" else "POST"
            assert (await who.call(method, f"/v1/messages/{unread}/{act}")).status_code == 404
    assert await asks.does("POST", f"/v1/messages/{unread}/take-back") == {"outcome": "taken_back"}


async def test_people_pause_and_stop_a_conversation(service: Service) -> None:
    """whoever works one of its inboxes, and any administrator. To everybody else it does not exist."""
    owner, asks, helps = await _pair(service)
    stranger = await service.person()
    asked = await asks.sends(helps.name, "one", kind="question")
    talk = f"/v1/conversations/{asked}"
    for path, body in (
        ("pause", {"paused": True}),
        ("go-on", None),
        ("stop", {"note": "no"}),
        ("close", {"note": "no"}),
    ):
        refused = [await stranger.call("POST", f"{at}/{path}", body) for at in (talk, f"/v1/conversations/{uuid7()}")]
        assert [one.status_code for one in refused] == [404, 404]
        assert refused[0].json() == refused[1].json()
        assert refused[0].json()["refusal"]["code"] == "no_such_conversation"
    for who in (owner, service.admin):
        await who.does("POST", f"{talk}/pause", {"paused": True})
        far = await asks.does("GET", f"/v1/messages/{asked}/how-far")
        assert far["why"] == "conversation_paused"
        await who.does("POST", f"{talk}/pause", {"paused": False})
        await who.does("POST", f"{talk}/go-on")
    unknown = await service.admin.call("POST", f"/v1/conversations/{uuid7()}/stop", {"note": "no"})
    assert unknown.json()["refusal"]["code"] == "no_such_conversation"
    await service.admin.does("POST", f"{talk}/stop", {"note": "enough"})
    assert (await asks.does("GET", f"/v1/messages/{asked}"))["status"] == "stopped"
    more = {"from": asks.name, "to": helps.name, "text": "two", "conversation_id": asked}
    answer = await asks.call("POST", "/v1/messages", more)
    assert (answer.status_code, answer.json()["refusal"]["code"]) == (409, "conversation_closed")
    async with asks.stream() as events:
        await event(events, "hello")
        told = await event(events, "notice")
        assert (told["event"], told["note"], told["stopped"]) == ("conversation_closed", "enough", True)
    other = await asks.sends(helps.name, "another")
    await asks.does("POST", f"/v1/conversations/{other}/close", {"note": "done"})


async def test_people_pause_hand_on_and_retire_what_is_theirs(service: Service) -> None:
    owner, asks, helps = await _pair(service)
    second = await owner.agent("second")
    stranger = await service.person()
    inbox, agent = f"/v1/inboxes/{helps.inbox}", f"/v1/agents/{helps.id}"
    changes: list[tuple[str, dict[str, object] | None, dict[str, object]]] = [
        (f"{inbox}/pause", {"paused": True}, {"paused": True}),
        (f"{inbox}/pause", {"paused": False}, {"paused": False}),
        (f"{inbox}/wake", {"wake_on_request": False}, {"wake_on_request": False}),
        (f"{inbox}/one-agent", {"one_agent": True}, {"one_agent": True}),
        (f"{inbox}/one-agent", {"one_agent": False}, {"one_agent": False}),
        (f"{agent}/pause", {"paused": True}, {"paused": True}),
        (f"{agent}/pause", {"paused": False}, {"paused": False}),
        (f"{agent}/more-wakes", None, {"paused": False}),
    ]
    for path, body, then in changes:
        assert (await stranger.call("POST", path, body)).status_code == 403, path
        assert (await owner.does("POST", path, body)).items() >= then.items(), path

    await owner.does("POST", f"{inbox}/workers", {"agent": second.id})
    asked = await asks.sends(helps.name, "who has it?", kind="question")
    async with helps.stream() as events:
        await event(events, "hello")
        await helps.does("POST", "/v1/read", helps.of(await event(events, "delivery")))
    hand_on = f"/v1/messages/{asked}/hand-on"
    assert (await stranger.call("POST", hand_on, {"agent": second.id})).status_code == 404
    await owner.does("POST", hand_on, {"agent": second.id})
    async with second.stream() as events:
        await event(events, "hello")
        assert (await event(events, "delivery"))["text"] == "who has it?"

    assert (await stranger.call("POST", f"{inbox}/retire")).status_code == 403
    assert (await owner.does("POST", f"{inbox}/retire"))["retired"] is True
    assert (await asks.does("GET", f"/v1/messages/{asked}"))["status"] == "stopped"
    answer = await asks.call("POST", "/v1/messages", {"from": asks.name, "to": helps.name, "text": "still there?"})
    assert (answer.status_code, answer.json()["refusal"]["code"]) == (409, "inbox_retired")


async def test_an_administrator_takes_over_a_removed_person_s_space(service: Service) -> None:
    gone = await service.person()
    agent = await gone.agent("one")
    here = await service.admin.call("POST", "/v1/spaces/take-over", {"space": gone.name})
    assert (here.status_code, here.json()["refusal"]["code"]) == (409, "not_removed")
    await service.admin.does("POST", f"/v1/people/{gone.user}/remove", {})
    other = await service.person()
    assert (await other.call("POST", "/v1/spaces/take-over", {"space": gone.name})).status_code == 403
    await service.admin.does("POST", "/v1/spaces/take-over", {"space": gone.name})
    assert (await service.admin.does("POST", f"/v1/inboxes/{agent.inbox}/retire"))["retired"] is True


async def test_whoever_may_write_to_an_agent_sees_what_it_is_doing(service: Service) -> None:
    owner, asks, helps = await _pair(service)

    async def seen() -> dict[str, str]:
        listed = (await asks.does("GET", "/v1/inboxes?may=send"))["inboxes"]
        return {one["name"]: one["state"] for one in listed}

    assert (await seen())[helps.name] == "connected"
    renewed = await helps.does("POST", "/v1/claim/renew", {"state": "working"})
    assert 0 < renewed["expires_in_seconds"] <= 90
    assert (await seen())[helps.name] == "working"
    await helps.does("POST", "/v1/claim/renew")
    assert {one["name"]: one["state"] for one in (await owner.does("GET", "/v1/agents"))["agents"]} == {
        asks.name: "connected",
        helps.name: "working",
    }
    await helps.does("POST", "/v1/claim/end")
    assert (await seen())[helps.name] == "away"


async def test_an_agent_has_itself_sent_a_notice_of_nothing(service: Service) -> None:
    _, asks, _ = await _pair(service)
    async with asks.stream() as events:
        await event(events, "hello")
        sent = await asks.does("POST", "/v1/claim/check")
        told = await event(events, "notice")
        assert (told["event"], told["check"], told["wakes"]) == ("check", sent["check"], True)
        assert await asks.does("POST", "/v1/read", asks.of(told)) == {"read": True}
