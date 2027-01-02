"""calling the messaging service, as an agent or as a person: a key, a token got with a proof of it, and the calls.

The key is never in an error, a log or an answer.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import time
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from pathlib import Path
from typing import Any, Final, cast

import httpx
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    load_pem_private_key,
)

from threetears.iam.dpop_client import new_holder_key, sign_dpop_proof

from threetears.connector.places import ConnectorError, Settings

__all__ = [
    "NotReached",
    "Refused",
    "Service",
    "key_as_pem",
    "machine_name",
    "new_holder_key",
    "read_key",
    "said_in",
    "web_address",
]

#: this machine: what goes there needs no encryption, and no proxy
_HERE: Final[frozenset[str]] = frozenset({"localhost", "127.0.0.1", "::1"})

#: seconds one call may take
_CALL: Final[float] = 20

#: a token is renewed when less than this is left of it, in seconds
_EARLY: Final[float] = 120

#: answers that say nothing about the call, and only that it did not get through now
_NOT_NOW: Final[frozenset[int]] = frozenset({408, 429, 500, 502, 503, 504})


class Refused(Exception):
    """the service said no.

    :ivar code: why, for a program
    :ivar words: why, for a person
    :ivar try_again: whether the same call may work later
    :ivar after: how long to wait before that, in seconds
    :ivar who: who can grant what was missing, where somebody can
    """

    def __init__(
        self, code: str, words: str, *, try_again: bool = False, after: float = 2, who: str | None = None
    ) -> None:
        """a refusal.

        :param code: why, for a program
        :ptype code: str
        :param words: why, for a person
        :ptype words: str
        :param try_again: whether the same call may work later
        :ptype try_again: bool
        :param after: how long to wait before that, in seconds
        :ptype after: float
        :param who: who can grant what was missing
        :ptype who: str | None
        """
        super().__init__(f"{code}: {words}")
        self.code = code
        self.words = words
        self.try_again = try_again
        self.after = after
        self.who = who

    @classmethod
    def of(cls, said: Mapping[str, Any]) -> Refused:
        """a refusal as the service writes it.

        :param said: its JSON
        :ptype said: Mapping[str, Any]
        :return: the refusal
        :rtype: Refused
        """
        body = said.get("refusal") or {}
        return cls(
            str(body.get("code") or "refused"),
            str(body.get("message") or "the service refused this and did not say why"),
            try_again=body.get("try_again") is True,
            after=float(body.get("retry_after_seconds") or 2),
            who=body.get("who_can_grant"),
        )


class NotReached(Exception):
    """the service could not be reached, or its answer was lost: nobody knows whether the call was carried out."""


def web_address(said: str, *, allow_http: bool = False) -> str:
    """the address of a service, as proofs are made for it.

    :param said: what somebody typed
    :ptype said: str
    :param allow_http: whether a person said that the way to another machine is safe without encryption
    :ptype allow_http: bool
    :return: the address, without a slash at its end
    :rtype: str
    :raises ConnectorError: when it is none, or would carry tokens in the clear to another machine
    """
    url = httpx.URL(said.strip().rstrip("/"))
    if url.scheme not in ("http", "https") or not url.host:
        raise ConnectorError(f"{said} is not the address of a service. It begins with https://")
    if url.scheme == "http" and url.host not in _HERE and not allow_http:
        raise ConnectorError(
            f"{said} is not encrypted, and only a service on this machine is called so. If the network between is closed to"
            " others, `3tears-connector set allow_http on` allows it"
        )
    return str(url)


def key_as_pem(key: EllipticCurvePrivateKey) -> bytes:
    """a key as it is kept in a file.

    :param key: the key
    :ptype key: EllipticCurvePrivateKey
    :return: it, as PEM
    :rtype: bytes
    """
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())


def read_key(path: Path) -> EllipticCurvePrivateKey:
    """a key from its file.

    :param path: the file
    :ptype path: Path
    :return: the key
    :rtype: EllipticCurvePrivateKey
    :raises ConnectorError: when it is not there, not a key, or others can read it
    """
    try:
        if path.stat().st_mode & 0o077:
            raise ConnectorError(f"others can read {path}. Make a new key: that one may be known")
        return cast(EllipticCurvePrivateKey, load_pem_private_key(path.read_bytes(), password=None))
    except (OSError, ValueError) as exc:
        raise ConnectorError(f"there is no key to read in {path}. Ask for a new code and join again") from exc


def _trusted(ca_file: str | None) -> ssl.SSLContext:
    """whose certificates are believed: the public authorities, those ``SSL_CERT_FILE`` names, and one more.

    :param ca_file: the one more: a service may have an authority of its own
    :ptype ca_file: str | None
    :return: the context
    :rtype: ssl.SSLContext
    :raises ConnectorError: when it cannot be read
    """
    context = httpx.create_ssl_context()
    if ca_file is not None:
        try:
            context.load_verify_locations(ca_file)
        except (OSError, ssl.SSLError) as exc:
            raise ConnectorError(
                f"the certificate authority in {ca_file} cannot be read ({type(exc).__name__})"
            ) from exc
    return context


class Service:
    """a service, and who calls it."""

    def __init__(
        self,
        url: str,
        key: EllipticCurvePrivateKey,
        *,
        token_path: str = "/v1/agents/token",
        who: Mapping[str, str] | None = None,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """call a service.

        :param url: its address
        :ptype url: str
        :param key: the caller's key
        :ptype key: EllipticCurvePrivateKey
        :param token_path: where a token for it is got
        :ptype token_path: str
        :param who: what that call says: who the key is of. ``None`` for a caller that only registers its key
        :ptype who: Mapping[str, str] | None
        :param settings: how it is reached: a certificate authority of its own, a proxy
        :ptype settings: Settings | None
        :param transport: what carries the calls instead of the network
        :ptype transport: httpx.AsyncBaseTransport | None
        """
        self.url = url
        self.claim: int | None = None
        self._key = key
        self._token_path = token_path
        self._who = dict(who or {})
        self._token = ""
        self._token_ends = 0.0
        self._getting = asyncio.Lock()
        chosen, here = settings or Settings(), httpx.URL(url).host in _HERE
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(_CALL, connect=10),
            headers={"user-agent": "3tears-connector"},
            transport=transport,
            verify=_trusted(chosen.ca_file),
            proxy=None if here else chosen.proxy,
            trust_env=not here,  # HTTPS_PROXY and NO_PROXY, as other programs have them
        )

    async def close(self) -> None:
        """let go of the connections.

        :return: nothing
        :rtype: None
        """
        await self._http.aclose()

    async def proves(self, path: str, body: Any) -> dict[str, Any]:
        """a call that brings a proof of the key.

        :param path: the call
        :ptype path: str
        :param body: what is sent
        :ptype body: Any
        :return: the answer
        :rtype: dict[str, Any]
        :raises Refused: when the service says no
        :raises NotReached: when it could not be reached
        """
        proof = sign_dpop_proof(self._key, htm="POST", htu=f"{self.url}{path}")
        return await self._send("POST", path, {"dpop": proof}, body)

    async def headers(self, *, fresh: bool = False) -> dict[str, str]:
        """what each call carries: the token, and the claim's number.

        :param fresh: whether to get a new token unless this one has most of its time left
        :ptype fresh: bool
        :return: the headers
        :rtype: dict[str, str]
        """
        async with self._getting:
            if self._token_ends - time.time() < (_EARLY * 3 if fresh else _EARLY):
                given = await self.proves(self._token_path, self._who)
                self._token = str(given["token"])
                self._token_ends = datetime.fromisoformat(str(given["expires_at"])).timestamp()
        claim = {} if self.claim is None else {"x-agent-claim": f"{self.claim}"}
        return {"authorization": f"Bearer {self._token}"} | claim

    async def call(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        """one call.

        :param method: the HTTP method
        :ptype method: str
        :param path: the call
        :ptype path: str
        :param body: what is sent
        :ptype body: Any
        :return: the answer
        :rtype: dict[str, Any]
        :raises Refused: when the service says no
        :raises NotReached: when it could not be reached
        """
        try:
            return await self._send(method, path, await self.headers(), body)
        except Refused as refused:
            if refused.code != "bad_token":
                raise
            self._token_ends = 0.0  # it ran out on the way, or this machine's clock is wrong
            return await self._send(method, path, await self.headers(), body)

    async def _send(self, method: str, path: str, headers: Mapping[str, str], body: Any) -> dict[str, Any]:
        """send a call and read its answer. Its parameters are :meth:`call`'s."""
        try:
            answer = await self._http.request(method, f"{self.url}{path}", headers=dict(headers), json=body)
        except httpx.HTTPError as exc:
            raise NotReached(type(exc).__name__) from exc
        return said_in(answer.status_code, answer.content)

    def stream(self, headers: Mapping[str, str], silence: float) -> AbstractAsyncContextManager[httpx.Response]:
        """open the agent's stream.

        :param headers: as :meth:`headers` gives them
        :ptype headers: Mapping[str, str]
        :param silence: how long it may be silent before it is given up, in seconds
        :ptype silence: float
        :return: the response
        :rtype: AbstractAsyncContextManager[httpx.Response]
        """
        return self._http.stream(
            "GET",
            f"{self.url}/v1/stream",
            headers={**headers, "accept": "text/event-stream", "x-confirm-receipt": "yes"},
            timeout=httpx.Timeout(_CALL, connect=10, read=silence),
        )


def said_in(status: int, content: bytes) -> dict[str, Any]:
    """an answer's JSON.

    :param status: its HTTP status
    :ptype status: int
    :param content: its body
    :ptype content: bytes
    :return: the JSON
    :rtype: dict[str, Any]
    :raises Refused: for a refusal
    :raises NotReached: for anything else that is not an answer of the service: something in between wrote it
    """
    try:
        said = json.loads(content)
    except ValueError:
        said = None
    if status == 200 and isinstance(said, dict):
        return said
    if isinstance(said, dict) and isinstance(said.get("refusal"), dict):
        raise Refused.of(said)
    if status in _NOT_NOW or 200 <= status < 400:
        raise NotReached(f"HTTP {status}")
    raise Refused("not_the_service", f"what answers there is not the messaging service (HTTP {status})")


def machine_name() -> str:
    """what this machine is called, for people to read.

    :return: its name
    :rtype: str
    """
    return os.uname().nodename.split(".")[0][:64] or "a machine"
