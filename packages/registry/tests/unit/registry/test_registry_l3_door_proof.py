"""every L3 read a registry process makes proves its token at the hub's ``l3`` door.

A token alone may have been lifted, so the door serves a request only with a proof of possession signed with the
key the token names (its ``cnf``). The registry's rbac stack reads through a backend of its own, and so does each
host factory that reads L3; all of them are built from the one identity the server hands over, by
:func:`~threetears.registry.rbac_stack.registry_l3_backend`. Each is asked here for a real request, which the
door's own verifier then judges.
"""

from __future__ import annotations

import json
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from threetears.core.security import (
    DOOR_PROOF_FIELD,
    PopKey,
    build_jwks,
    generate_signing_keypair,
    jwk_thumbprint,
    sign_identity_token,
    verify_door_request,
)

from threetears.core.backends.sql import SqlL3Backend
from threetears.core.security.identity_token import IdentityClaims
from threetears.core.testing.kv import FakeNatsClient
from threetears.registry.auth import AllowAllAuthorizer, RegistryIdentity
from threetears.registry.l1_cache import create_registry_l1_backend
from threetears.registry.rbac_stack import build_registry_rbac_stack, registry_l3_backend
from threetears.registry.server import RegistryServer

from .identity_double import HostIdentity

_HUB, _HUB_PUB = generate_signing_keypair()
_JWKS = build_jwks({"hub-1": _HUB_PUB})
_REGISTRY_KEY, _REGISTRY_PUB = generate_signing_keypair()


def _token() -> str:
    """a hub-minted identity token whose ``cnf`` binds the registry's key."""
    now = int(time.time())
    return sign_identity_token(
        IdentityClaims(
            sub="registry",
            customer_id="cust-1",
            sid="sid-1",
            pod_id="registry-pod",
            iss="hub",
            iat=now,
            exp=now + 600,
            cnf=jwk_thumbprint(_REGISTRY_PUB),
        ),
        signing_key=_HUB,
        kid="hub-1",
    )


def _nats_client() -> MagicMock:
    """a client whose L3 requests are recorded and answered with no rows."""
    nc = MagicMock()
    nc.raw = MagicMock()
    nc.subscribe_typed = AsyncMock(side_effect=lambda **_kw: MagicMock())
    nc.unsubscribe = AsyncMock()
    fake = FakeNatsClient()
    nc.kv_bucket = fake.kv_bucket
    nc.request_raw = AsyncMock(return_value=json.dumps({"success": True, "rows": []}).encode())
    return nc


def _host() -> HostIdentity:
    """the identity a host hands over: a token it minted, and the key that token names."""
    return HostIdentity(token=_token(), key=PopKey(_REGISTRY_KEY))


@pytest.mark.asyncio
async def test_the_rbac_pool_proves_its_token_at_the_l3_door() -> None:
    nc = _nats_client()
    stack = build_registry_rbac_stack(
        nats_client=nc, subject_namespace="3tears", l1_backend=create_registry_l1_backend(), identity=_host()
    )
    pool = stack.registry.get_l3_pool("namespaces")
    assert isinstance(pool, SqlL3Backend)  # the registry wraps the proxy pool as its SQL store
    await pool.fetch("SELECT 1")
    _proven(nc)


@pytest.mark.asyncio
async def test_a_hosts_factory_handed_the_identity_proves_its_reads_the_same_way() -> None:
    """what a host's pod authenticator and spend guard do: build their pool from what the server hands them."""
    nc = _nats_client()

    async def factory(client: Any, identity: RegistryIdentity | None) -> None:
        await registry_l3_backend(client, subject_namespace="3tears", identity=identity).fetch("SELECT 1")

    server = RegistryServer(
        namespace="testns",
        authorizer=AllowAllAuthorizer(),
        identity_factory=AsyncMock(return_value=_host()),
        pod_authenticator_factory=factory,
        limit_guard_factory=factory,
    )
    await server.apply_identity_factory(nc)
    await server.apply_pod_authenticator_factory(nc)
    _proven(nc)
    nc.request_raw.reset_mock()
    await server.apply_limit_guard_factory(nc)
    _proven(nc)


def _proven(nc: MagicMock) -> None:
    """the last request on ``nc`` carries a proof the ``l3`` door verifies, for the operation it asked."""
    sent = json.loads(nc.request_raw.await_args_list[-1].kwargs["payload"])
    assert DOOR_PROOF_FIELD in sent
    caller = verify_door_request(sent, jwks=_JWKS, hub_issuer="hub", door="l3", op="query")
    assert caller.agent_id == "registry"
