"""a service with no sign-in service beside it: its people sign in by a key of each machine, from the first administrator on."""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

from .service_pods import AgentSession, Machine, Service, running_service

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def service(
    db_container: str, nats_container: str, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[Service]:
    """two pods, and no issuer trusted."""
    async with running_service(db_container, nats_container, tmp_path_factory.mktemp("people")) as running:
        del running.environ["THREETEARS_MESSAGING_TRUSTED_ISSUERS"]
        await running.start()
        await running.start()
        yield running


async def _refused(answer: httpx.Response, status: int, code: str) -> None:
    assert (answer.status_code, answer.json()["refusal"]["code"]) == (status, code), answer.text


async def _root(service: Service, name: str = "laptop") -> Machine:
    """a machine of the administrator's, signed in by the command."""
    return await Machine.registered(service, await service.says("person-code", "root"), name)


async def _new(service: Service, root: Machine) -> Machine:
    """somebody an administrator added."""
    added = await root.does("POST", "/v1/people/add", {"name": f"p{uuid4().hex[:8]}"})
    code = (await root.does("POST", f"/v1/people/{added['person_id']}/codes"))["code"]
    return await Machine.registered(service, code, "laptop")


async def _approver(service: Service, person: Machine) -> Machine:
    """a machine of somebody's that may approve, by the command: none of theirs could make its code."""
    code = await service.says("person-code", person.person, "--may-approve")
    return await Machine.registered(service, code, "phone")


async def test_people_sign_in_from_the_first_administrator_on(service: Service) -> None:
    root = await _root(service)
    me = await root.does("GET", "/v1/me")
    assert me["person"]["person_id"] == f"{service.administrator}" and me["person"]["space"]["name"] == "root"
    ann = await _new(service, root)
    # a second machine, by a code from the first, known on the other pod
    desk = await Machine.registered(service, (await ann.does("POST", "/v1/me/codes"))["code"], "desk")
    desk.pod = service.pods[1]
    keys = (await desk.does("GET", "/v1/me/keys"))["keys"]
    assert [(key["name"], key["revoked_at"]) for key in keys] == [("desk", None), ("laptop", None)]
    await _refused(await root.call("POST", f"/v1/people/{ann.person}/codes"), 409, "has_a_key")
    await _refused(await ann.call("POST", "/v1/me/keys/revoke", {"thumb": keys[1]["thumbprint"]}), 422, "bad_request")
    await desk.does("POST", "/v1/me/keys/revoke", {"thumbprint": keys[1]["thumbprint"]})
    await _refused(await ann.call("GET", "/v1/me"), 401, "bad_key")
    assert (await desk.does("GET", "/v1/me"))["person"]["person_id"] == ann.person
    await root.does("POST", f"/v1/people/{ann.person}/keys/revoke", {"every": True})
    await _refused(await desk.call("GET", "/v1/me"), 401, "bad_key")


async def test_an_agent_is_never_its_person(service: Service) -> None:
    """its token is no person's, it decides no approval, and a person's own token is for no agent to act by."""
    root = await _root(service)
    ann = await _new(service, root)
    added = await ann.does("POST", "/v1/agents", {"name": "helper"})
    agent = AgentSession(service.pods[0], added, root.as_person())
    await agent.register((await ann.does("POST", f"/v1/agents/{agent.id}/codes"))["code"])
    await agent.sign_in()
    await agent.claim()
    as_a_person = {"authorization": f"Bearer {agent.token}"}
    for path in ("/v1/me/codes", f"/v1/people/{ann.person}/codes"):
        await _refused(await agent.pod.call("POST", path, as_a_person), 401, "bad_token")
        await _refused(await agent.pod.call("POST", path, agent.headers), 401, "bad_token")
    asked = await agent.sends(
        (await ann.does("GET", "/v1/me"))["person"]["space"]["name"] + "/" + ann.name,
        "May I?",
        kind="approval",
        action_requests=[{"name": "deploy", "args": {}}],
    )
    decide = {"decisions": [{"type": "approve"}]}
    await _refused(await agent.pod.call("POST", f"/v1/messages/{asked}/answer", as_a_person, decide), 401, "bad_token")
    await _refused(await agent.call("POST", f"/v1/messages/{asked}/answer", decide), 404, "not_found")
    await (await _approver(service, ann)).does("POST", f"/v1/messages/{asked}/answer", decide)
    added = await root.does("POST", "/v1/agents", {"name": f"s{uuid4().hex[:8]}", "system": True})
    system = AgentSession(service.pods[0], added, root.as_person())
    await system.register((await root.does("POST", f"/v1/agents/{system.id}/codes"))["code"])
    await system.sign_in()
    await system.claim()
    acting = system.headers | {"x-acting-for": f"Bearer {ann.token}"}
    await _refused(await system.pod.call("GET", "/v1/me", acting), 403, "may_not_act_for")


async def test_no_secret_is_logged_and_the_command_says_who_is_nobody(service: Service) -> None:
    code = await service.says("person-code", f"{service.administrator}", "--customer", f"{service.customer}")
    root = await Machine.registered(service, code, "another")
    logged = service.said()
    for secret in (code, root.token, "eyJ"):
        assert secret not in logged
    with pytest.raises(AssertionError, match="nobody in this directory"):
        await service.says("person-code", "nobody-here")


async def test_a_machine_s_key_gives_no_approval_and_makes_no_key_that_does(service: Service) -> None:
    """an agent that reads the key beside it is its person for everything but what needs a person."""
    root = await _root(service)
    ann = await _new(service, root)
    added = await ann.does("POST", "/v1/agents", {"name": "helper"})
    agent = AgentSession(service.pods[0], added, root.as_person())
    await agent.register((await ann.does("POST", f"/v1/agents/{agent.id}/codes"))["code"])
    await agent.sign_in()
    await agent.claim()
    asked = await agent.sends(
        f"{ann.name}/{ann.name}", "May I?", kind="approval", action_requests=[{"name": "deploy", "args": {}}]
    )
    decide = {"decisions": [{"type": "approve"}]}
    assert [key["purpose"] for key in (await ann.does("GET", "/v1/me/keys"))["keys"]] == ["manage"]
    await _refused(await ann.call("POST", f"/v1/messages/{asked}/answer", decide), 403, "key_cannot_approve")
    for machine, path in ((ann, "/v1/me/codes"), (root, f"/v1/people/{root.person}/codes")):
        await _refused(await machine.call("POST", path, {"purpose": "approve"}), 403, "key_may_not")
    approver = await _approver(service, ann)
    await approver.does("POST", f"/v1/messages/{asked}/answer", decide)
    # and that one makes another that may
    await approver.does("POST", "/v1/me/codes", {"purpose": "approve"})


async def test_a_key_that_adds_sessions_agents_does_nothing_else(service: Service) -> None:
    root = await _root(service)
    ann = await _new(service, root)
    by_hand = await ann.does("POST", "/v1/agents", {"name": "helper"})
    maker = await Machine.registered(
        service, (await ann.does("POST", "/v1/me/codes", {"purpose": "add-agents"}))["code"], "server"
    )
    first = await maker.does("POST", "/v1/agents/for-session", {"name": "demo"})
    assert (first["agent"]["name"], first["agent"]["state"]) == (f"{ann.name}/demo", "away")
    session = AgentSession(service.pods[1], first["agent"], root.as_person())
    await session.register(first["code"])
    await session.sign_in()
    await session.claim()
    # made again, by either key, it is the same agent
    for machine in (maker, ann):
        again = await machine.does("POST", "/v1/agents/for-session", {"name": "demo"})
        assert (again["agent"]["agent_id"], again["agent"]["state"]) == (session.id, "connected")
    await _refused(await maker.call("POST", "/v1/agents/for-session", {"name": "helper"}), 409, "name_taken")
    for method, path, body in (
        ("GET", "/v1/me", None),
        ("GET", "/v1/agents", None),
        ("POST", f"/v1/agents/{by_hand['agent_id']}/codes", None),
        ("POST", "/v1/agents", {"name": "other"}),
        ("POST", "/v1/me/codes", {"purpose": "add-agents"}),
        ("POST", "/v1/access", {"who": "root", "on": f"{ann.name}/demo", "role": "MessageSender"}),
        ("GET", "/v1/inboxes", None),
    ):
        await _refused(await maker.call(method, path, body), 403, "key_may_not")
