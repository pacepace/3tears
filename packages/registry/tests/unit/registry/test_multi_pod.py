"""tests for multi-pod tool routing across registry components."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from threetears.core.tool_wire import CallContext

from threetears.core.tool_wire import HeartbeatMessage, RegistrationManifest, ToolManifestEntry
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.nats import (
    IncomingMessage,
    RequestBusyError,
    RequestError,
    RequestFailedError,
    RequestFailureKind,
    set_default_namespace,
)
from threetears.registry.catalog import CatalogEntry, ToolCatalog, ToolEndpoint
from threetears.registry.discovery import DiscoverRequest, DiscoverToolEntry, DiscoveryHandler
from threetears.registry.health import HeartbeatSubscriber
from threetears.registry.heartbeat_collection import HeartbeatCollection
from threetears.registry.l1_cache import create_registry_l1_backend
from threetears.registry.proxy import ProxyCallResponse
from threetears.registry.registration import RegistrationHandler
from threetears.registry.routing import LeastConnectionsStrategy

from .copy_entries import uniform_entry

from .dispatch_auth import make_authed_request, make_proxy


@pytest.fixture(autouse=True)
def _bind_namespace() -> None:
    """default namespace so :class:`Subjects` builders are deterministic."""
    set_default_namespace("test")


def _build_heartbeat_subscriber(
    catalog: ToolCatalog,
    timeout: float = 30.0,
    max_consecutive_misses: int = 1,
) -> tuple[HeartbeatSubscriber, HeartbeatCollection]:
    """construct a HeartbeatSubscriber + HeartbeatCollection pair for a test.

    ``max_consecutive_misses`` defaults to 1 (evict on the first missed
    sweep) so the eviction-mechanics tests here reach eviction in a
    single sweep.

    :param catalog: tool catalog to be driven by the subscriber
    :ptype catalog: ToolCatalog
    :param timeout: liveness timeout for the sweep
    :ptype timeout: float
    :param max_consecutive_misses: consecutive missed sweeps tolerated
        before full eviction
    :ptype max_consecutive_misses: int
    :return: subscriber + collection pair wired against a fresh L1
    :rtype: tuple[HeartbeatSubscriber, HeartbeatCollection]
    """
    l1 = create_registry_l1_backend()
    registry = CollectionRegistry()
    registry.configure(l1_backend=l1)
    config = DefaultCoreConfig(collection_flush="ALWAYS", collection_flush_tables="")
    collection = HeartbeatCollection(registry, config)
    subscriber = HeartbeatSubscriber(
        catalog,
        collection,
        namespace="test",
        timeout=timeout,
        max_consecutive_misses=max_consecutive_misses,
    )
    return subscriber, collection


# -- helpers --


def _make_manifest(
    pod_id: str = "pod-001",
    tools: list[dict[str, Any]] | None = None,
) -> RegistrationManifest:
    """create registration manifest for testing.

    :param pod_id: pod identifier
    :ptype pod_id: str
    :param tools: optional list of tool dicts
    :ptype tools: list[dict[str, Any]] | None
    :return: test registration manifest
    :rtype: RegistrationManifest
    """
    if tools is None:
        tools = [
            {
                "name": "threetears.calculator",
                "version": "1.0.0",
                "description": "calculator tool",
                "input_schema": {"type": "object", "properties": {}},
            },
        ]
    tool_entries = [ToolManifestEntry(**t) for t in tools]
    result = RegistrationManifest(pod_id=pod_id, tools=tool_entries)
    return result


def _make_nats_msg(
    data: bytes,
    reply: str | None = "reply.subject",
) -> IncomingMessage:
    """build a wrapper :class:`IncomingMessage` envelope.

    :param data: raw message payload bytes
    :ptype data: bytes
    :param reply: optional reply subject; ``None`` for fire-and-forget
    :ptype reply: str | None
    :return: wrapper-shaped envelope
    :rtype: IncomingMessage
    """
    return IncomingMessage(data=data, reply_subject=reply, subject="3tears.tools.register")


_DEFAULT_CORRELATION_ID = UUID("01948a00-6666-7000-8000-0000abcdef01")


# the enforce-only auth scaffolding (token+pop requests + a JWKS-wired proxy) is shared across the
# registry dispatch-test modules; see ``dispatch_auth``. these aliases keep the test bodies reading
# the same while every dispatch is now authenticated (v0.13.9 verifies identity + pop, fail-closed).
_make_call_request = make_authed_request
_make_proxy = make_proxy


def _make_tool_response(
    success: bool = True,
    content: str = "result: 4",
    correlation_id: UUID | None = None,
) -> bytes:
    """build the bytes :meth:`NatsClient.request_raw` returns for a tool reply.

    :param success: whether tool execution succeeded
    :ptype success: bool
    :param content: result content string
    :ptype content: str
    :param correlation_id: request correlation identifier stamped on
        the echoed :class:`CallContext`; defaults to a stable UUID
    :ptype correlation_id: UUID | None
    :return: serialized response bytes
    :rtype: bytes
    """
    effective_correlation_id = correlation_id if correlation_id is not None else _DEFAULT_CORRELATION_ID
    response = ProxyCallResponse(
        success=success,
        content=content,
        context=CallContext(correlation_id=effective_correlation_id),
    )
    return response.model_dump_json().encode("utf-8")


def _make_endpoint(
    pod_id: str = "pod-001",
    status: str = "available",
    in_flight: int = 0,
) -> ToolEndpoint:
    """create tool endpoint for testing.

    :param pod_id: identifier of pod serving this tool
    :ptype pod_id: str
    :param status: availability status
    :ptype status: str
    :param in_flight: number of currently in-flight calls
    :ptype in_flight: int
    :return: test tool endpoint
    :rtype: ToolEndpoint
    """
    result = ToolEndpoint(
        pod_id=pod_id,
        status=status,
        in_flight=in_flight,
        date_last_heartbeat=datetime.now(UTC),
    )
    return result


def _make_catalog_entry(
    tool_name: str = "threetears.calculator",
    tool_version: str = "1.0.0",
    endpoints: list[ToolEndpoint] | None = None,
) -> CatalogEntry:
    """create catalog entry with endpoints for testing.

    :param tool_name: namespaced tool name
    :ptype tool_name: str
    :param tool_version: semver version string
    :ptype tool_version: str
    :param endpoints: list of tool endpoints
    :ptype endpoints: list[ToolEndpoint] | None
    :return: test catalog entry
    :rtype: CatalogEntry
    """
    if endpoints is None:
        endpoints = []
    result = uniform_entry(
        tool_name=tool_name,
        tool_version=tool_version,
        full_name=f"{tool_name}@{tool_version}",
        description=f"test tool {tool_name}",
        input_schema={"type": "object", "properties": {"x": {"type": "integer"}}},
        endpoints=endpoints,
    )
    return result


def _make_heartbeat_msg(
    pod_id: str = "pod-001",
    tools_count: int = 1,
) -> MagicMock:
    """create mock NATS message containing heartbeat.

    :param pod_id: pod identifier
    :ptype pod_id: str
    :param tools_count: number of tools in pod
    :ptype tools_count: int
    :return: mock NATS message with heartbeat payload
    :rtype: MagicMock
    """
    heartbeat = HeartbeatMessage(
        pod_id=pod_id,
        timestamp=datetime.now(UTC).isoformat(),
        tools_count=tools_count,
    )
    msg = MagicMock()
    msg.data = heartbeat.model_dump_json().encode("utf-8")
    return msg


# -- multi-pod registration tests --


class TestMultiPodRegistration:
    """tests for multiple pods registering same tool."""

    @pytest.mark.asyncio
    async def test_two_pods_register_same_tool(self) -> None:
        """two pods register same tool; both succeed and entry has two endpoints."""
        catalog = ToolCatalog()
        handler = RegistrationHandler(catalog, namespace="test")
        nc = AsyncMock()
        await handler.start(nc)

        manifest_a = _make_manifest(pod_id="pod-A")
        msg_a = _make_nats_msg(data=manifest_a.model_dump_json().encode("utf-8"))
        await handler.handle_registration(msg_a)

        response_a = json.loads(nc.publish_reply.call_args.kwargs["message"].model_dump_json())
        assert response_a["success"] is True

        nc.reset_mock()

        manifest_b = _make_manifest(pod_id="pod-B")
        msg_b = _make_nats_msg(data=manifest_b.model_dump_json().encode("utf-8"))
        await handler.handle_registration(msg_b)

        response_b = json.loads(nc.publish_reply.call_args.kwargs["message"].model_dump_json())
        assert response_b["success"] is True

        entry = catalog.get("threetears.calculator@1.0.0")
        assert entry is not None
        assert len(entry.endpoints) == 2

        pod_ids = {ep.pod_id for ep in entry.endpoints}
        assert pod_ids == {"pod-A", "pod-B"}

    @pytest.mark.asyncio
    async def test_three_pods_register_same_tool(self) -> None:
        """three pods register same tool; entry has three endpoints."""
        catalog = ToolCatalog()
        handler = RegistrationHandler(catalog, namespace="test")
        nc = AsyncMock()
        await handler.start(nc)

        for pod_id in ("pod-A", "pod-B", "pod-C"):
            manifest = _make_manifest(pod_id=pod_id)
            msg = _make_nats_msg(data=manifest.model_dump_json().encode("utf-8"))
            await handler.handle_registration(msg)

        entry = catalog.get("threetears.calculator@1.0.0")
        assert entry is not None
        assert len(entry.endpoints) == 3

        pod_ids = {ep.pod_id for ep in entry.endpoints}
        assert pod_ids == {"pod-A", "pod-B", "pod-C"}

    @pytest.mark.asyncio
    async def test_reregistration_updates_endpoint(self) -> None:
        """pod re-registering same tool updates endpoint, does not duplicate."""
        catalog = ToolCatalog()
        handler = RegistrationHandler(catalog, namespace="test")
        nc = AsyncMock()
        await handler.start(nc)

        manifest = _make_manifest(pod_id="pod-A")
        msg = _make_nats_msg(data=manifest.model_dump_json().encode("utf-8"))
        await handler.handle_registration(msg)

        entry = catalog.get("threetears.calculator@1.0.0")
        assert entry is not None
        assert len(entry.endpoints) == 1
        first_heartbeat = entry.endpoints[0].date_last_heartbeat

        nc.reset_mock()

        manifest_again = _make_manifest(pod_id="pod-A")
        msg_again = _make_nats_msg(data=manifest_again.model_dump_json().encode("utf-8"))
        await handler.handle_registration(msg_again)

        response = json.loads(nc.publish_reply.call_args.kwargs["message"].model_dump_json())
        assert response["success"] is True

        entry_after = catalog.get("threetears.calculator@1.0.0")
        assert entry_after is not None
        assert len(entry_after.endpoints) == 1
        assert entry_after.endpoints[0].pod_id == "pod-A"
        assert entry_after.endpoints[0].date_last_heartbeat >= first_heartbeat


# -- multi-pod routing tests --


class TestMultiPodRouting:
    """tests for routing across multiple pod endpoints."""

    def test_routes_to_different_pods(self) -> None:
        """routing strategy can select from multiple endpoints with zero in_flight."""
        ep_a = _make_endpoint(pod_id="pod-A", in_flight=0)
        ep_b = _make_endpoint(pod_id="pod-B", in_flight=0)
        strategy = LeastConnectionsStrategy()

        selected = strategy.select([ep_a, ep_b])
        assert selected is not None
        assert selected.pod_id in {"pod-A", "pod-B"}

    def test_least_connections_prefers_idle_pod(self) -> None:
        """routing strategy selects idle pod over busy pod."""
        ep_a = _make_endpoint(pod_id="pod-A", in_flight=3)
        ep_b = _make_endpoint(pod_id="pod-B", in_flight=0)
        strategy = LeastConnectionsStrategy()

        selected = strategy.select([ep_a, ep_b])
        assert selected is not None
        assert selected.pod_id == "pod-B"
        assert selected.in_flight == 0

    @pytest.mark.asyncio
    async def test_in_flight_decremented_on_timeout(self) -> None:
        """in_flight counter returns to zero after call timeout."""
        catalog = ToolCatalog()
        entry = _make_catalog_entry(
            endpoints=[_make_endpoint(pod_id="pod-A", in_flight=0)],
        )
        await catalog.register(entry)

        proxy = _make_proxy(catalog, namespace="test", timeout=1.0)
        nc = AsyncMock()
        nc.request_raw = AsyncMock(side_effect=TimeoutError("timed out"))
        await proxy.start(nc)

        request = _make_call_request()
        msg = _make_nats_msg(data=request.model_dump_json().encode("utf-8"))
        await proxy.handle_call(msg)

        registered_entry = catalog.get("threetears.calculator@1.0.0")
        assert registered_entry is not None
        assert registered_entry.endpoints[0].in_flight == 0

    @pytest.mark.asyncio
    async def test_in_flight_decremented_on_success(self) -> None:
        """in_flight counter returns to zero after successful call."""
        catalog = ToolCatalog()
        entry = _make_catalog_entry(
            endpoints=[_make_endpoint(pod_id="pod-A", in_flight=0)],
        )
        await catalog.register(entry)

        proxy = _make_proxy(catalog, namespace="test", timeout=5.0)
        nc = AsyncMock()
        nc.request_raw = AsyncMock(return_value=_make_tool_response())
        await proxy.start(nc)

        request = _make_call_request()
        msg = _make_nats_msg(data=request.model_dump_json().encode("utf-8"))
        await proxy.handle_call(msg)

        registered_entry = catalog.get("threetears.calculator@1.0.0")
        assert registered_entry is not None
        assert registered_entry.endpoints[0].in_flight == 0


# -- multi-pod failover tests --


class TestMultiPodFailover:
    """tests for pod failure handling with surviving pods."""

    @pytest.mark.asyncio
    async def test_dead_pod_endpoint_removed_survivor_continues(self) -> None:
        """dead pod endpoint removed; surviving pod continues serving tool."""
        catalog = ToolCatalog()
        entry = _make_catalog_entry(
            endpoints=[
                _make_endpoint(pod_id="pod-A"),
                _make_endpoint(pod_id="pod-B"),
            ],
        )
        await catalog.register(entry)

        subscriber, collection = _build_heartbeat_subscriber(catalog, timeout=30.0)

        stale_time = datetime.now(UTC) - timedelta(seconds=60)
        recent_time = datetime.now(UTC) - timedelta(seconds=5)

        stale_entity = collection.create(
            {
                "pod_id": "pod-A",
                "date_last_heartbeat": stale_time,
                "tools": ["threetears.calculator@1.0.0"],
                "tools_count": 1,
                "status": "healthy",
                "consecutive_misses": 0,
            }
        )
        healthy_entity = collection.create(
            {
                "pod_id": "pod-B",
                "date_last_heartbeat": recent_time,
                "tools": ["threetears.calculator@1.0.0"],
                "tools_count": 1,
                "status": "healthy",
                "consecutive_misses": 0,
            }
        )
        await collection.save_entity(stale_entity)
        await collection.save_entity(healthy_entity)
        subscriber.track_pods({"pod-A", "pod-B"})

        await subscriber.run_health_check()

        assert "pod-A" not in subscriber.known_pod_ids
        assert "pod-B" in subscriber.known_pod_ids

        surviving_entry = catalog.get("threetears.calculator@1.0.0")
        assert surviving_entry is not None
        assert len(surviving_entry.endpoints) == 1
        assert surviving_entry.endpoints[0].pod_id == "pod-B"

        strategy = LeastConnectionsStrategy()
        selected = strategy.select(surviving_entry.endpoints)
        assert selected is not None
        assert selected.pod_id == "pod-B"

    @pytest.mark.asyncio
    async def test_dead_pod_call_fails_over_to_healthy_pod(self) -> None:
        """a call to a not-yet-evicted dead pod fails over to a healthy sibling pod.

        the first forward hits a transport failure ("no responders" ->
        TOOL_UNAVAILABLE), which the proxy retries against the other
        available endpoint. the second forward succeeds, so the agent
        receives a successful response instead of a whole-request
        failure. this closes the window between a pod dying and the
        heartbeat sweep evicting its catalog endpoints.
        """
        catalog = ToolCatalog()
        entry = _make_catalog_entry(
            endpoints=[
                _make_endpoint(pod_id="pod-dead", in_flight=0),
                _make_endpoint(pod_id="pod-live", in_flight=0),
            ],
        )
        await catalog.register(entry)

        proxy = _make_proxy(catalog, namespace="test", timeout=5.0)
        nc = AsyncMock()
        nc.request_raw = AsyncMock(
            side_effect=[
                RequestError("no responders available for request"),
                _make_tool_response(success=True, content="result: ok"),
            ]
        )
        await proxy.start(nc)

        request = _make_call_request()
        msg = _make_nats_msg(data=request.model_dump_json().encode("utf-8"))
        await proxy.handle_call(msg)
        await asyncio.sleep(0)

        # both endpoints were tried: the dead one, then the failover
        assert nc.request_raw.await_count == 2
        published = nc.publish_reply.call_args.kwargs["message"]
        assert published.success is True
        assert published.content == "result: ok"

        # in_flight settles back to zero on both endpoints
        settled = catalog.get("threetears.calculator@1.0.0")
        assert settled is not None
        assert all(ep.in_flight == 0 for ep in settled.endpoints)

    @pytest.mark.asyncio
    async def test_every_endpoint_unreachable_answers_not_ready(self) -> None:
        """when no endpoint takes the call, the caller is told to retry, not that the tool is gone.

        The tool exists and has endpoints; none of them took this call, so it never ran and a retry
        is safe. TOOL_UNAVAILABLE here reads as "no such tool" (the hub answers it with 404), which
        is how a scheduled caller on cobalt prod was told a tool did not exist during a pod restart
        (2026-10-31). TOOL_RESTARTING is the retryable answer (503), a code of its own so a timed caller retries it
        in seconds rather than at its next interval, as it would TOOL_NOT_READY's "still loading".
        """
        catalog = ToolCatalog()
        entry = _make_catalog_entry(
            endpoints=[
                _make_endpoint(pod_id="pod-A", in_flight=0),
                _make_endpoint(pod_id="pod-B", in_flight=0),
            ],
        )
        await catalog.register(entry)

        proxy = _make_proxy(catalog, namespace="test", timeout=5.0)
        nc = AsyncMock()
        nc.request_raw = AsyncMock(side_effect=RequestError("no responders available for request"))
        await proxy.start(nc)

        request = _make_call_request()
        msg = _make_nats_msg(data=request.model_dump_json().encode("utf-8"))
        await proxy.handle_call(msg)
        await asyncio.sleep(0)

        assert nc.request_raw.await_count == 2
        published = nc.publish_reply.call_args.kwargs["message"]
        assert published.success is False
        assert published.error_code == "TOOL_RESTARTING"

    @pytest.mark.asyncio
    async def test_timeout_does_not_fail_over(self) -> None:
        """a TOOL_TIMEOUT is not retried against another pod (double-execution risk).

        a timeout may have reached the pod and be executing, so failing
        over would risk running a non-idempotent tool twice. only a
        transport-level dead-pod failure (TOOL_UNAVAILABLE) is retried.
        """
        catalog = ToolCatalog()
        entry = _make_catalog_entry(
            endpoints=[
                _make_endpoint(pod_id="pod-A", in_flight=0),
                _make_endpoint(pod_id="pod-B", in_flight=0),
            ],
        )
        await catalog.register(entry)

        proxy = _make_proxy(catalog, namespace="test", timeout=1.0)
        nc = AsyncMock()
        nc.request_raw = AsyncMock(side_effect=TimeoutError("timed out"))
        await proxy.start(nc)

        request = _make_call_request()
        msg = _make_nats_msg(data=request.model_dump_json().encode("utf-8"))
        await proxy.handle_call(msg)
        await asyncio.sleep(0)

        # exactly one forward: a timeout does not trigger failover
        assert nc.request_raw.await_count == 1
        published = nc.publish_reply.call_args.kwargs["message"]
        assert published.success is False
        assert published.error_code == "TOOL_TIMEOUT"

    @pytest.mark.asyncio
    async def test_a_pod_whose_handler_failed_is_not_failed_over(self) -> None:
        """a pod that answered its handler failed may have run the tool: TOOL_FAILED, never sent to a sibling.

        Flips if the failure answer reads as a dead pod (TOOL_UNAVAILABLE), which the loop sends to the next pod
        and the hub's scheduled calls retry, running a tool that may have done part of its work a second time
        (owner ruling 1: nothing is sent again for a failure answer).
        """
        catalog = ToolCatalog()
        entry = _make_catalog_entry(
            endpoints=[
                _make_endpoint(pod_id="pod-A", in_flight=0),
                _make_endpoint(pod_id="pod-B", in_flight=0),
            ],
        )
        await catalog.register(entry)

        proxy = _make_proxy(catalog, namespace="test", timeout=5.0)
        nc = AsyncMock()
        failed = RequestFailedError(
            subject="test.tools.internal.pod-A", kind=RequestFailureKind.BROKE, reference="1a2b3c4d"
        )
        nc.request_raw = AsyncMock(side_effect=failed)
        await proxy.start(nc)

        request = _make_call_request()
        msg = _make_nats_msg(data=request.model_dump_json().encode("utf-8"))
        await proxy.handle_call(msg)
        await asyncio.sleep(0)

        assert nc.request_raw.await_count == 1
        published = nc.publish_reply.call_args.kwargs["message"]
        assert published.success is False
        assert published.error_code == "TOOL_FAILED"
        assert "1a2b3c4d" in published.error and "may have run" in published.error

    @pytest.mark.asyncio
    async def test_a_failure_answer_is_logged_as_the_pods_answer_with_its_reference(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """the hub's log line for a pod's failure answer says the pod answered, and carries the answer's reference.

        Flips if it is logged as a transport failure (the dead-pod story) or without the reference, which is the one
        thing that finds the pod's own line for the failure (Critic R-4).
        """
        catalog = ToolCatalog()
        await catalog.register(_make_catalog_entry(endpoints=[_make_endpoint(pod_id="pod-A", in_flight=0)]))
        proxy = _make_proxy(catalog, namespace="test", timeout=5.0)
        nc = AsyncMock()
        nc.request_raw = AsyncMock(
            side_effect=RequestFailedError(
                subject="test.tools.internal.pod-A", kind=RequestFailureKind.BROKE, reference="9c8d7e6f"
            )
        )
        await proxy.start(nc)

        request = _make_call_request()
        with caplog.at_level(logging.WARNING, logger="threetears.registry.proxy"):
            await proxy.handle_call(_make_nats_msg(data=request.model_dump_json().encode("utf-8")))
            await asyncio.sleep(0)

        messages = [record.getMessage() for record in caplog.records]
        assert "tool call failed in transport" not in messages
        (answered,) = [
            record for record in caplog.records if record.getMessage() == "tool pod answered a call with a failure"
        ]
        extra = getattr(answered, "extra_data", {})
        assert extra["reference"] == "9c8d7e6f"
        assert extra["pod_id"] == "pod-A"
        assert extra["error_code"] == "TOOL_FAILED"

    @pytest.mark.asyncio
    async def test_a_transport_failure_is_still_logged_as_one(self, caplog: pytest.LogCaptureFixture) -> None:
        """a call that never got an answer (no responders) keeps the transport line."""
        catalog = ToolCatalog()
        await catalog.register(_make_catalog_entry(endpoints=[_make_endpoint(pod_id="pod-A", in_flight=0)]))
        proxy = _make_proxy(catalog, namespace="test", timeout=5.0)
        nc = AsyncMock()
        nc.request_raw = AsyncMock(side_effect=RequestError("no responders available for request"))
        await proxy.start(nc)

        request = _make_call_request()
        with caplog.at_level(logging.WARNING, logger="threetears.registry.proxy"):
            await proxy.handle_call(_make_nats_msg(data=request.model_dump_json().encode("utf-8")))
            await asyncio.sleep(0)

        messages = [record.getMessage() for record in caplog.records]
        assert "tool call failed in transport" in messages
        assert "tool pod answered a call with a failure" not in messages

    @pytest.mark.asyncio
    async def test_a_busy_answer_reaches_the_caller_with_no_second_pod_asked(self) -> None:
        """a pod that answered busy ran out of a resource it waits for, but earlier steps of the tool may have run:
        the caller hears TOOL_NOT_READY at once and no sibling is asked (owner ruling 1: nothing is sent again).

        Flips if busy reads as a dead pod (TOOL_UNAVAILABLE), which the loop sends to the next pod.
        """
        catalog = ToolCatalog()
        entry = _make_catalog_entry(
            endpoints=[
                _make_endpoint(pod_id="pod-busy", in_flight=0),
                _make_endpoint(pod_id="pod-live", in_flight=0),
            ],
        )
        await catalog.register(entry)

        proxy = _make_proxy(catalog, namespace="test", timeout=5.0)
        nc = AsyncMock()
        nc.request_raw = AsyncMock(
            side_effect=[
                RequestBusyError(subject="test.tools.internal.pod-busy", reference="5e6f7a8b"),
                _make_tool_response(success=True, content="result: ok"),
            ]
        )
        await proxy.start(nc)

        request = _make_call_request()
        msg = _make_nats_msg(data=request.model_dump_json().encode("utf-8"))
        await proxy.handle_call(msg)
        await asyncio.sleep(0)

        assert nc.request_raw.await_count == 1
        published = nc.publish_reply.call_args.kwargs["message"]
        assert published.success is False
        assert published.error_code == "TOOL_NOT_READY"
        assert "5e6f7a8b" in published.error and "earlier steps of the tool may have" in published.error

    @pytest.mark.asyncio
    async def test_all_pods_dead_removes_entry(self) -> None:
        """all pods timing out removes entire catalog entry."""
        catalog = ToolCatalog()
        entry = _make_catalog_entry(
            endpoints=[
                _make_endpoint(pod_id="pod-A"),
                _make_endpoint(pod_id="pod-B"),
            ],
        )
        await catalog.register(entry)

        subscriber, collection = _build_heartbeat_subscriber(catalog, timeout=30.0)

        stale_time = datetime.now(UTC) - timedelta(seconds=60)
        for pod_id in ("pod-A", "pod-B"):
            entity = collection.create(
                {
                    "pod_id": pod_id,
                    "date_last_heartbeat": stale_time,
                    "tools": ["threetears.calculator@1.0.0"],
                    "tools_count": 1,
                    "status": "healthy",
                    "consecutive_misses": 0,
                }
            )
            await collection.save_entity(entity)
            subscriber.track_pod(pod_id)

        await subscriber.run_health_check()

        assert subscriber.known_pod_ids == set()
        assert catalog.get("threetears.calculator@1.0.0") is None


# -- multi-pod discovery tests --


class TestMultiPodDiscovery:
    """tests for discovery of tools served by multiple pods."""

    @pytest.mark.asyncio
    async def test_discovery_returns_tool_once_with_multiple_pods(self) -> None:
        """tool with three endpoints appears once in discovery with endpoint_count=3."""
        catalog = ToolCatalog()
        entry = _make_catalog_entry(
            endpoints=[
                _make_endpoint(pod_id="pod-A"),
                _make_endpoint(pod_id="pod-B"),
                _make_endpoint(pod_id="pod-C"),
            ],
        )
        await catalog.register(entry)

        handler = DiscoveryHandler(catalog, namespace="test")
        nc = AsyncMock()
        await handler.start(nc)

        request = DiscoverRequest(
            agent_id="agent-001",
            tool_manifest=[
                DiscoverToolEntry(name="threetears.calculator", version="1.0.0"),
            ],
        )
        msg = _make_nats_msg(data=request.model_dump_json().encode("utf-8"))
        await handler.handle_discover(msg)

        nc.publish_reply.assert_called_once()
        response_data = json.loads(nc.publish_reply.call_args.kwargs["message"].model_dump_json())
        assert len(response_data["tools"]) == 1
        tool_result = response_data["tools"][0]
        assert tool_result["name"] == "threetears.calculator"
        assert tool_result["status"] == "available"
        assert tool_result["endpoint_count"] == 3

    @pytest.mark.asyncio
    async def test_discovery_available_if_any_endpoint_available(self) -> None:
        """tool shows as available when at least one endpoint is available.

        ``endpoint_count`` counts the copies a call could actually be routed to, so the unavailable
        copy is not counted; it used to count every copy the caller was allowed, reachable or not.
        """
        catalog = ToolCatalog()
        entry = _make_catalog_entry(
            endpoints=[
                _make_endpoint(pod_id="pod-A", status="unavailable"),
                _make_endpoint(pod_id="pod-B", status="available"),
            ],
        )
        await catalog.register(entry)

        handler = DiscoveryHandler(catalog, namespace="test")
        nc = AsyncMock()
        await handler.start(nc)

        request = DiscoverRequest(
            agent_id="agent-001",
            tool_manifest=[
                DiscoverToolEntry(name="threetears.calculator", version="1.0.0"),
            ],
        )
        msg = _make_nats_msg(data=request.model_dump_json().encode("utf-8"))
        await handler.handle_discover(msg)

        nc.publish_reply.assert_called_once()
        response_data = json.loads(nc.publish_reply.call_args.kwargs["message"].model_dump_json())
        assert len(response_data["tools"]) == 1
        tool_result = response_data["tools"][0]
        assert tool_result["status"] == "available"
        assert tool_result["endpoint_count"] == 1
