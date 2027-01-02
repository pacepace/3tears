"""a NATS that lets in only what an operator signed, and the credentials file of a service on it.

Its user is allowed what ``services/messaging/README.md`` says and nothing else.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import nkeys

__all__ = ["Operator", "allowed"]

_README = Path(__file__).parents[4] / "services" / "messaging" / "README.md"

_OPEN_ENDED = {"subs": -1, "data": -1, "payload": -1, "imports": -1, "exports": -1, "wildcards": True, "conn": -1}


#: when every token was signed: NATS takes any moment that has passed, and none of them runs out
_SIGNED_AT = 1_700_000_000


def _key(kind: int, whose: str) -> nkeys.KeyPair:
    """the key of an operator, an account or a user: the same each time, as only this test's own servers trust it."""
    return nkeys.from_seed(nkeys.encode_seed(hashlib.sha256(whose.encode()).digest(), kind))


def _name(key: nkeys.KeyPair) -> str:
    """its public half, as a token holds it."""
    return bytes(key.public_key).decode()


def _signed(by: nkeys.KeyPair, subject: str, said: dict[str, Any]) -> str:
    """a token as NATS takes it."""

    def part(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    claims = {"iat": _SIGNED_AT, "iss": _name(by), "sub": subject, "name": subject[:8], "nats": said}
    claims["jti"] = base64.b32encode(hashlib.sha256(json.dumps(claims).encode()).digest()).decode().rstrip("=")
    head = part(json.dumps({"typ": "JWT", "alg": "ed25519-nkey"}).encode())
    body = f"{head}.{part(json.dumps(claims).encode())}"
    return f"{body}.{part(by.sign(body.encode()))}"


def allowed(namespace: str) -> list[str]:
    """the subjects the README names, for the buckets it lists."""
    text = _README.read_text()
    buckets = [line.split("`")[1] for line in text.splitlines() if line.startswith("| `<ns>-")]
    assert len(buckets) == 5
    line = text[text.index("- Its user must be allowed") :].split("Name them", 1)[0]
    plain = [subject for subject in line.split("`")[1::2] if "<bucket>" not in subject]
    return [subject.replace("<ns>", namespace) for subject in [*plain, *(f"$KV.{bucket}.>" for bucket in buckets)]]


class Operator:
    """an operator with one account, whose memory is limited and which has no disk."""

    def __init__(self, memory: int) -> None:
        """sign an account.

        :param memory: what its streams may take in memory, every replica counted
        :ptype memory: int
        """
        operator, self._account, system, self._user = (
            _key(kind, whose)
            for kind, whose in (
                (nkeys.PREFIX_BYTE_OPERATOR, "operator"),
                (nkeys.PREFIX_BYTE_ACCOUNT, "the service's account"),
                (nkeys.PREFIX_BYTE_ACCOUNT, "the system's account"),
                (nkeys.PREFIX_BYTE_USER, "the service"),
            )
        )
        small = {"mem_storage": memory, "disk_storage": 0, "streams": 5, "consumer": -1, "max_bytes_required": True}

        def granted(limits: dict[str, Any]) -> dict[str, Any]:
            return {"type": "account", "version": 2, "limits": {"leaf": -1, **_OPEN_ENDED, **limits}}

        accounts = {
            _name(self._account): _signed(operator, _name(self._account), granted(small)),
            _name(system): _signed(operator, _name(system), granted({})),
        }
        trusted = _signed(
            operator, _name(operator), {"type": "operator", "version": 2, "system_account": _name(system)}
        )
        #: what every server of it has in its configuration
        self.config = f"""port: 4222
http: 8222
operator: {trusted}
system_account: {_name(system)}
resolver: MEMORY
resolver_preload: {{ {", ".join(f"{name}: {token}" for name, token in accounts.items())} }}
"""

    def credentials(self, file: Path, rights: list[str]) -> Path:
        """write a user's credentials file.

        :param file: where
        :ptype file: Path
        :param rights: the subjects it may use
        :ptype rights: list[str]
        :return: the file
        :rtype: Path
        """
        may = {"allow": rights}
        said = {"type": "user", "version": 2, "pub": may, "sub": may, "subs": -1, "data": -1, "payload": -1}
        token = _signed(self._account, _name(self._user), said)
        file.write_text(
            f"-----BEGIN NATS USER JWT-----\n{token}\n------END NATS USER JWT------\n\n"
            f"-----BEGIN USER NKEY SEED-----\n{bytes(self._user.seed).decode()}\n------END USER NKEY SEED------\n"
        )
        return file

    def login(self, directory: Path) -> Callable[[str], dict[str, str]]:
        """the settings of a service, for the namespace it has.

        :param directory: where its credentials file goes
        :ptype directory: Path
        :return: what gives the settings
        :rtype: Callable[[str], dict[str, str]]
        """
        return lambda namespace: {
            "THREETEARS_NATS_CREDENTIALS": f"{self.credentials(directory / 'nats.creds', allowed(namespace))}"
        }
