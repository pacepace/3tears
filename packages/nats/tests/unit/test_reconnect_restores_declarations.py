"""a NATS restart wipes memory storage; the client puts back what it declared, and nothing else.

Found live in the devx bring-up: the tool registry declared its memory-backed result stream once,
at startup. A single-node NATS restart deleted it, and from then on every tool call failed with
``stream not found`` until someone restarted the registry by hand. Every memory-storage stream a
service declared through :class:`~threetears.nats.NatsClient` had the same hole, and so did every
memory KV bucket it declared and every durable consumer it bound on one: the server forgets all
three at once.

These run the client's real reconnect path -- the ``reconnected_cb`` nats-py is handed at connect --
against a scripted JetStream that holds streams and consumers the way a server does, so a "restart"
is the server forgetting them. The live counterpart, against a real broker, is
``tests/integration/test_a_restart_wiped_stream_comes_back_live.py``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from nats.js.api import StorageType, StreamConfig
from nats.js.errors import APIError, BadRequestError, NotFoundError

from threetears.nats import NatsClient, Subjects, set_default_namespace
from threetears.observe import cancel_and_wait
from threetears.nats.kv import build_kv_stream_config

_NS = "3tears"

#: how long a test waits for the background restoration to reach the state it expects
_SETTLE_SECONDS = 5.0


def _name_in_use() -> APIError:
    """the refusal nats-py raises when a stream is re-added with a different configuration.

    Built through nats-py's own ``APIError.from_error``, as the server's error body is, so the type
    the client's handlers catch is the one production sees.

    :return: the exception nats-py raised
    :rtype: APIError
    """
    try:
        APIError.from_error(
            {"code": 400, "err_code": 10058, "description": "stream name already in use with a different configuration"}
        )
    except APIError as raised:
        return raised
    raise AssertionError("nats-py's APIError.from_error returned instead of raising")


# parity-exempt: scripted JetStream server for the stream, consumer and bind calls the client makes on a reconnect; the real JetStreamContext surface is far larger and unrelated
class _ScriptedServer:
    """a JetStream context over server-side state a test can wipe, as a restart does.

    ``streams`` maps a stream name to the config it was created with; ``consumers`` maps
    ``(stream, durable)`` to the consumer's config. Adding a stream that exists with the SAME
    config succeeds, as JetStream's create is idempotent; with a different config it is refused
    with err_code 10058, which is what the server answers.
    """

    def __init__(self) -> None:
        self.streams: dict[str, StreamConfig] = {}
        self.consumers: dict[tuple[str, str], Any] = {}
        self.added: list[StreamConfig] = []
        self.updated: list[StreamConfig] = []
        self.deleted: list[str] = []
        self.push_binds: list[str] = []
        self.pull_binds: list[str] = []
        self.add_failures: list[Exception] = []
        self.stream_by_subject: dict[str, str] = {}
        # when set, a create lands on the server and then is never acknowledged until it is released:
        # a round cancelled there has created the stream without hearing so
        self.unacknowledged_add: asyncio.Event | None = None

    def restart(self) -> None:
        """forget every stream and every consumer, as a restart that lost the broker's storage does.

        Memory storage is always lost on a restart; on Kubernetes file storage can be too, so the
        model forgets both. A restart that kept its file storage is a reconnect with no restart.
        """
        self.streams.clear()
        self.consumers.clear()

    async def add_stream(self, config: StreamConfig) -> Any:
        self.added.append(dataclasses.replace(config))
        if self.add_failures:
            raise self.add_failures.pop(0)
        existing = self.streams.get(config.name or "")
        if existing is not None and existing != config:
            raise _name_in_use()
        self.streams[config.name or ""] = dataclasses.replace(config)
        if self.unacknowledged_add is not None:
            await self.unacknowledged_add.wait()
        return object()

    async def update_stream(self, config: StreamConfig) -> Any:
        self.updated.append(dataclasses.replace(config))
        live = self.streams.get(config.name or "")
        if live is not None and live.storage != config.storage:
            # JetStream's own refusal: a live stream's storage never changes in place
            raise BadRequestError(
                code=500, err_code=10052, description="stream configuration update can not change storage type"
            )
        self.streams[config.name or ""] = dataclasses.replace(config)
        return object()

    async def delete_stream(self, name: str) -> bool:
        self.deleted.append(name)
        if name not in self.streams:
            raise NotFoundError(code=404, err_code=10059, description="stream not found")
        del self.streams[name]
        return True

    async def stream_info(self, name: str) -> Any:
        if name not in self.streams:
            raise NotFoundError()
        return type("_Info", (), {"config": self.streams[name]})()

    async def key_value(self, name: str) -> Any:
        if f"KV_{name}" not in self.streams:
            raise NotFoundError()
        return MagicMock(name=f"kv:{name}")

    async def consumer_info(self, stream: str, durable: str) -> Any:
        if stream not in self.streams or (stream, durable) not in self.consumers:
            raise NotFoundError()
        return type("_Info", (), {"config": self.consumers[(stream, durable)]})()

    async def add_consumer(self, stream: str, config: Any) -> Any:
        self.consumers[(stream, config.durable_name)] = config
        return object()

    async def find_stream_name_by_subject(self, subject: str) -> str:
        return self.stream_by_subject[subject]

    def _bind(self, stream: str | None, durable: str, config: Any) -> None:
        name = stream or ""
        if name not in self.streams:
            raise NotFoundError()
        self.consumers.setdefault((name, durable), config)

    async def subscribe(self, subject: str, *, durable: str, stream: str | None, config: Any, **_: Any) -> Any:
        self._bind(stream, durable, config)
        self.push_binds.append(durable)
        sub = MagicMock(name=f"push:{durable}")
        sub.unsubscribe = AsyncMock()
        return sub

    async def pull_subscribe(self, subject: str, *, durable: str, stream: str | None, config: Any) -> Any:
        self._bind(stream, durable, config)
        self.pull_binds.append(durable)
        psub = MagicMock(name=f"pull:{durable}")
        psub.unsubscribe = AsyncMock()
        psub.fetch = AsyncMock(return_value=[])
        return psub


@pytest.fixture(autouse=True)
def _bind_namespace() -> None:
    set_default_namespace(_NS)


async def _connected(server: _ScriptedServer) -> tuple[NatsClient, Callable[[], Awaitable[None]]]:
    """connect a client over ``server``, returning it and the reconnect slot nats-py would call.

    :param server: the scripted JetStream server
    :ptype server: _ScriptedServer
    :return: the client and its ``reconnected_cb``
    :rtype: tuple[NatsClient, Callable[[], Awaitable[None]]]
    """
    captured: dict[str, Any] = {}
    raw = MagicMock(name="nats-py-client")
    raw.jetstream = MagicMock(return_value=server)
    raw.is_closed = False
    raw.is_connected = True
    raw.drain = AsyncMock()
    raw.close = AsyncMock()

    async def _establish(servers: list[str], options: dict[str, Any], nats_url: str) -> Any:
        captured["options"] = options
        return raw

    client = await NatsClient.connect(
        establish_connection=_establish,
        nats_url="nats://localhost:4222",
        nats_subject_namespace=_NS,
        client_name="registry",
        verify_jetstream=False,
    )
    return client, captured["options"]["reconnected_cb"]


async def _until(condition: Callable[[], bool]) -> None:
    """wait until ``condition`` holds, failing the test if it never does.

    :param condition: the state the background restoration should reach
    :ptype condition: Callable[[], bool]
    :return: nothing
    :rtype: None
    """
    deadline = asyncio.get_running_loop().time() + _SETTLE_SECONDS
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("the client did not restore what it declared in time")
        await asyncio.sleep(0.01)


_RESULTS = f"{_NS}-tools-results"


async def _declare_results_stream(client: NatsClient) -> None:
    await client.ensure_jetstream_stream(
        name="tools-results",
        subjects=[f"{_NS}.tools.result.>", f"{_NS}.tools.reply.>"],
        max_age_seconds=900.0,
        max_msgs_per_subject=1,
    )


@pytest.mark.asyncio
async def test_a_memory_stream_wiped_by_a_restart_is_declared_again_with_its_own_config() -> None:
    """the registry's defect: its result stream must come back without the registry restarting."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await _declare_results_stream(client)
    declared = server.streams[_RESULTS]

    server.restart()
    await reconnected()
    await _until(lambda: _RESULTS in server.streams)

    assert server.streams[_RESULTS] == declared
    assert declared.storage == StorageType.MEMORY
    assert declared.max_age == 900.0 and declared.max_msgs_per_subject == 1
    assert server.updated == [], "a re-declaration creates; it never updates"
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_file_stream_lost_with_the_brokers_storage_is_declared_again_with_its_own_config() -> None:
    """on Kubernetes a NATS restart can lose its storage whatever the declared type.

    Found live: after a restart that lost the JetStream volume, the hub's file-storage turn,
    delivery and audit streams were gone and nothing put them back -- the agent-router's durable
    turn consumer failed to bind with ``stream not found`` until the hub was restarted by hand.
    """
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await client.ensure_jetstream_stream(name="audit", subjects=[f"{_NS}.audit.>"], storage="file")
    stream = f"{_NS}-audit"
    declared = server.streams[stream]

    server.restart()
    await reconnected()
    await _until(lambda: stream in server.streams)

    assert server.streams[stream] == declared
    assert declared.storage == StorageType.FILE
    assert server.updated == [], "a re-declaration creates; it never updates"
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_file_stream_that_kept_its_storage_is_left_untouched() -> None:
    """a plain restart keeps file storage: the re-declaration is the idempotent create, nothing more."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await client.ensure_jetstream_stream(name="audit", subjects=[f"{_NS}.audit.>"], storage="file")
    stream = f"{_NS}-audit"
    declared = server.streams[stream]
    adds_before = len(server.added)

    await reconnected()
    await _until(lambda: len(server.added) > adds_before)

    assert server.streams[stream] == declared
    assert server.updated == []
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_declared_file_kv_bucket_lost_with_the_brokers_storage_is_declared_again() -> None:
    """the KV counterpart: a file-backed bucket its declarer owns comes back with the declared config."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await client.ensure_kv_bucket(name="catalog", storage="file", history=1)
    kv_stream = f"KV_{_NS}-catalog"
    declared = server.streams[kv_stream]

    server.restart()
    await reconnected()
    await _until(lambda: kv_stream in server.streams)

    assert server.streams[kv_stream] == declared
    assert declared.storage == StorageType.FILE
    assert declared.allow_direct is True
    await client.shutdown()


@pytest.mark.asyncio
@pytest.mark.expect_contained(
    TypeError,
    why="the scripted connection cannot carry a pull consumer's UNSUB, and stop contains that as it would a broken transport",
)
async def test_a_pull_durable_on_a_lost_file_stream_is_bound_again() -> None:
    """the agent-router's turn consumer: its stream back, the durable on it bound again."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    stream = await client.ensure_jetstream_stream(name="agents-turn", subjects=[f"{_NS}.audit.>"], storage="file")
    consumer = await client.jetstream_pull_subscribe(
        subject=Subjects.audit_wildcard(), durable="agent-turn-router", cb=_ack, max_deliver=3, stream=stream
    )

    server.restart()
    await reconnected()
    await _until(lambda: stream in server.streams)
    await consumer.fetch_and_process()

    assert (stream, "agent-turn-router") in server.consumers
    assert server.pull_binds == ["agent-turn-router", "agent-turn-router"]
    await consumer.stop()
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_stream_another_process_changed_is_left_as_it_is(caplog: pytest.LogCaptureFixture) -> None:
    """a reconnect that was only a network blip finds the stream alive; it is never reconciled back.

    another declarer of the same name may have changed it since; this client restores what a
    restart took, it does not fight over a stream that is still there.
    """
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await _declare_results_stream(client)
    changed = dataclasses.replace(server.streams[_RESULTS], max_age=60.0)
    server.streams[_RESULTS] = changed
    adds_before = len(server.added)

    with caplog.at_level(logging.INFO, logger="threetears.nats.client"):
        await reconnected()
        await _until(lambda: len(server.added) > adds_before)
        for _ in range(20):
            await asyncio.sleep(0)

    assert server.streams[_RESULTS] == changed
    assert server.updated == []
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(server.added) == adds_before + 1, "an answered refusal is final, not retried"
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_failed_redeclaration_is_logged_at_error_and_retried(caplog: pytest.LogCaptureFixture) -> None:
    """a broker still coming back must not leave the stream missing for good, nor fail silently."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await _declare_results_stream(client)

    server.restart()
    server.add_failures.append(RuntimeError("nats: timeout"))
    with caplog.at_level(logging.ERROR, logger="threetears.nats.client"):
        await reconnected()
        await _until(lambda: _RESULTS in server.streams)

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any(_RESULTS in message and "nats: timeout" in message for message in errors), errors
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_declared_memory_kv_bucket_is_declared_again() -> None:
    """a declarer's bucket comes back after a restart even when nothing in its own process touches it.

    the bucket handle self-heals only when an operation on it fails, and a process that only binds
    the bucket waits for its declarer -- so a declarer that does not use its own bucket left every
    binder waiting.
    """
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await client.ensure_kv_bucket(name="sessions", ttl=timedelta(minutes=5), history=1)
    kv_stream = f"KV_{_NS}-sessions"
    declared = server.streams[kv_stream]

    server.restart()
    await reconnected()
    await _until(lambda: kv_stream in server.streams)

    assert server.streams[kv_stream] == declared
    assert declared.allow_direct is True
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_declared_bucket_with_limit_markers_comes_back_with_them() -> None:
    """a memory bucket is recreated from the remembered declaration after every restart: the server's limit markers
    (what tells a watcher a key expired, NATS ADR-43) must be in it, or every watcher goes deaf after the first one."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await client.ensure_kv_bucket(
        name="leases", history=1, owns_bucket=True, subject_delete_marker_ttl=timedelta(seconds=60)
    )
    kv_stream = f"KV_{_NS}-leases"
    assert server.streams[kv_stream].subject_delete_marker_ttl == 60.0

    server.restart()
    await reconnected()
    await _until(lambda: kv_stream in server.streams)

    assert server.streams[kv_stream].subject_delete_marker_ttl == 60.0
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_declared_bucket_without_limit_markers_asks_for_none() -> None:
    server = _ScriptedServer()
    client, _ = await _connected(server)
    await client.ensure_kv_bucket(name="sessions", history=1)
    assert server.streams[f"KV_{_NS}-sessions"].subject_delete_marker_ttl is None
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_kv_bucket_only_bound_is_not_declared_by_the_binder() -> None:
    """a process that BINDS a bucket has no authority to create it, after a restart or ever."""
    server = _ScriptedServer()
    binder, reconnected = await _connected(server)
    server.streams[f"KV_{_NS}-shared"] = build_kv_stream_config(
        bucket=f"{_NS}-shared", ttl_seconds=0, history=1, storage_type=StorageType.MEMORY, direct=True
    )
    await binder.kv_bucket(name="shared", create_if_missing=False)

    server.restart()
    await reconnected()
    for _ in range(20):
        await asyncio.sleep(0)

    assert server.added == []
    await binder.shutdown()


@pytest.mark.asyncio
async def test_a_kv_bucket_open_that_may_create_is_not_declared_again() -> None:
    """only a declaration is put back. a kv_bucket() open declares nothing, even one that may create.

    remembering it would let a process that is not the bucket's declarer create it after a restart
    with the config it happened to open with -- ``allow_direct`` unset -- and the declarer's
    create-only restoration would then leave that bucket in place.
    """
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await client.kv_bucket(name="opened", create_if_missing=True)

    server.restart()
    server.added.clear()
    await reconnected()
    for _ in range(20):
        await asyncio.sleep(0)

    assert [config.name for config in server.added] == []
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_bind_only_declaration_is_not_declared_again() -> None:
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    server.streams[f"KV_{_NS}-shared"] = build_kv_stream_config(
        bucket=f"{_NS}-shared", ttl_seconds=0, history=1, storage_type=StorageType.MEMORY, direct=True
    )
    await client.ensure_kv_bucket(name="shared", create_if_missing=False)

    server.restart()
    await reconnected()
    for _ in range(20):
        await asyncio.sleep(0)

    assert server.added == []
    await client.shutdown()


_RATELIMITS = f"KV_{_NS}-ratelimits"


def _recreated_elsewhere_with_an_expiry(server: _ScriptedServer) -> StreamConfig:
    """another process creates the declared bucket again first, with a bucket-wide expiry of its own.

    The shape of the cobalt-dev defect: an older opener that still declared the bucket with
    ``max_age`` 300s, getting there before the declarer that owns the bucket's expiry.

    :param server: the scripted JetStream server
    :ptype server: _ScriptedServer
    :return: the config the other process left live
    :rtype: StreamConfig
    """
    server.restart()
    elsewhere = build_kv_stream_config(
        bucket=f"{_NS}-ratelimits", ttl_seconds=300, history=1, storage_type=StorageType.MEMORY, direct=True
    )
    server.streams[_RATELIMITS] = elsewhere
    return elsewhere


@pytest.mark.asyncio
async def test_a_declaration_owning_expiry_removes_a_stale_bucket_wide_expiry() -> None:
    """the declaration itself: a live bucket's 300s ``max_age`` is reconciled away in place."""
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)
    server.streams[_RATELIMITS] = build_kv_stream_config(
        bucket=f"{_NS}-ratelimits", ttl_seconds=300, history=1, storage_type=StorageType.MEMORY, direct=True
    )

    await client.ensure_kv_bucket(name="ratelimits", ttl=None, history=1, direct=True, owns_bucket=True)

    assert server.streams[_RATELIMITS].max_age == 0
    assert len(server.updated) == 1
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_remembered_declaration_keeps_owning_the_bucket_across_a_reconnect() -> None:
    """a restoration declares the same shape the declaration did, ownership of the bucket included.

    Restoration creates and never updates -- except for a bucket whose declarer owns it, which it
    reconciles exactly as that declaration would have: otherwise a process that put the wiped bucket
    back first, with its own expiry, would leave every bind-only opener refused until the declarer
    restarted.
    """
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await client.ensure_kv_bucket(name="ratelimits", ttl=None, history=1, direct=True, owns_bucket=True)
    _recreated_elsewhere_with_an_expiry(server)

    await reconnected()
    await _until(lambda: server.streams[_RATELIMITS].max_age == 0)

    assert len(server.updated) == 1
    assert server.deleted == [], "an expiry is reconciled in place, never by a recreate"
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_remembered_owned_declaration_recreates_a_bucket_put_back_on_file() -> None:
    """storage cannot be changed in place, so the restoring owner recreates it on the declared memory.

    Only because the declaration was given ``drop_file_storage``, and the restoration remembers it.
    """
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await client.ensure_kv_bucket(
        name="ratelimits", ttl=None, history=1, direct=True, owns_bucket=True, drop_file_storage=True
    )
    declared = server.streams[_RATELIMITS]
    server.restart()
    server.streams[_RATELIMITS] = build_kv_stream_config(
        bucket=f"{_NS}-ratelimits", ttl_seconds=60, history=1, storage_type=StorageType.FILE, direct=True
    )

    await reconnected()
    await _until(lambda: server.streams.get(_RATELIMITS) == declared)

    assert server.deleted == [_RATELIMITS]
    assert server.streams[_RATELIMITS].storage == StorageType.MEMORY
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_remembered_owned_declaration_without_drop_leaves_a_file_bucket_and_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """without the second opt-in the restoring owner refuses the file bucket: once, at ERROR, untouched."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await client.ensure_kv_bucket(name="ratelimits", ttl=None, history=1, direct=True, owns_bucket=True)
    server.restart()
    on_file = build_kv_stream_config(
        bucket=f"{_NS}-ratelimits", ttl_seconds=60, history=1, storage_type=StorageType.FILE, direct=True
    )
    server.streams[_RATELIMITS] = on_file
    adds_before = len(server.added)

    with caplog.at_level(logging.INFO, logger="threetears.nats.client"):
        await reconnected()
        # the restoration finishes rather than retrying: a refusal is its final answer for this round
        await _until(lambda: any("is in place after the reconnect" in r.getMessage() for r in caplog.records))

    assert server.streams[_RATELIMITS] == on_file
    assert server.deleted == [] and server.updated == []
    assert len(server.added) == adds_before + 1, "a refusal no later round answers differently was retried"
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("drop_file_storage=True" in message for message in errors), errors
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_remembered_declaration_not_owning_the_bucket_leaves_another_expiry_as_it_is() -> None:
    """the default: restoration restores what a restart took and never fights over a live bucket."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await client.ensure_kv_bucket(name="ratelimits", ttl=None, history=1, direct=True)
    elsewhere = _recreated_elsewhere_with_an_expiry(server)
    adds_before = len(server.added)

    await reconnected()
    await _until(lambda: len(server.added) > adds_before)
    for _ in range(20):
        await asyncio.sleep(0)

    assert server.streams[_RATELIMITS] == elsewhere
    assert server.updated == []
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_later_declaration_without_ownership_gives_the_bucket_up() -> None:
    """the remembered declaration is the LATEST one: re-declaring without ownership withdraws it."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await client.ensure_kv_bucket(name="ratelimits", ttl=None, history=1, direct=True, owns_bucket=True)
    await client.ensure_kv_bucket(name="ratelimits", ttl=None, history=1, direct=True)
    elsewhere = _recreated_elsewhere_with_an_expiry(server)
    adds_before = len(server.added)

    await reconnected()
    await _until(lambda: len(server.added) > adds_before)
    for _ in range(20):
        await asyncio.sleep(0)

    assert server.streams[_RATELIMITS] == elsewhere
    assert server.updated == []
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_bind_only_declaration_cannot_own_expiry() -> None:
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)
    server.streams[_RATELIMITS] = build_kv_stream_config(
        bucket=f"{_NS}-ratelimits", ttl_seconds=300, history=1, storage_type=StorageType.MEMORY, direct=True
    )

    with pytest.raises(ValueError, match="owns_bucket"):
        await client.ensure_kv_bucket(name="ratelimits", create_if_missing=False, owns_bucket=True)

    assert server.updated == []
    await client.shutdown()


async def _ack(msg: Any) -> None:
    await msg.ack()


@pytest.mark.asyncio
@pytest.mark.expect_contained(
    TypeError,
    why="the scripted connection cannot carry a pull consumer's UNSUB, and stop contains that as it would a broken transport",
)
async def test_a_pull_durable_on_a_wiped_stream_is_created_again() -> None:
    """a durable lives on its stream: the restart that took the stream took the durable too."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await _declare_results_stream(client)
    consumer = await client.jetstream_pull_subscribe(
        subject=Subjects.audit_wildcard(), durable="persister", cb=_ack, max_deliver=3, stream=_RESULTS
    )

    server.restart()
    await reconnected()
    await _until(lambda: _RESULTS in server.streams)
    await consumer.fetch_and_process()

    assert (_RESULTS, "persister") in server.consumers
    assert server.pull_binds == ["persister", "persister"]
    await consumer.stop()
    await client.shutdown()


@pytest.mark.asyncio
@pytest.mark.expect_contained(
    TypeError,
    why="the scripted connection cannot carry a pull consumer's UNSUB, and stop contains that as it would a broken transport",
)
async def test_a_pull_durable_that_survived_is_not_rebound() -> None:
    """a reconnect over a network blip leaves the durable in place; rebinding it is churn."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await _declare_results_stream(client)
    consumer = await client.jetstream_pull_subscribe(
        subject=Subjects.audit_wildcard(), durable="persister", cb=_ack, max_deliver=3, stream=_RESULTS
    )
    adds_before = len(server.added)

    await reconnected()
    await _until(lambda: len(server.added) > adds_before)
    for _ in range(20):
        await asyncio.sleep(0)
    await consumer.fetch_and_process()

    assert server.pull_binds == ["persister"]
    await consumer.stop()
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_push_durable_on_a_wiped_stream_is_bound_again() -> None:
    """a push durable's subscription is replayed by nats-py, but nothing delivers to it until the
    durable exists again."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await _declare_results_stream(client)
    consumer = await client.jetstream_subscribe_durable(
        subject=Subjects.audit_wildcard(), durable="listener", cb=_ack, max_deliver=3, stream=_RESULTS
    )
    first = consumer.raw_subscription

    server.restart()
    await reconnected()
    await _until(lambda: server.push_binds == ["listener", "listener"])

    assert (_RESULTS, "listener") in server.consumers
    assert consumer.raw_subscription is not first
    first.unsubscribe.assert_awaited()
    await consumer.stop()
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_durable_whose_stream_is_not_back_yet_is_retried(caplog: pytest.LogCaptureFixture) -> None:
    """the stream may be another process's to declare; until it is back, the rebind fails and retries."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    server.streams["3tears-elsewhere"] = StreamConfig(name="3tears-elsewhere", subjects=[f"{_NS}.audit.>"])
    consumer = await client.jetstream_subscribe_durable(
        subject=Subjects.audit_wildcard(), durable="listener", cb=_ack, max_deliver=3, stream="3tears-elsewhere"
    )
    declared = server.streams["3tears-elsewhere"]

    server.restart()
    with caplog.at_level(logging.ERROR, logger="threetears.nats.client"):
        await reconnected()
        await _until(lambda: any(r.levelno == logging.ERROR for r in caplog.records))
        server.streams["3tears-elsewhere"] = declared  # its own declarer brings it back
        await _until(lambda: server.push_binds == ["listener", "listener"])

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("listener" in message for message in errors), errors
    await consumer.stop()
    await client.shutdown()


@pytest.mark.asyncio
async def test_shutdown_stops_a_restoration_still_retrying() -> None:
    """a restoration that cannot finish must not outlive its client."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await _declare_results_stream(client)

    server.restart()
    server.add_failures.extend(RuntimeError("nats: timeout") for _ in range(1000))
    await reconnected()
    await _until(lambda: len(server.add_failures) < 1000)

    await asyncio.wait_for(client.shutdown(), timeout=2.0)
    remaining = len(server.add_failures)
    await asyncio.sleep(1.0)

    assert len(server.add_failures) == remaining, "the restoration kept running after shutdown"


# ---------------------------------------------------------------------------------------------------
# a declared bucket that comes back empty is owed its declarer's refill
# ---------------------------------------------------------------------------------------------------

_CATALOG_STREAM = "KV_tool_catalog"


class _Refills:
    """records every refill the client runs, and can be told to fail or stop the next ones."""

    def __init__(self) -> None:
        self.buckets: list[Any] = []
        self.failures: list[BaseException] = []

    async def __call__(self, bucket: Any) -> None:
        self.buckets.append(bucket)
        if self.failures:
            raise self.failures.pop(0)


async def _settle() -> None:
    """let every background task the client started run as far as it can without a timer."""
    for _ in range(50):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_an_exact_name_declaration_is_not_prefixed_and_is_remembered_under_its_own_stream() -> None:
    """the registry's catalog bucket is ``tool_catalog`` in every deployed grant, never ``{ns}-tool_catalog``."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)

    bucket = await client.ensure_kv_bucket(name="tool_catalog", storage="file", prefix_namespace=False)
    prefixed = await client.ensure_kv_bucket(name="tool_catalog", storage="file")

    assert bucket.name == "tool_catalog"
    assert prefixed.name == f"{_NS}-tool_catalog"
    assert prefixed is not bucket, "the two names are two buckets, cached apart"
    assert await client.kv_bucket(name="tool_catalog") is prefixed, "an ordinary open still prefixes"
    assert server.streams[_CATALOG_STREAM].subjects == ["$KV.tool_catalog.>"]

    server.restart()
    await reconnected()
    await _until(lambda: _CATALOG_STREAM in server.streams and f"KV_{_NS}-tool_catalog" in server.streams)
    assert server.streams[_CATALOG_STREAM].storage == StorageType.FILE
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_restart_that_wiped_the_bucket_runs_the_refill_with_the_live_handle() -> None:
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    refills = _Refills()
    bucket = await client.ensure_kv_bucket(
        name="tool_catalog", storage="file", prefix_namespace=False, on_restored=refills
    )
    await _settle()
    assert refills.buckets == [], "the declaration itself owes no refill"

    server.restart()
    await reconnected()
    await _until(lambda: len(refills.buckets) == 1)

    assert refills.buckets == [bucket]
    assert _CATALOG_STREAM in server.streams
    await _settle()
    assert len(refills.buckets) == 1, "a refill that returned is not run again"
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_bucket_that_survived_the_reconnect_owes_no_refill() -> None:
    """a network blip, or a restart that kept its file storage: the create is the idempotent no-op."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    refills = _Refills()
    await client.ensure_kv_bucket(name="tool_catalog", storage="file", prefix_namespace=False, on_restored=refills)
    adds_before = len(server.added)

    await reconnected()
    await _until(lambda: len(server.added) > adds_before)
    await _settle()

    assert refills.buckets == []
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_refill_that_raises_is_logged_at_error_naming_the_bucket_and_retried(
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    refills = _Refills()
    refills.failures.append(RuntimeError("nats: connection closed"))
    await client.ensure_kv_bucket(name="tool_catalog", storage="file", prefix_namespace=False, on_restored=refills)

    server.restart()
    with caplog.at_level(logging.ERROR, logger="threetears.nats.client"):
        await reconnected()
        await _until(lambda: len(refills.buckets) == 2)

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("tool_catalog" in message and "nats: connection closed" in message for message in errors), errors
    await _settle()
    assert len(refills.buckets) == 2, "the refill that returned settled the debt"
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_round_cancelled_after_its_create_landed_leaves_the_refill_owed() -> None:
    """the create reached the server, the round was replaced before it heard back: the debt survives.

    The next round finds the stream live -- it cannot tell it was this client that created it -- so
    only a debt recorded before the create can still be paid.
    """
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    refills = _Refills()
    await client.ensure_kv_bucket(name="tool_catalog", storage="file", prefix_namespace=False, on_restored=refills)

    server.restart()
    server.unacknowledged_add = asyncio.Event()
    await reconnected()
    await _until(lambda: _CATALOG_STREAM in server.streams)
    await _settle()
    assert refills.buckets == [], "the round has not finished its streams yet"

    server.unacknowledged_add = None
    await reconnected()  # a second reconnect replaces, and so cancels, the round still waiting

    await _until(lambda: len(refills.buckets) == 1)
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_refill_cancelled_mid_way_stays_owed_and_the_next_round_takes_it_up() -> None:
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    refills = _Refills()
    refills.failures.append(asyncio.CancelledError())
    await client.ensure_kv_bucket(name="tool_catalog", storage="file", prefix_namespace=False, on_restored=refills)

    server.restart()
    await reconnected()
    await _until(lambda: len(refills.buckets) == 1)
    await _settle()
    assert len(refills.buckets) == 1, "a cancelled refill ends its task; nothing re-runs it on a timer"

    await reconnected()  # the stream survived this one; the debt alone is what makes the round refill

    await _until(lambda: len(refills.buckets) == 2)
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_redeclaration_without_a_refill_gives_it_up() -> None:
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    refills = _Refills()
    await client.ensure_kv_bucket(name="tool_catalog", storage="file", prefix_namespace=False, on_restored=refills)
    await client.ensure_kv_bucket(name="tool_catalog", storage="file", prefix_namespace=False)

    server.restart()
    await reconnected()
    await _until(lambda: _CATALOG_STREAM in server.streams)
    await _settle()

    assert refills.buckets == []
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_bind_only_declaration_cannot_take_a_refill() -> None:
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)

    with pytest.raises(ValueError, match="on_restored needs create_if_missing=True"):
        await client.ensure_kv_bucket(
            name="tool_catalog", prefix_namespace=False, create_if_missing=False, on_restored=_Refills()
        )

    assert server.added == []
    await client.shutdown()


@pytest.mark.asyncio
async def test_an_owner_whose_restoration_recreated_the_bucket_owes_the_refill() -> None:
    """an owner's storage reconcile deletes the stream and creates it again: empty, so owed."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    refills = _Refills()
    await client.ensure_kv_bucket(
        name="ratelimits", history=1, direct=True, owns_bucket=True, drop_file_storage=True, on_restored=refills
    )
    server.restart()
    server.streams[_RATELIMITS] = build_kv_stream_config(
        bucket=f"{_NS}-ratelimits", ttl_seconds=0, history=1, storage_type=StorageType.FILE, direct=True
    )

    await reconnected()
    await _until(lambda: len(refills.buckets) == 1)

    assert server.deleted == [_RATELIMITS]
    await client.shutdown()


_POINTERS = f"KV_{_NS}-pointers"


@pytest.mark.asyncio
async def test_an_owner_declaring_replicas_moves_its_live_bucket_onto_them_in_place() -> None:
    """a bucket created on one server is moved onto three by an update, never by a delete.

    The hub's tool-pod pointer buckets were created on one server, and a server restart then lost a
    pod's pointers while its Object Store, replicated, kept the chunks they named. JetStream updates
    a live stream's replicas with its entries kept, so the owner's declaration does exactly that.
    """
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)
    server.streams[_POINTERS] = build_kv_stream_config(
        bucket=f"{_NS}-pointers", ttl_seconds=0, history=1, storage_type=StorageType.MEMORY, direct=True
    )

    await client.ensure_kv_bucket(name="pointers", ttl=None, history=1, direct=True, owns_bucket=True, replicas=3)

    assert server.streams[_POINTERS].num_replicas == 3
    assert len(server.updated) == 1
    assert server.deleted == [], "replicas are reconciled in place, never by a recreate"
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_replicated_declaration_is_put_back_replicated_after_a_restart() -> None:
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    await client.ensure_kv_bucket(name="pointers", ttl=None, history=1, direct=True, owns_bucket=True, replicas=3)

    server.restart()
    await reconnected()
    await _until(lambda: _POINTERS in server.streams)

    assert server.streams[_POINTERS].num_replicas == 3
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_declaration_asking_no_replicas_leaves_a_live_buckets_placement_alone() -> None:
    """``replicas=None`` is no request: every existing declarer keeps exactly today's behaviour."""
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)
    server.streams[_POINTERS] = dataclasses.replace(
        build_kv_stream_config(
            bucket=f"{_NS}-pointers", ttl_seconds=0, history=1, storage_type=StorageType.MEMORY, direct=True
        ),
        num_replicas=3,
    )

    await client.ensure_kv_bucket(name="pointers", ttl=None, history=1, direct=True, owns_bucket=True)

    assert server.updated == []
    assert server.streams[_POINTERS].num_replicas == 3
    await client.shutdown()


# ----------------------------------------------------------------------
# replicas are only ever raised (cobalt prod, 2026-11-02: 56 of 58 streams found on one server). an update sends every
# field and an unsent replica count is the server's one, so a declarer that restarted without asking for replicas
# moved a stream an operator had raised to three back onto one
# ----------------------------------------------------------------------


def _live_results_stream(replicas: int) -> StreamConfig:
    """the results stream as it is live on the server, on ``replicas`` servers."""
    return StreamConfig(
        name=_RESULTS,
        subjects=[f"{_NS}.tools.result.>", f"{_NS}.tools.reply.>"],
        storage=StorageType.MEMORY,
        max_age=900.0,
        max_msgs_per_subject=1,
        num_replicas=replicas,
    )


@pytest.mark.asyncio
async def test_a_stream_raised_to_three_stays_on_three_when_its_declarer_starts_without_replicas() -> None:
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    server.streams[_RESULTS] = _live_results_stream(3)

    await _declare_results_stream(client)

    assert server.streams[_RESULTS].num_replicas == 3, "the declaration moved the stream onto fewer servers"
    # and the declaration remembered for a restoration carries the live count
    server.restart()
    await reconnected()
    await _until(lambda: _RESULTS in server.streams)
    assert server.streams[_RESULTS].num_replicas == 3
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_stream_declared_on_fewer_replicas_than_it_is_live_on_keeps_its_live_count() -> None:
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)
    server.streams[_RESULTS] = _live_results_stream(3)

    await client.ensure_jetstream_stream(
        name="tools-results",
        subjects=[f"{_NS}.tools.result.>", f"{_NS}.tools.reply.>"],
        max_age_seconds=600.0,
        max_msgs_per_subject=1,
        replicas=1,
    )

    assert server.streams[_RESULTS].num_replicas == 3
    assert server.streams[_RESULTS].max_age == 600.0, "the rest of the declaration was not applied"
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_stream_declared_with_replicas_is_created_on_them_and_raises_a_live_one() -> None:
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)

    await client.ensure_jetstream_stream(name="audit", subjects=[f"{_NS}.audit.>"], replicas=3)
    server.streams[_RESULTS] = _live_results_stream(1)
    await client.ensure_jetstream_stream(
        name="tools-results",
        subjects=[f"{_NS}.tools.result.>", f"{_NS}.tools.reply.>"],
        max_age_seconds=900.0,
        max_msgs_per_subject=1,
        replicas=3,
    )

    assert server.streams[f"{_NS}-audit"].num_replicas == 3
    assert server.streams[_RESULTS].num_replicas == 3
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_new_stream_declared_without_replicas_is_created_on_one_server() -> None:
    """a local single-node NATS: a declaration asking for none creates the stream on one, as before."""
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)

    await _declare_results_stream(client)

    assert (server.streams[_RESULTS].num_replicas or 1) == 1
    assert server.updated == []
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_stream_needs_at_least_one_replica() -> None:
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)
    with pytest.raises(ValueError, match="at least one replica"):
        await client.ensure_jetstream_stream(name="audit", subjects=[f"{_NS}.audit.>"], replicas=0)
    await client.shutdown()


@pytest.mark.asyncio
async def test_an_owner_declaring_fewer_replicas_than_its_bucket_is_live_on_leaves_it_on_them() -> None:
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)
    server.streams[_POINTERS] = dataclasses.replace(
        build_kv_stream_config(
            bucket=f"{_NS}-pointers", ttl_seconds=0, history=1, storage_type=StorageType.MEMORY, direct=True
        ),
        num_replicas=3,
    )

    await client.ensure_kv_bucket(name="pointers", ttl=None, history=1, direct=True, owns_bucket=True, replicas=1)

    assert server.updated == []
    assert server.streams[_POINTERS].num_replicas == 3
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_kv_bucket_opened_with_replicas_is_created_on_them() -> None:
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)

    await client.kv_bucket(name="pointers", ttl=None, history=1, direct=True, replicas=3)

    assert server.streams[_POINTERS].num_replicas == 3
    with pytest.raises(ValueError, match="at least one replica"):
        await client.kv_bucket(name="other", replicas=0)
    await client.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("replicas", [None, 1])
async def test_an_object_store_on_three_servers_stays_on_them_when_declared_for_fewer(replicas: int | None) -> None:
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)
    await client.ensure_object_store(name="objects", max_bytes=128 * 1024 * 1024, replicas=3)
    stream = f"OBJ_{_NS}-objects"

    await client.ensure_object_store(name="objects", max_bytes=256 * 1024 * 1024, replicas=replicas)

    assert server.streams[stream].num_replicas == 3
    assert server.streams[stream].max_bytes == 256 * 1024 * 1024
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_kv_bucket_needs_at_least_one_replica() -> None:
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)
    with pytest.raises(ValueError, match="at least one replica"):
        await client.ensure_kv_bucket(name="pointers", owns_bucket=True, replicas=0)
    await client.shutdown()


@pytest.mark.asyncio
async def test_an_object_store_live_with_another_bound_and_replicas_is_updated_in_place_and_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """a deployment that raises a pod store's bound and replicas reaches the live bucket at its next declare."""
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)
    await client.ensure_object_store(name="objects", max_bytes=128 * 1024 * 1024, replicas=1)
    stream = f"OBJ_{_NS}-objects"
    assert server.streams[stream].num_replicas == 1

    with caplog.at_level(logging.INFO, logger="threetears.nats.client"):
        await client.ensure_object_store(name="objects", max_bytes=1024 * 1024 * 1024, replicas=3)

    assert server.streams[stream].max_bytes == 1024 * 1024 * 1024
    assert server.streams[stream].num_replicas == 3
    assert server.deleted == [], "an object store's bound and replicas change in place, its objects kept"
    reconciled = [
        r for r in caplog.records if r.getMessage() == "object store reconciled in place to its declared shape"
    ]
    assert reconciled, "the in-place reconcile went unlogged"
    logged = reconciled[0].extra_data  # type: ignore[attr-defined]
    assert logged["max_bytes"] == {"was": 128 * 1024 * 1024, "now": 1024 * 1024 * 1024}
    assert logged["replicas"] == {"was": 1, "now": 3}
    await client.shutdown()


# ----------------------------------------------------------------------
# NATS is memory only (2026-11-15). a declaration moved to memory meets streams still live on file
# storage until an operator migrates them; JetStream refuses to change a live stream's storage, so
# an update would take the declarer down at every start
# ----------------------------------------------------------------------


def _live_audit_on_file() -> StreamConfig:
    """the audit stream as it is live before its migration: file storage, no bounds, three servers."""
    return StreamConfig(name=f"{_NS}-audit", subjects=[f"{_NS}.audit.>"], storage=StorageType.FILE, num_replicas=3)


@pytest.mark.asyncio
async def test_a_stream_live_on_file_declared_on_memory_is_left_as_it_is() -> None:
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)
    server.streams[f"{_NS}-audit"] = _live_audit_on_file()

    await client.ensure_jetstream_stream(
        name="audit",
        subjects=[f"{_NS}.audit.>"],
        storage="memory",
        max_age_seconds=604800.0,
        max_bytes=1024,
        replicas=3,
    )

    assert server.updated == [], "the declaration tried to change the live stream"
    live = server.streams[f"{_NS}-audit"]
    assert live.storage == StorageType.FILE
    # its bounds are not applied either: they would discard a file stream's history before its migration
    assert (live.max_age, live.max_bytes) == (None, None)
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_stream_left_on_file_comes_back_on_memory_after_a_restart_lost_it() -> None:
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    server.streams[f"{_NS}-audit"] = _live_audit_on_file()
    await client.ensure_jetstream_stream(
        name="audit",
        subjects=[f"{_NS}.audit.>"],
        storage="memory",
        max_age_seconds=604800.0,
        max_bytes=1024,
        replicas=3,
    )

    server.restart()
    await reconnected()
    await _until(lambda: f"{_NS}-audit" in server.streams)

    back = server.streams[f"{_NS}-audit"]
    assert (back.storage, back.max_age, back.max_bytes, back.num_replicas) == (StorageType.MEMORY, 604800.0, 1024, 3)
    await client.shutdown()


@pytest.mark.asyncio
async def test_a_stream_on_its_declared_storage_takes_its_declared_bound() -> None:
    server = _ScriptedServer()
    client, _reconnected = await _connected(server)
    server.streams[f"{_NS}-audit"] = dataclasses.replace(_live_audit_on_file(), storage=StorageType.MEMORY)

    await client.ensure_jetstream_stream(
        name="audit",
        subjects=[f"{_NS}.audit.>"],
        storage="memory",
        max_age_seconds=604800.0,
        max_bytes=1024,
        replicas=3,
    )

    live = server.streams[f"{_NS}-audit"]
    assert (live.storage, live.max_age, live.max_bytes) == (StorageType.MEMORY, 604800.0, 1024)
    await client.shutdown()


# parity-exempt: the deliver inbox of a key watch's consumer on a connection that delivers nothing; the watch calls next_msg and unsubscribe
class _SilentInbox:
    async def next_msg(self, timeout: float) -> Any:
        await asyncio.sleep(timeout)
        raise TimeoutError

    async def unsubscribe(self) -> None:
        return None


@pytest.mark.asyncio
async def test_a_reconnect_replaces_every_key_watchs_consumer() -> None:
    """a key watch's consumer acknowledges nothing, so a push lost while the connection was down is never sent again;
    the client's reconnect hook is what tells the watch to replace its consumer and catch up."""
    server = _ScriptedServer()
    client, reconnected = await _connected(server)
    # the harness's connection is a MagicMock; given an inbox and a subscription that delivers nothing
    raw: Any = client.raw
    raw.new_inbox = MagicMock(return_value="_INBOX.watch")
    subscribe = AsyncMock(return_value=_SilentInbox())
    raw.subscribe = subscribe
    bucket = await client.kv_bucket(name="leases", history=1)

    async def _watch() -> None:
        async for _update in bucket.watch_key(key="claim.cut-1", heartbeat=timedelta(seconds=30)):
            pass

    watching = asyncio.create_task(_watch())
    try:
        await _until(lambda: subscribe.await_count == 1)
        assert any(stream == f"KV_{_NS}-leases" for stream, _name in server.consumers), "no consumer on the bucket"
        await reconnected()
        # a heartbeat far longer than the settle budget: only the reconnect can have replaced the consumer
        await _until(lambda: subscribe.await_count == 2)
    finally:
        await cancel_and_wait(watching)
        await client.shutdown()
