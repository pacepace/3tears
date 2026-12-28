"""a pod that rolls onto a delegation key: which of its replicas may take a call without the agent's token.

every replica of a Deployment shares its pod id and queue group, so the registry chooses a POD and the broker chooses
the replica. while an old replica is still alive, a call that carries the delegation alone can land on it, and it
refuses what it cannot verify. so the agent's own tokens may be left out only when every replica alive declares.

real here: two :class:`ToolServer` under one pod id, their registrations, the :class:`RegistrationHandler` and catalog
they land in, the :class:`CallProxy` and the caller's client. stood in for: the broker (bytes handed over in process),
the hub's verifier (one known token) and the clock.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid7

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from freezegun import freeze_time
from freezegun.api import FrozenDateTimeFactory
from pydantic import SecretStr
from threetears.agent.tools.base_tool import MCPToolDefinition
from threetears.agent.tools.server import ToolServer
from threetears.core.security import (
    DelegatedTokenSigner,
    IdentityClaims,
    ProxyAssertionSigner,
    RegistrationKey,
    build_jwks,
    generate_signing_keypair,
    jwk_thumbprint,
    sign_identity_token,
)
from threetears.core.testing.replay_guard import FakeReplayGuard
from threetears.nats import IncomingMessage, Subject, set_default_namespace

from threetears.registry.auth import AllowAllAuthorizer, AllowAllLimitGuard, ToolPodAuth
from threetears.registry.catalog import ToolCatalog
from threetears.registry.client import ToolCallClient
from threetears.registry.config import get_definition_ttl
from threetears.registry.proxy import CallProxy
from threetears.registry.registration import RegistrationHandler

from .test_tool_pod_reaches_a_tool_server import _CallerNats, _PodNats, _ProxyNats, _ScopeRecordingTool, _Signer

_NS = "test"
_POD = "rolling-pod"
_TOOL = "probe.echo"
_VERSION = "1.0"
_BEAT_SECONDS = 15.0


@pytest.fixture(autouse=True)
def _bind_namespace() -> None:
    set_default_namespace(_NS)


@pytest.fixture
def clock() -> Iterator[FrozenDateTimeFactory]:
    """a clock the test moves; started and stopped off the loop, and on a whole second as a proof's ``iat`` is."""
    with freeze_time(datetime.now(UTC).replace(microsecond=0), real_asyncio=True) as frozen:
        assert isinstance(frozen, FrozenDateTimeFactory)
        yield frozen


class _HubVerifier:
    """a ``ToolPodAuthenticator`` that knows one pod's token and the key the pod's row holds."""

    def __init__(self, holder_jkt: str) -> None:
        self._auth = ToolPodAuth(
            pod_entity_id=_POD, name=_POD, owned_namespaces=["probe"], platform_shared=False, holder_jkt=holder_jkt
        )

    async def verify_pod(self, token: str) -> ToolPodAuth | None:
        return self._auth if token == "pod-token" else None

    async def verify_agent(self, token: str) -> UUID | None:
        del token
        return None

    async def provider_nodes(self) -> tuple[str, ...]:
        return ("tools.probe",)


class _QuickTool(_ScopeRecordingTool):
    """short enough to be answered on the inbox: how a long call's result travels is not what is asked here."""

    def mcp_schema(self) -> MCPToolDefinition:
        return MCPToolDefinition(
            name=_TOOL, version=_VERSION, description="echo", input_schema={"type": "object"}, timeout_seconds=5.0
        )


# parity-exempt: subset stand-in for NatsClient: a registry's own connection, on which every probe is answered
class _RegistryNats:
    async def subscribe(self, **_kwargs: Any) -> Any:
        return object()

    async def publish_reply(self, *, reply_subject: str, message: Any) -> None:
        del reply_subject, message

    async def request(self, *, subject: Subject, message: Any, response_type: Any, timeout: Any) -> Any:
        del message, timeout
        return response_type(pod_id=subject.path.rsplit(".", 1)[-1], ready=True)


# parity-exempt: subset stand-in for NatsClient: a pod's registrations handed to every registry, as the broker does
class _Bus(_PodNats):
    def __init__(self, registries: list[_Registry]) -> None:
        super().__init__()
        self._registries = registries

    async def publish(self, *, subject: Subject, message: Any) -> None:
        for registry in self._registries:
            await registry.handler.handle_registration(
                IncomingMessage(
                    data=message.model_dump_json().encode("utf-8"), reply_subject=None, subject=subject.path
                )
            )
            # the heartbeat beside it: a copy the registry loaded is routable from here on
            registry.catalog.mark_pod_endpoints_available(_POD)


class _Registry:
    """one registry: its own catalog, what it hears, and its proxy."""

    def __init__(self, world: _World) -> None:
        self.catalog = ToolCatalog()
        self.handler = RegistrationHandler(self.catalog, namespace=_NS, authenticator=world.verifier)
        self.proxy = CallProxy(
            self.catalog,
            AllowAllAuthorizer(),
            FakeReplayGuard(),
            limit_guard=AllowAllLimitGuard(),
            namespace=_NS,
            jwks_provider=lambda: world.jwks,
            proxy_signer=world.proxy_signer,
            delegated_signer=world.delegated_signer,
        )


class _Replica:
    """one replica of the pod; ``new`` holds the registration key and so declares that it proves a delegation."""

    def __init__(self, world: _World, *, new: bool) -> None:
        self.bus = _Bus(world.registries)
        self.tool = _QuickTool()
        self.server = ToolServer(
            nats_client=self.bus,  # type: ignore[arg-type]
            pod_id=_POD,
            namespace=_NS,
            auth_token=lambda: "pod-token",
            jwks_provider=lambda: world.jwks,
            assertion_replay_guard=FakeReplayGuard(),
            registration_key=(lambda: RegistrationKey(world.pod_key)) if new else None,
        )
        self.server.register(self.tool)

    async def beat(self) -> None:
        """what a replica sends beside every heartbeat: its registration, unasked."""
        await self.server.publish_registration()


class _World:
    """the keys everyone shares, and the registries that hear every pod."""

    def __init__(self) -> None:
        self.hub_key, hub_public = generate_signing_keypair()
        self.pod_key = Ed25519PrivateKey.generate()
        self.verifier = _HubVerifier(jwk_thumbprint(self.pod_key.public_key()))
        seed = base64.urlsafe_b64encode(Ed25519PrivateKey.generate().private_bytes_raw()).decode("ascii")
        self.proxy_signer = ProxyAssertionSigner.from_secret(SecretStr(seed))
        registry_key = Ed25519PrivateKey.generate()
        self.delegated_signer = DelegatedTokenSigner(
            signing_key=registry_key, kid=jwk_thumbprint(registry_key.public_key())
        )
        self.jwks = {
            "keys": [
                *build_jwks({"kid-1": hub_public})["keys"],
                *self.proxy_signer.public_jwks()["keys"],
                *build_jwks({self.delegated_signer.kid: registry_key.public_key()})["keys"],
            ]
        }
        self.agent, self.customer, self.agent_key = uuid7(), uuid7(), Ed25519PrivateKey.generate()
        self.conversation = uuid7()
        self.registries: list[_Registry] = []

    async def registry(self) -> _Registry:
        """start one more registry, which hears every registration from here on."""
        started = _Registry(self)
        await started.handler.start(_RegistryNats())  # type: ignore[arg-type]
        self.registries.append(started)
        return started

    def _token(self, *, person: UUID | None) -> str:
        """the agent's own token, or (with a person) the hub's word on whom the agent speaks for."""
        now = int(datetime.now(UTC).timestamp())
        return sign_identity_token(
            IdentityClaims(
                sub=str(self.agent),
                customer_id=str(self.customer),
                user_id=str(person) if person is not None else None,
                sid="sid-1",
                pod_id="agent-pod",
                iss="hub",
                iat=now,
                exp=now + 600,
                cnf=jwk_thumbprint(self.agent_key.public_key()) if person is None else None,
                conversation_id=str(self.conversation) if person is not None else None,
            ),
            signing_key=self.hub_key,
            kid="kid-1",
        )

    async def call(self, registry: _Registry, replica: _Replica, person: UUID) -> tuple[bool, Any]:
        """``person``'s call through ``registry`` that the broker hands to ``replica``.

        :return: whether the agent's own tokens went along, and the context the tool ran under
        :rtype: tuple[bool, Any]
        """
        assertion = self._token(person=person)

        class _ForAPerson(_CallerNats):
            async def request(self, *, subject: Subject, message: Any, response_type: Any, timeout: Any) -> Any:
                context = message.context.model_copy(update={"user_identity_token": assertion})
                return await super().request(
                    subject=subject,
                    message=message.model_copy(update={"context": context}),
                    response_type=response_type,
                    timeout=timeout,
                )

        hop = _ProxyNats(replica.server, replica.bus)
        await registry.proxy.start(hop)  # type: ignore[arg-type]
        token = self._token(person=None)
        client = ToolCallClient(
            _ForAPerson(registry.proxy, hop, conversation_id=self.conversation),
            principal_id=self.agent,
            identity_token=lambda: token,
            pop_signer=_Signer(self.agent_key),
        )
        await client.call(_TOOL, _VERSION, {"text": "hi"})
        sent = hop.forwarded[0].context
        assert sent is not None
        assert sent.delegated_token, "a pod whose key is known always gets the delegation"
        assert (sent.identity_token is None) is (sent.user_identity_token is None)
        return sent.identity_token is not None, replica.tool.contexts[-1]


# parity-exempt: subset stand-in for a KV bucket that holds one catalog row
class _OneRow:
    def __init__(self, row: dict[str, Any]) -> None:
        self._raw = json.dumps(row).encode("utf-8")

    async def list_keys(self) -> list[str]:
        return ["row"]

    async def get(self, *, key: str) -> bytes:
        del key
        return self._raw

    async def put(self, *, key: str, value: bytes) -> None:
        del key, value


async def _beats(clock: FrozenDateTimeFactory, *replicas: _Replica, seconds: float) -> None:
    """let ``seconds`` pass while ``replicas`` beat, in the order given."""
    passed = 0.0
    while passed < seconds:
        clock.tick(_BEAT_SECONDS)
        passed += _BEAT_SECONDS
        for replica in replicas:
            await replica.beat()


def _window() -> float:
    """how long a copy counts as alive without being heard, and one beat more."""
    return get_definition_ttl() + _BEAT_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize("new_last", [True, False], ids=["new-replica-heard-last", "old-replica-heard-last"])
async def test_while_an_old_replica_lives_either_replica_runs_the_call(
    clock: FrozenDateTimeFactory, new_last: bool
) -> None:
    world = _World()
    registry = await world.registry()
    old, new = _Replica(world, new=False), _Replica(world, new=True)
    await _beats(clock, old, seconds=_window())
    await _beats(clock, *((old, new) if new_last else (new, old)), seconds=_window())

    for person in (uuid7(), uuid7()):
        for replica in (old, new):
            with_tokens, ran_as = await world.call(registry, replica, person)
            assert with_tokens, "an old replica cannot verify a delegation alone"
            assert (ran_as.agent_id, ran_as.customer_id, ran_as.user_id) == (world.agent, world.customer, person)


@pytest.mark.asyncio
async def test_when_every_replica_declares_the_delegation_goes_alone(clock: FrozenDateTimeFactory) -> None:
    world = _World()
    registry = await world.registry()
    replicas = [_Replica(world, new=True), _Replica(world, new=True)]
    await _beats(clock, *replicas, seconds=_BEAT_SECONDS)
    assert (await world.call(registry, replicas[0], uuid7()))[0], "one beat in, not every replica was heard"
    await _beats(clock, *replicas, seconds=_window())

    for person in (uuid7(), uuid7()):
        for replica in replicas:
            with_tokens, ran_as = await world.call(registry, replica, person)
            assert not with_tokens
            assert (ran_as.agent_id, ran_as.customer_id, ran_as.user_id) == (world.agent, world.customer, person)


@pytest.mark.asyncio
async def test_an_old_replica_that_dies_without_a_word_stops_counting_after_the_window(
    clock: FrozenDateTimeFactory,
) -> None:
    world = _World()
    registry = await world.registry()
    old, new = _Replica(world, new=False), _Replica(world, new=True)
    await _beats(clock, old, new, seconds=_window())

    await _beats(clock, new, seconds=_BEAT_SECONDS)
    assert (await world.call(registry, new, uuid7()))[0], "silent for one beat is not gone"

    await _beats(clock, new, seconds=_window())
    assert not (await world.call(registry, new, uuid7()))[0]


@pytest.mark.asyncio
async def test_a_second_registry_started_mid_roll_does_not_take_the_first_replica_it_hears_for_all(
    clock: FrozenDateTimeFactory,
) -> None:
    world = _World()
    first = await world.registry()
    old, new = _Replica(world, new=False), _Replica(world, new=True)
    await _beats(clock, old, new, seconds=_window())

    second = await world.registry()
    await new.beat()
    for registry in (first, second):
        for replica in (old, new):
            assert (await world.call(registry, replica, uuid7()))[0]

    await _beats(clock, new, seconds=_window())
    for registry in (first, second):
        assert not (await world.call(registry, new, uuid7()))[0]


@pytest.mark.asyncio
async def test_a_registry_that_loads_its_catalog_mid_roll_waits_to_hear_every_replica(
    clock: FrozenDateTimeFactory,
) -> None:
    """a stored row says what was true when it was written, not which replicas are alive now."""
    world = _World()
    before = await world.registry()
    old, new = _Replica(world, new=False), _Replica(world, new=True)
    await _beats(clock, old, new, seconds=_window())
    stored = before.catalog.get(f"{_TOOL}@{_VERSION}")
    assert stored is not None

    after = await world.registry()
    await after.catalog.load_from_kv(_OneRow(stored.to_dict()))  # type: ignore[arg-type]
    await new.beat()

    assert (await world.call(after, old, uuid7()))[0]
