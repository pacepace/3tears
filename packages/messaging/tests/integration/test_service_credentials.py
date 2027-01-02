"""the service on a NATS that lets in only what an operator signed: a credentials file, a small memory limit, no disk.

Its user is allowed what ``services/messaging/README.md`` says and nothing else.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import nkeys
import pytest

from threetears.core.testing.fixtures import NATS_TEST_IMAGE
from threetears.core.testing.services import running_nats

from .service_pods import event, running_service

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

_README = Path(__file__).parents[4] / "services" / "messaging" / "README.md"

#: what an operator who read the README gives: the five buckets fit in it, and little else would
_MEMORY = 16 * 1024 * 1024


def _key(kind: int) -> nkeys.KeyPair:
    """a new key of an operator, an account or a user."""
    return nkeys.from_seed(nkeys.encode_seed(os.urandom(32), kind))


def _name(key: nkeys.KeyPair) -> str:
    """its public half, as a token holds it."""
    return bytes(key.public_key).decode()


def _signed(by: nkeys.KeyPair, subject: str, said: dict[str, Any]) -> str:
    """a token as NATS takes it."""

    def part(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    claims = {"iat": int(time.time()), "iss": _name(by), "sub": subject, "name": subject[:8], "nats": said}
    claims["jti"] = base64.b32encode(hashlib.sha256(json.dumps(claims).encode()).digest()).decode().rstrip("=")
    head = part(json.dumps({"typ": "JWT", "alg": "ed25519-nkey"}).encode())
    body = f"{head}.{part(json.dumps(claims).encode())}"
    return f"{body}.{part(by.sign(body.encode()))}"


def _allowed(namespace: str) -> list[str]:
    """the subjects the README names, for the buckets it lists."""
    text = _README.read_text()
    buckets = [line.split("`")[1] for line in text.splitlines() if line.startswith("| `<ns>-")]
    assert len(buckets) == 5
    line = text[text.index("- Its user must be allowed") :].split("Name them", 1)[0]
    plain = [subject for subject in line.split("`")[1::2] if "<bucket>" not in subject]
    return [subject.replace("<ns>", namespace) for subject in [*plain, *(f"$KV.{bucket}.>" for bucket in buckets)]]


async def test_a_credentials_file_and_what_the_readme_grants_are_enough(db_container: str, tmp_path: Path) -> None:
    """a message goes from one pod to another, and the server refuses the service nothing."""
    operator, account, system, user = (
        _key(kind)
        for kind in (
            nkeys.PREFIX_BYTE_OPERATOR,
            nkeys.PREFIX_BYTE_ACCOUNT,
            nkeys.PREFIX_BYTE_ACCOUNT,
            nkeys.PREFIX_BYTE_USER,
        )
    )
    open_ended = {"subs": -1, "data": -1, "payload": -1, "imports": -1, "exports": -1, "wildcards": True, "conn": -1}
    small = {"mem_storage": _MEMORY, "disk_storage": 0, "streams": 5, "consumer": -1, "max_bytes_required": True}

    def granted(limits: dict[str, Any]) -> dict[str, Any]:
        return {"type": "account", "version": 2, "limits": {"leaf": -1, **open_ended, **limits}}

    accounts = {
        _name(account): _signed(operator, _name(account), granted(small)),
        _name(system): _signed(operator, _name(system), granted({})),
    }
    trusted = _signed(operator, _name(operator), {"type": "operator", "version": 2, "system_account": _name(system)})
    config = f"""port: 4222
http: 8222
operator: {trusted}
system_account: {_name(system)}
resolver: MEMORY
resolver_preload: {{ {", ".join(f"{name}: {token}" for name, token in accounts.items())} }}
jetstream {{ store_dir: /tmp/messaging-credentials, max_mem: 64M, max_file: 64M }}
"""

    def login(namespace: str) -> dict[str, str]:
        rights = {"allow": _allowed(namespace)}
        said = {"type": "user", "version": 2, "pub": rights, "sub": rights, "subs": -1, "data": -1, "payload": -1}
        file = tmp_path / "nats.creds"
        file.write_text(
            f"-----BEGIN NATS USER JWT-----\n{_signed(account, _name(user), said)}\n------END NATS USER JWT------\n\n"
            f"-----BEGIN USER NKEY SEED-----\n{bytes(user.seed).decode()}\n------END USER NKEY SEED------\n"
        )
        return {"THREETEARS_NATS_CREDENTIALS": f"{file}"}

    with running_nats(config, image=NATS_TEST_IMAGE) as server:
        async with running_service(db_container, server.uri, tmp_path, login=login) as service:
            await service.start()
            other = await service.start()
            owner = await service.person()
            asks, helps = await owner.agent("asks"), await owner.agent("helps", pod=other)
            async with helps.stream() as events:
                await event(events, "hello")
                await asks.sends(helps.name, "over two pods")
                assert (await event(events, "delivery"))["text"] == "over two pods"
            assert "PERMISSIONS VIOLATION" not in service.said()
