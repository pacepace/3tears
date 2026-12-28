"""Integration test: a tool pod's own events reach the agents granted that pod, and an agent its own call updates.

Against a real nats-server running the allow-lists :func:`mint_user_jwt` mints from :func:`build_permissions`
exactly as the auth callout mints them, applied as config-mode ``authorization`` permissions as the sibling live
tests do. Every refusal below is the broker's own:

- **a pod's events.** The registry's declaration of ``{ns}-tool-events`` is made as the registry makes it. Tool pod
  A publishes on its own subtree and the broker acknowledges it; a re-publish with the same ``Nats-Msg-Id`` is
  stored once; A publishing under pod B's id is refused. An agent granted A creates its one durable consumer
  (the name its grant pins, filtered on A in the create subject), reads A's events, and after a restart (the
  consumer re-created, its delivery re-subscribed) reads only what it had not acknowledged. A second agent
  granted A cannot re-create the first agent's durable onto its own inbox, nor create one over pod B; the first
  agent cannot use another name, B's filter or every pod's, cannot widen the filter in the body, and cannot pull,
  inspect or delete a consumer by name; a tool pod creates no consumer on the stream at all.
- **an agent's call updates.** The registry relays a call's progress to ``{ns}.tools.updates.{agent}.{call}``; the
  calling agent's own subscription receives it, and its subscription to another caller's updates is refused.

Its server comes from ``threetears.core.testing.services``: a child process on the testament pool, a
testcontainer elsewhere. A checkout with neither skips; the pool's integration suite fails instead.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Awaitable
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest

from threetears.nats import NatsClient
from threetears.nats.subject_permissions import Principal, PrincipalPermissions, build_permissions
from threetears.nats.subjects import Subjects, get_default_namespace, set_default_namespace
from threetears.nats.tool_events import (
    TOOL_EVENTS_RETENTION_SECONDS,
    TOOL_EVENTS_STREAM_SUFFIX,
    tool_events_consumer_name,
)
from threetears.nats.user_jwt import generate_account_seed, mint_user_jwt

from .nats_support import running_nats
from .refusals import Violations, refused, watching_client_log

pytestmark = pytest.mark.integration

_NS = "podevents"
_AGENT = UUID("019470a8-b5c3-7def-8123-0000000000e1")
_OTHER_AGENT = UUID("019470a8-b5c3-7def-8123-0000000000e2")
_AGENT_POD = "01947100-0000-7000-8000-0000000000e1"
_OTHER_AGENT_POD = "01947100-0000-7000-8000-0000000000e2"
_POD_A = "01947100-0000-7000-8000-0000000000ea"
_POD_B = "01947100-0000-7000-8000-0000000000eb"
_ADMIN_PW = "admin-pw"  # noqa: S105 - ephemeral test server credential
_AGENT_PW = "agent-pw"  # noqa: S105 - ephemeral test server credential
_OTHER_PW = "other-pw"  # noqa: S105 - ephemeral test server credential
_TOOL_PW = "tool-pw"  # noqa: S105 - ephemeral test server credential
_REGISTRY_PW = "registry-pw"  # noqa: S105 - ephemeral test server credential
_WAIT = 10.0


def _minted_allow_lists(permissions: PrincipalPermissions) -> tuple[list[str], list[str]]:
    """mint a real user JWT for ``permissions`` and return its (pub allow, sub allow) lists.

    :param permissions: the resolved allow-list to mint
    :ptype permissions: PrincipalPermissions
    :return: the JWT's publish allow-list and subscribe allow-list
    :rtype: tuple[list[str], list[str]]
    """
    token = mint_user_jwt(
        account_seed=generate_account_seed(),
        user_public_key="UTEST",
        permissions=permissions,
        name="tool-pod-events-live",
        expires_in_seconds=600,
    )
    payload_seg = token.split(".")[1]
    payload = json.loads(base64.urlsafe_b64decode(payload_seg + "=" * (-len(payload_seg) % 4)))
    return payload["nats"]["pub"]["allow"], payload["nats"]["sub"]["allow"]


def _user(name: str, password: str, permissions: PrincipalPermissions) -> dict[str, object]:
    """one static-authorization user carrying a minted allow-list.

    :param name: the user name
    :ptype name: str
    :param password: the user password
    :ptype password: str
    :param permissions: the resolved allow-list to mint and apply
    :ptype permissions: PrincipalPermissions
    :return: the user entry
    :rtype: dict[str, object]
    """
    pub_allow, sub_allow = _minted_allow_lists(permissions)
    return {
        "user": name,
        "password": password,
        "permissions": {
            "publish": {"allow": pub_allow},
            "subscribe": {"allow": sub_allow},
            "allow_responses": True,
        },
    }


def _server_config(users: list[dict[str, object]]) -> str:
    """a JetStream nats-server config with a full admin and each supplied scoped user.

    :param users: the scoped users
    :ptype users: list[dict[str, object]]
    :return: the nats-server configuration text
    :rtype: str
    """
    authorization = {
        "users": [
            {
                "user": "admin",
                "password": _ADMIN_PW,
                "permissions": {"publish": ">", "subscribe": ">", "allow_responses": True},
            },
            *users,
        ]
    }
    return f"jetstream {{ store_dir: /tmp/js-store }}\nport: 4222\nauthorization {json.dumps(authorization)}\n"


async def _connect(uri: str, *, user: str, password: str, inbox_prefix: str | None = None) -> NatsClient:
    """connect the wrapper client as one configured user.

    :param uri: the server URI
    :ptype uri: str
    :param user: the user name
    :ptype user: str
    :param password: the user password
    :ptype password: str
    :param inbox_prefix: the scoped inbox the user's grant covers, or ``None`` for the default
    :ptype inbox_prefix: str | None
    :return: the connected client
    :rtype: NatsClient
    """
    return await NatsClient.connect(
        nats_url=uri,
        nats_subject_namespace=_NS,
        client_name=f"{user}-tool-pod-events",
        user=user,
        password=password,
        inbox_prefix=inbox_prefix,
        startup_timeout=timedelta(seconds=10),
    )


def _create_body(stream: str, name: str, filter_subject: str, **extra: object) -> bytes:
    """a named consumer-create request body.

    :param stream: the stream the consumer is on
    :ptype stream: str
    :param name: the consumer name
    :ptype name: str
    :param filter_subject: the body's filter
    :ptype filter_subject: str
    :param extra: further consumer config fields
    :ptype extra: object
    :return: the JSON body
    :rtype: bytes
    """
    config: dict[str, object] = {"name": name, "filter_subject": filter_subject, "ack_policy": "none", **extra}
    return json.dumps({"stream_name": stream, "config": config}).encode()


async def _subscribed_forever(nc: Any, subject: str) -> None:  # noqa: ANN401 - a raw nats-py client
    """subscribe ``subject`` and never return: the server's refusal of the subscription is what ends the check.

    :param nc: a raw nats-py client
    :ptype nc: Any
    :param subject: the subject to subscribe
    :ptype subject: str
    :return: nothing; it never returns
    :rtype: None
    """
    await nc.subscribe(subject)
    await asyncio.Event().wait()


async def test_a_pods_events_reach_only_the_agents_granted_that_pod() -> None:
    """pod A publishes durably on its own subtree; the agent granted A reads it once; every other route is refused."""
    previous_ns = get_default_namespace()
    set_default_namespace(_NS)
    try:
        agent_permissions = build_permissions(
            Principal.AGENT_POD,
            agent_id=str(_AGENT),
            pod_id=_AGENT_POD,
            conn_id=_AGENT_POD,
            tool_pod_event_grants=[_POD_A],
        )
        # a rival: another agent granted the same pod, which must still not reach the first agent's consumer
        other_permissions = build_permissions(
            Principal.AGENT_POD,
            agent_id=str(_OTHER_AGENT),
            pod_id=_OTHER_AGENT_POD,
            conn_id=_OTHER_AGENT_POD,
            tool_pod_event_grants=[_POD_A],
        )
        tool_permissions = build_permissions(Principal.TOOL_POD, pod_id=_POD_A, conn_id=_POD_A)
        config = _server_config(
            [
                _user("agent", _AGENT_PW, agent_permissions),
                _user("other", _OTHER_PW, other_permissions),
                _user("tool", _TOOL_PW, tool_permissions),
            ]
        )
        stream = f"{_NS}-{TOOL_EVENTS_STREAM_SUFFIX}"
        family = str(Subjects.tool_pod_events_wildcard())
        own_filter = str(Subjects.tool_pod_events_pod_wildcard(_POD_A))
        other_filter = str(Subjects.tool_pod_events_pod_wildcard(_POD_B))
        first = Subjects.tool_pod_events(_POD_A, "deliveries")
        under_b = Subjects.tool_pod_events(_POD_B, "deliveries")
    finally:
        set_default_namespace(previous_ns)
    name = tool_events_consumer_name(_AGENT, _POD_A)
    rival_name = tool_events_consumer_name(_OTHER_AGENT, _POD_A)
    rival_deliver = f"{other_permissions.inbox_prefix}.tool-events.{name}"
    deliver = f"{agent_permissions.inbox_prefix}.tool-events.{name}"
    durable_body = _create_body(
        stream, name, own_filter, durable_name=name, deliver_subject=deliver, ack_policy="explicit"
    )
    durable_create = f"$JS.API.CONSUMER.CREATE.{stream}.{name}.{own_filter}"

    with running_nats(config) as uri:
        hub = await _connect(uri, user="admin", password=_ADMIN_PW)
        agent: NatsClient | None = None
        other: NatsClient | None = None
        tool: NatsClient | None = None
        try:
            # === the declarer: the stream, as the registry declares it ==============================
            declared = await hub.ensure_jetstream_stream(
                name=TOOL_EVENTS_STREAM_SUFFIX, subjects=[family], max_age_seconds=TOOL_EVENTS_RETENTION_SECONDS
            )
            assert declared == stream
            admin_js = hub.raw.jetstream()

            agent = await _connect(uri, user="agent", password=_AGENT_PW, inbox_prefix=agent_permissions.inbox_prefix)
            other = await _connect(uri, user="other", password=_OTHER_PW, inbox_prefix=other_permissions.inbox_prefix)
            tool = await _connect(uri, user="tool", password=_TOOL_PW, inbox_prefix=tool_permissions.inbox_prefix)

            # === SUCCEEDS: pod A's event is acknowledged, and a retry with its id is stored once ====
            for _attempt in range(2):
                await tool.jetstream_publish(
                    subject=first, payload=b"the first delivery", headers={"Nats-Msg-Id": "event-1"}
                )
            assert (await admin_js.stream_info(stream)).state.messages == 1

            # === SUCCEEDS: the granted agent's durable consumer reads it, and acknowledges it =======
            received: asyncio.Queue[Any] = asyncio.Queue()

            async def _deliver(msg: Any) -> None:  # noqa: ANN401 - a raw nats-py message
                await received.put(msg)

            created = json.loads((await agent.raw.request(durable_create, durable_body, timeout=_WAIT)).data)
            assert "error" not in created, created
            delivery = await agent.raw.subscribe(deliver, cb=_deliver)
            message = await asyncio.wait_for(received.get(), timeout=_WAIT)
            assert (message.subject, message.data) == (first.path, b"the first delivery")
            await message.ack_sync(timeout=_WAIT)

            # === SUCCEEDS: after a restart it reads only what it has not acknowledged ===============
            await delivery.unsubscribe()
            await tool.jetstream_publish(
                subject=Subjects.tool_pod_events(_POD_A, "deliveries", namespace=_NS),
                payload=b"the second delivery",
                headers={"Nats-Msg-Id": "event-2"},
            )
            recreated = json.loads((await agent.raw.request(durable_create, durable_body, timeout=_WAIT)).data)
            assert "error" not in recreated, recreated
            await agent.raw.subscribe(deliver, cb=_deliver)
            message = await asyncio.wait_for(received.get(), timeout=_WAIT)
            assert message.data == b"the second delivery"
            await message.ack_sync(timeout=_WAIT)
            await agent.flush(timeout=_WAIT)
            assert received.empty()

            # === REFUSED by the grant: another pod's subtree, and every route around the filter =====
            probes: list[tuple[NatsClient, str, bytes]] = [
                # pod A publishing under pod B's id
                (tool, under_b.path, b"a forged delivery"),
                # a rival granted A re-creating the first agent's durable onto its own inbox: the takeover the
                # pinned name exists to refuse
                (
                    other,
                    durable_create,
                    _create_body(
                        stream,
                        name,
                        own_filter,
                        durable_name=name,
                        deliver_subject=rival_deliver,
                        ack_policy="explicit",
                    ),
                ),
                # an agent not granted B, at its own pinned name
                (
                    other,
                    f"$JS.API.CONSUMER.CREATE.{stream}.{rival_name}.{other_filter}",
                    _create_body(stream, rival_name, other_filter),
                ),
                # the granted agent, at a name not its own, over B, over every pod, and in the forms whose filter
                # rides in the body
                (agent, f"$JS.API.CONSUMER.CREATE.{stream}.a0.{own_filter}", _create_body(stream, "a0", own_filter)),
                (
                    agent,
                    f"$JS.API.CONSUMER.CREATE.{stream}.{name}.{other_filter}",
                    _create_body(stream, name, other_filter),
                ),
                (
                    agent,
                    f"$JS.API.CONSUMER.CREATE.{stream}.{name}.{_NS}.tools.events.*.*",
                    _create_body(stream, name, f"{_NS}.tools.events.*.*"),
                ),
                (agent, f"$JS.API.CONSUMER.CREATE.{stream}", _create_body(stream, "a3", family)),
                (
                    agent,
                    f"$JS.API.CONSUMER.DURABLE.CREATE.{stream}.a4",
                    _create_body(stream, "a4", family, durable_name="a4"),
                ),
                # every verb that reaches a consumer by name, its own included, and the stream itself
                (agent, f"$JS.API.CONSUMER.MSG.NEXT.{stream}.{name}", b'{"batch": 10, "expires": 1000000000}'),
                (agent, f"$JS.API.CONSUMER.INFO.{stream}.{name}", b""),
                (agent, f"$JS.API.CONSUMER.DELETE.{stream}.{name}", b""),
                (agent, f"$JS.API.STREAM.INFO.{stream}", b""),
                # a tool pod reads no pod's events, its own included
                (tool, f"$JS.API.CONSUMER.CREATE.{stream}.t1.{own_filter}", _create_body(stream, "t1", own_filter)),
            ]
            violations = Violations()
            with watching_client_log(violations):
                for client, subject, body in probes:
                    operation: Awaitable[object] = (
                        client.raw.jetstream(timeout=5).publish(subject, body)
                        if subject == under_b.path
                        else client.raw.request(subject, body, timeout=5)
                    )
                    await refused(violations, operation, naming=subject)
                # nor may anyone subscribe the family itself
                for client in (agent, other, tool):
                    await refused(violations, _subscribed_forever(client.raw, first.path), naming=first.path)

            # === REFUSED by the server: a body that widens the filter its subject was granted on ====
            for body in (
                _create_body(stream, name, family),
                _create_body(stream, name, other_filter),
                _create_body(stream, name, own_filter, filter_subjects=[other_filter]),
            ):
                response = json.loads((await agent.raw.request(durable_create, body, timeout=_WAIT)).data)
                assert "error" in response, response

            # === nothing was forged, and no refused consumer exists =================================
            assert (await admin_js.stream_info(stream)).state.messages == 2
            names = {info.name for info in await admin_js.consumers_info(stream)}
            assert names == {name}, names
        finally:
            for opened in (agent, other, tool, hub):
                if opened is not None:
                    await opened.shutdown(drain_timeout=timedelta(seconds=2))


async def test_an_agent_receives_its_own_call_updates_and_no_other_callers() -> None:
    """the registry's relay reaches the calling agent's own subtree; another caller's subtree is refused."""
    previous_ns = get_default_namespace()
    set_default_namespace(_NS)
    try:
        agent_permissions = build_permissions(
            Principal.AGENT_POD, agent_id=str(_AGENT), pod_id=_AGENT_POD, conn_id=_AGENT_POD
        )
        registry_permissions = build_permissions(Principal.REGISTRY, conn_id="registry-1")
        config = _server_config(
            [
                _user("agent", _AGENT_PW, agent_permissions),
                _user("registry", _REGISTRY_PW, registry_permissions),
            ]
        )
        own = Subjects.tools_updates(_AGENT, "call-1")
        others = [Subjects.tools_updates(_OTHER_AGENT, "call-1"), Subjects.tools_updates(_POD_A, "call-1")]
    finally:
        set_default_namespace(previous_ns)

    with running_nats(config) as uri:
        agent: NatsClient | None = None
        registry: NatsClient | None = None
        try:
            agent = await _connect(uri, user="agent", password=_AGENT_PW, inbox_prefix=agent_permissions.inbox_prefix)
            registry = await _connect(
                uri, user="registry", password=_REGISTRY_PW, inbox_prefix=registry_permissions.inbox_prefix
            )

            # === SUCCEEDS: the relayed update reaches the calling agent ============================
            received: asyncio.Queue[bytes] = asyncio.Queue()

            async def _update(msg: Any) -> None:  # noqa: ANN401 - a raw nats-py message
                await received.put(msg.data)

            await agent.raw.subscribe(own.path, cb=_update)
            await agent.flush(timeout=_WAIT)
            await registry.publish_raw(subject=own, payload=b'{"seq": 1, "progress": 1.0}')
            assert await asyncio.wait_for(received.get(), timeout=_WAIT) == b'{"seq": 1, "progress": 1.0}'

            # === REFUSED: another caller's updates ==================================================
            violations = Violations()
            with watching_client_log(violations):
                for subject in others:
                    await refused(violations, _subscribed_forever(agent.raw, subject.path), naming=subject.path)
        finally:
            for opened in (agent, registry):
                if opened is not None:
                    await opened.shutdown(drain_timeout=timedelta(seconds=2))
