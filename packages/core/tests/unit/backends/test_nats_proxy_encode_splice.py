"""a proven L3 request's wire bytes are exactly what encoding the whole presented body gave, the proof spliced on.

``encode_request`` used to encode a request, parse it back, present it and encode the presented body
again. It now appends the proof to the first encoding instead of encoding the body a second time. These
pin the bytes: for every body here, the new path answers what the old one did, byte for byte.
"""

from __future__ import annotations

import hashlib
import json
import random
import secrets
import string
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from threetears.core.backends.nats_proxy import NatsProxyL3Backend
from threetears.core.backends.schema_sql import json_default, transport_param
from threetears.core.security import (
    DOOR_PROOF_FIELD,
    DoorCredential,
    PopKey,
    jwk_thumbprint,
    sign_identity_token,
    verify_door_request,
    build_jwks,
)
from threetears.core.security.identity_token import IdentityClaims


def _key(seed: str) -> Ed25519PrivateKey:
    """an Ed25519 key from a fixed seed, so the module draws no randomness when it loads.

    :param seed: the key's name
    :ptype seed: str
    :return: the key
    :rtype: Ed25519PrivateKey
    """
    return Ed25519PrivateKey.from_private_bytes(hashlib.sha256(seed.encode()).digest())


_HUB = _key("hub-1")
_HUB_PUB = _HUB.public_key()
_JWKS = build_jwks({"hub-1": _HUB_PUB})
_AGENT = _key("agent-1")
_AGENT_PUB = _AGENT.public_key()
#: 2026-01-01T00:00:00Z: the bodies' token is never verified, so its times need not be the clock's
_NOW = 1_767_225_600
_NONCE = "fixed-nonce-for-byte-comparison"


def _token(now: int) -> str:
    return sign_identity_token(
        IdentityClaims(
            sub="agent-1",
            customer_id="cust-1",
            sid="sid-1",
            pod_id="pod-a",
            iss="hub",
            iat=now,
            exp=now + 600,
            cnf=jwk_thumbprint(_AGENT_PUB),
        ),
        signing_key=_HUB,
        kid="hub-1",
    )


#: the bodies' token; a byte comparison never verifies it, so its times may pass while the suite runs
_TOKEN = _token(_NOW)


def _backend(token: str = _TOKEN) -> NatsProxyL3Backend:
    return NatsProxyL3Backend(
        nats_client=MagicMock(),
        namespace_prefix="test",
        agent_id="agent-1",
        identity_token=lambda: token,
        pop_key=lambda: PopKey(_AGENT),
    )


def _before(payload: dict[str, Any], op: str) -> bytes:
    """what ``encode_request`` answered before the splice: the presented body, encoded whole."""
    encoded = json.dumps(payload, default=json_default).encode("utf-8")
    presented = DoorCredential.own(_TOKEN, PopKey(_AGENT)).present(json.loads(encoded), door="l3", op=op)
    return json.dumps(presented, default=json_default).encode("utf-8")


def _page(rows: int) -> list[list[Any]]:
    rng = random.Random(1000)
    letters = string.ascii_letters + 'éü中 "\\\n\t'
    return [
        [
            transport_param(value)
            for value in (
                rng.randint(-(10**12), 10**12),
                "".join(rng.choices(letters, k=24)),
                rng.random() * 1000,
                None,
                rng.choice([True, False]),
                Decimal(f"{rng.randint(0, 99999)}.{rng.randint(0, 99):02d}"),
                datetime(2026, 10, 28, rng.randint(0, 23), tzinfo=UTC),
                UUID(int=rng.getrandbits(128)),
                {"nested": [1, 2.5, "x", None, {"k": float("nan")}], 3: "int key"},
                float("inf") if index % 97 == 0 else -0.0,
                2**70,
            )
        ]
        for index in range(rows)
    ]


def _bodies() -> dict[str, tuple[str, str, dict[str, Any]]]:
    """each body by name, as (subject, operation, payload): a query, a write with nested values, a transaction, a
    1,000-row copy. Built in the test that reads one, not while the module is collected, since their pages draw from
    a seeded generator."""
    return {
        "select": (
            "test.l3.query",
            "query",
            {
                "correlation_id": "c-1",
                "identity_token": _TOKEN,
                "namespace": "ns",
                "operation": "select",
                "query": "SELECT 1",
                "params": [],
                "timeout_ms": 30000,
            },
        ),
        "insert": (
            "test.l3.query",
            "query",
            {
                "correlation_id": "c-2",
                "identity_token": _TOKEN,
                "namespace": "ns",
                "operation": "insert",
                "query": "INSERT INTO t VALUES ($1, $2, $3)",
                "params": [transport_param(v) for v in _page(1)[0][:3]] + [{"at": datetime(2026, 1, 1, tzinfo=UTC)}],
                "timeout_ms": 30000,
                "conv_customer_id": "01999999-0000-7000-8000-0000000000aa",
            },
        ),
        "tx-begin": (
            "test.l3.tx.begin",
            "tx.begin",
            {"correlation_id": "c-3", "identity_token": _TOKEN, "namespace": "ns", "timeout_ms": 1},
        ),
        "copy-1000": (
            "test.l3.tx.copy",
            "tx.copy",
            {
                "correlation_id": "c-4",
                "identity_token": _TOKEN,
                "tx_id": "01999999-0000-7000-8000-000000000001",
                "table": "lsf",
                "columns": [f"c{i}" for i in range(11)],
                "rows": _page(1000),
            },
        ),
    }


#: the bodies' names, which the tests are parametrized over
_BODIES = ["select", "insert", "tx-begin", "copy-1000"]


@pytest.fixture
def fixed_proof_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    # a proof is deterministic (Ed25519) but for its nonce and issue time; fix both so two encodings compare
    monkeypatch.setattr(secrets, "token_urlsafe", lambda _n=None: _NONCE)
    monkeypatch.setattr(time, "time", lambda: float(_NOW))


@pytest.mark.parametrize("body", _BODIES)
@pytest.mark.usefixtures("fixed_proof_inputs")
def test_the_wire_bytes_are_unchanged(body: str) -> None:
    subject, op, payload = _bodies()[body]
    sent = _backend().encode_request(subject, payload)
    assert sent == _before(payload, op)
    assert DOOR_PROOF_FIELD in json.loads(sent)


@pytest.mark.parametrize("body", _BODIES)
def test_the_spliced_request_verifies_at_the_door(body: str) -> None:
    subject, op, payload = _bodies()[body]
    # a token minted now, and the real clock: the door checks both, and the suite may run long after import
    token = _token(int(time.time()))
    sent = json.loads(_backend(token).encode_request(subject, {**payload, "identity_token": token}))
    assert verify_door_request(sent, jwks=_JWKS, hub_issuer="hub", door="l3", op=op).agent_id == "agent-1"


@pytest.mark.usefixtures("fixed_proof_inputs")
def test_a_body_already_carrying_a_proof_is_encoded_whole_as_before() -> None:
    payload = {"correlation_id": "c-5", "identity_token": _TOKEN, DOOR_PROOF_FIELD: "stale", "query": "SELECT 1"}
    assert _backend().encode_request("test.l3.query", payload) == _before(payload, "query")


def test_a_body_without_a_token_is_sent_as_encoded() -> None:
    payload = {"correlation_id": "c-6", "query": "SELECT 1"}
    assert _backend().encode_request("test.l3.query", payload) == json.dumps(payload).encode("utf-8")
