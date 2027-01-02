"""the messaging service over HTTP, from two pods as they are deployed.

What each call does is tested where it is written. Here: that the calls are wired to it, that a refusal reaches the caller as one
it can act on, and what only the whole service can show: an answer crossing from pod to pod, a stream that closes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import uuid7

import pytest
import pytest_asyncio


from .service_pods import SECRET, AgentSession, Issuer, Service, event, running_service

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def service(
    db_container: str, nats_container: str, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[Service]:
    """two pods."""
    async with running_service(db_container, nats_container, tmp_path_factory.mktemp("service")) as running:
        await running.start()
        await running.start()
        yield running


async def _pair(service: Service) -> tuple[AgentSession, AgentSession]:
    """two agents of one person, each on a pod of its own."""
    owner = await service.person()
    return await owner.agent("asks"), await owner.agent("helps", pod=service.pods[1])


async def _refused(answer: object, status: int, code: str) -> dict[str, object]:
    """the refusal a call got, which says all that one has to."""
    assert answer.status_code == status, answer.text  # type: ignore[attr-defined]
    refusal: dict[str, object] = answer.json()["refusal"]  # type: ignore[attr-defined]
    assert refusal["code"] == code, refusal
    assert isinstance(refusal["message"], str) and len(refusal["message"]) > 10
    assert {"who_can_grant", "try_again", "retry_after_seconds"} <= refusal.keys()
    return refusal


async def test_a_question_is_answered_on_another_pod_and_the_answer_comes_on_the_stream(service: Service) -> None:
    asks, helps = await _pair(service)
    async with asks.stream() as asking, helps.stream() as helping:
        hello = await event(asking, "hello")
        assert (hello["agent_id"], hello["claim"], hello["max_text"]) == (asks.id, asks.number, 9000)
        assert "questions" in hello["capabilities"]
        await event(helping, "hello")

        message_id = await asks.sends(helps.name, "which port?", kind="question", details={"branch": "one"})
        came = await event(helping, "delivery")
        assert came["text"] == "which port?"
        assert (came["from_name"], came["to_name"]) == (asks.name, helps.name)
        assert came["sent_at"]
        assert (await helps.does("POST", "/v1/received", helps.of(came))) == {"read": False}

        answer = {"text": "the second", "handover": came["handover"], "a field of tomorrow": 1}
        assert (await helps.does("POST", f"/v1/messages/{message_id}/answer", answer))["settled"] is True
        told = await event(asking, "notice")
        assert (told["answer"], told["message_id"]) == ("the second", message_id)
        assert told["by_name"] == helps.name
        assert (await asks.does("POST", "/v1/read", asks.of(told))) == {"read": True}

    seen = await asks.does("GET", f"/v1/messages/{message_id}")
    assert (seen["status"], seen["settled_by_name"]) == ("answered", helps.name)


async def test_a_person_reads_and_answers_an_agents_question(service: Service) -> None:
    owner = await service.person()
    agent = await owner.agent("asks")
    me = await owner.does("GET", "/v1/me")
    assert me["person"]["space"]["name"] == owner.name
    message_id = await agent.sends(f"{owner.name}/{owner.name}", "may I?", kind="question")
    inboxes = (await owner.does("GET", "/v1/inboxes?may=work", pod=service.pods[1]))["inboxes"]
    mine = next(inbox for inbox in inboxes if inbox["name"] == f"{owner.name}/{owner.name}")
    waiting = (await owner.does("GET", f"/v1/inboxes/{mine['inbox']}/messages"))["messages"]
    assert [(one["text"], one["from_name"]) for one in waiting] == [("may I?", agent.name)]
    await owner.does("POST", f"/v1/messages/{message_id}/answer", {"text": "yes"}, pod=service.pods[1])
    async with agent.stream() as events:
        await event(events, "hello")
        assert (await event(events, "notice"))["answer"] == "yes"


async def test_who_may_call_is_asked_first(service: Service) -> None:
    pod, owner = service.pods[0], await service.person()
    agent = await owner.agent("one")
    nobody = {"text": "an unread body"}
    await _refused(await pod.call("POST", "/v1/messages", {}, nobody), 401, "no_token")
    await _refused(await pod.call("GET", "/v1/stream", {"x-agent-claim": "1"}), 401, "no_token")

    stranger = Issuer(service.issuer.url)
    theirs = {"authorization": f"Bearer {stranger.token(service.customer, owner.user)}"}
    await _refused(await pod.call("GET", "/v1/me", theirs), 401, "bad_token")
    for_another = {
        "authorization": f"Bearer {service.issuer.token(service.customer, owner.user, aud=('https://other.test',))}"
    }
    await _refused(await pod.call("GET", "/v1/me", for_another), 401, "bad_token")
    of_another_customer = {"authorization": f"Bearer {service.issuer.token(uuid7(), owner.user)}"}
    await _refused(await pod.call("GET", "/v1/me", of_another_customer), 401, "bad_token")

    # a person is no agent, and an agent no person
    as_agent = owner.headers | {"x-agent-claim": "1"}
    assert (await pod.call("POST", "/v1/claim/renew", as_agent)).status_code == 401
    assert (await pod.call("POST", "/v1/agents", agent.headers, {"name": "more"})).status_code == 401


async def test_an_agent_is_held_to_its_key_and_its_claim(service: Service) -> None:
    owner = await service.person()
    agent, other = await owner.agent("one"), await owner.agent("two")
    hers = {"from": agent.name, "to": other.name, "text": "hello"}

    bare = {"authorization": f"Bearer {agent.token}"}
    await _refused(await agent.pod.call("POST", "/v1/claim/renew", bare), 409, "claim_needed")
    held = await agent.pod.call("POST", "/v1/claim", bare, {})
    await _refused(held, 409, "claimed")

    old = agent.headers
    await agent.claim(take_over=True)
    refused = await _refused(await agent.pod.call("POST", "/v1/messages", old, hers), 409, "claim_lost")
    assert refused["try_again"] is False
    await agent.does("POST", "/v1/messages", hers)

    who = {"customer_id": agent.added["customer_id"], "agent_id": agent.id}
    await _refused(await agent.pod.call("POST", "/v1/agents/token", {}, who), 401, "no_proof")
    stolen = other.proof("/v1/agents/token")
    assert (await agent.pod.call("POST", "/v1/agents/token", stolen, who)).status_code == 401

    await owner.does("POST", f"/v1/agents/{agent.id}/revoke", {}, pod=service.pods[1])
    await _refused(await agent.call("POST", "/v1/messages", hers), 401, "bad_key")
    assert (await agent.pod.call("POST", "/v1/agents/token", agent.proof("/v1/agents/token"), who)).status_code == 401


async def test_an_inbox_one_may_not_write_to_is_refused_as_one_that_does_not_exist(service: Service) -> None:
    here, there = await service.person(), await service.person()
    mine, theirs = await here.agent("mine"), await there.agent("theirs")
    said = []
    for to in (theirs.name, theirs.inbox, f"{there.name}/nothing", f"{uuid7()}"):
        answer = await mine.call("POST", "/v1/messages", {"from": mine.name, "to": to, "text": "hello"})
        said.append((await _refused(answer, 403, answer.json()["refusal"]["code"]), to))
    assert all(refusal == said[0][0] for refusal, _ in said), said
    assert said[0][0]["who_can_grant"]
    read = [await mine.call("GET", f"/v1/inboxes/{inbox}/messages") for inbox in (theirs.inbox, uuid7())]
    assert read[0].status_code == 403 and read[0].json() == read[1].json()
    listed = (await mine.does("GET", "/v1/inboxes"))["inboxes"]
    assert theirs.name not in {inbox["name"] for inbox in listed}
    # nor by letting it in to something of one's own
    tries = [
        await here.call("POST", "/v1/access", {"who": who, "on": mine.name, "role": "MessageSender"})
        for who in (theirs.name, f"{there.name}/nothing")
    ]
    assert tries[0].status_code >= 400 and tries[0].json() == tries[1].json()
    await there.does("POST", "/v1/access", {"who": here.name, "on": theirs.name, "role": "MessageSender"})
    await mine.sends(theirs.name, "let in")


async def test_a_text_too_long_is_refused_whole(service: Service) -> None:
    asks, helps = await _pair(service)
    too_long = {"from": asks.name, "to": helps.name, "text": "x" * 9001}
    refused = await _refused(await asks.call("POST", "/v1/messages", too_long), 413, "too_long")
    assert "9001" in str(refused["message"])
    await _refused(await asks.call("POST", "/v1/messages", too_long | {"text": "x" * 500_000}), 413, "too_long")
    waiting = f"/v1/inboxes/{helps.inbox}/messages"
    assert (await helps.does("GET", waiting))["messages"] == []
    # one that just fits is whole, and so is an answer longer than a question's usual limit
    message_id = await asks.sends(helps.name, "y" * 9000, kind="question")
    async with helps.stream() as events:
        await event(events, "hello")
        came = await event(events, "delivery")
    assert came["text"] == "y" * 9000
    answer, path = {"text": "z" * 9000, "handover": came["handover"]}, f"/v1/messages/{message_id}/answer"
    await _refused(await helps.call("POST", path, answer | {"text": "z" * 9001}), 413, "too_long")
    await helps.does("POST", path, answer)
    async with asks.stream() as events:
        await event(events, "hello")
        assert (await event(events, "notice"))["answer"] == "z" * 9000


async def test_what_cannot_be_read_is_refused_and_not_quoted(service: Service) -> None:
    asks, helps = await _pair(service)
    good = {"from": asks.name, "to": helps.name, "text": "hello"}
    for wrong in ({"text": ["a secret"]}, {"customer_id": "a secret"}, {"text": "a secret\x00"}, {"kind": "a secret"}):
        answer = await asks.call("POST", "/v1/messages", good | wrong)
        await _refused(answer, 422, "bad_request")
        assert "a secret" not in answer.text
    await _refused(await asks.call("GET", "/v1/nothing"), 404, "no_such_call")
    await _refused(await asks.call("DELETE", "/v1/me"), 404, "no_such_call")
    await _refused(await asks.call("GET", "/v1/inboxes?cursor=nonsense"), 422, "bad_request")
    await _refused(await asks.call("GET", f"/v1/messages/{uuid7()}"), 404, "not_found")


async def test_a_stream_is_only_for_one_that_confirms(service: Service) -> None:
    agent = await (await service.person()).agent("one")
    await _refused(await agent.call("GET", "/v1/stream"), 422, "must_confirm")


async def test_a_stream_closes_when_its_claim_is_taken_over_or_its_key_revoked(service: Service) -> None:
    owner = await service.person()
    agent = await owner.agent("one")
    async with agent.stream() as first:
        await event(first, "hello")
        agent.pod = service.pods[1]
        await agent.claim(take_over=True)
        closed = (await event(first, "closed", within=5))["refusal"]
        assert (closed["code"], closed["try_again"]) == ("claim_lost", False)
        assert [each async for each in first] == []
    (over,) = [line for line in service.said().splitlines() if "stream closed" in line and agent.id in line]
    assert "claim_lost" in over
    async with agent.stream() as second:
        await event(second, "hello")
        await owner.does("POST", f"/v1/agents/{agent.id}/revoke", {})
        assert (await event(second, "closed", within=5))["refusal"]["code"] == "bad_key"


async def test_what_somebody_runs_is_theirs_to_manage(service: Service) -> None:
    """every call that changes the directory, once, by who may and who may not."""
    owner, guest = await service.person(), await service.person()
    agent = await owner.agent("one")
    space = (await owner.does("GET", "/v1/me"))["person"]["space"]["space"]
    made = await owner.does("POST", "/v1/inboxes", {"space": space, "name": "news"})
    inbox = f"/v1/inboxes/{made['inbox']}"
    changes: list[tuple[str, dict[str, object]]] = [
        (f"{inbox}/topic", {"topic": True}),
        (f"{inbox}/topic", {"topic": False}),
        (f"{inbox}/workers", {"agent": agent.id}),
        (f"{inbox}/workers/remove", {"agent": agent.id}),
        ("/v1/access", {"who": guest.name, "on": made["inbox"], "role": "MessageSender"}),
        ("/v1/access/remove", {"who": guest.name, "on": made["inbox"]}),
        (f"{inbox}/name", {"name": "old-news"}),
        (f"/v1/agents/{agent.id}/codes", {}),
    ]
    for path, body in changes:
        assert (await guest.call("POST", path, body)).status_code in (403, 404), path
        await owner.does("POST", path, body)
    assert (await owner.call("POST", "/v1/agents", {"name": "root-helper", "system": True})).status_code == 403
    assert (await owner.call("POST", f"/v1/people/{guest.user}/remove", {})).status_code == 403
    assert (await service.admin.does("GET", f"/v1/people/{guest.user}/grants"))["grants"] == []
    await service.admin.does("POST", f"/v1/people/{guest.user}/remove", {})
    assert (await guest.does("GET", "/v1/me"))["person"]["space"]["removed"] is True


async def test_a_system_agent_acts_for_a_person_by_that_persons_own_token(service: Service) -> None:
    person = await service.person()
    system, own = await service.admin.agent("keeper", system=True), await person.agent("one")
    sent = {"from": system.name, "to": own.name, "text": "for you"}
    await person.does("POST", "/v1/access", {"who": system.inbox, "on": own.name, "role": "MessageSender"})
    await system.does("POST", "/v1/messages", sent)
    # acting for somebody, it may do no more than they may: they do not work the inbox this is from
    acting = system.headers | {"x-acting-for": person.headers["authorization"]}
    await _refused(await system.pod.call("POST", "/v1/messages", acting, sent), 403, "not_your_inbox")
    await service.admin.does("POST", f"/v1/inboxes/{system.inbox}/workers", {"person": f"{person.user}"})
    assert (await system.pod.call("POST", "/v1/messages", acting, sent)).status_code == 200
    nobody = system.headers | {"x-acting-for": "Bearer nobody"}
    await _refused(await system.pod.call("POST", "/v1/messages", nobody, sent), 401, "bad_token")
    await _refused(
        await own.pod.call("GET", "/v1/me", own.headers | {"x-acting-for": person.headers["authorization"]}),
        403,
        "may_not_act_for",
    )


async def test_it_is_ready_and_its_logs_hold_no_secret(service: Service) -> None:
    for path in ("/healthz/live", "/healthz/ready"):
        answer = await service.pods[0].call("GET", path)
        assert answer.status_code == 200 and answer.json()["healthy"] is True
    asks, helps = await _pair(service)
    await asks.sends(helps.name, "the words of a message")
    await asks.call(
        "POST", "/v1/messages", {"from": asks.name, "to": helps.name, "text": "x", "kind": "the wrong words"}
    )
    found = await asks.pod.call("POST", "/v1/claim/renew", asks.headers | {"x-correlation-id": "the-call-i-made"}, [])
    assert found.headers["x-correlation-id"] == "the-call-i-made"
    logged = service.said()
    assert "a call was refused" in logged
    (line,) = [line for line in logged.splitlines() if "the-call-i-made" in line and "a call was refused" in line]
    assert asks.id in line and f"{service.customer}" in line
    for secret in ("the words of a message", "the wrong words", "a secret", SECRET, asks.token, "eyJ"):
        assert secret not in logged, secret
