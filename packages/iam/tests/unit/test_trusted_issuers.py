"""Tokens from other issuers: each is believed for its own customers only, and its keys are fetched sparingly."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jwt.algorithms import OKPAlgorithm

from threetears.iam.tokens import Ed25519Signer, SessionClaims, TokenError, TokenType, mint_session_token
from threetears.iam.trusted_issuers import IssuerKeysUnavailableError, TrustedIssuer, TrustedIssuers

_SERVICE = "https://service.example"
_ONE = "https://one.example"
_TWO = "https://two.example"


class _Issuer:
    """an issuer: its key, and what it would claim."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.key = Ed25519PrivateKey.generate()
        self.kid = "k1"

    def jwk(self) -> dict[str, Any]:
        return {**OKPAlgorithm.to_jwk(self.key.public_key(), as_dict=True), "kid": self.kid}

    def token(self, customer: str | None, *, lasts: int = 300, **changed: Any) -> str:
        now = int(time.time())
        claims = SessionClaims(
            sub="p-1",
            sid="s-1",
            jti="j-1",
            iss=self.name,
            aud=(_SERVICE,),
            iat=now,
            exp=now + lasts,
            type=TokenType.ACCESS,
            auth_time=now,
            step_up_window=0,
            session_started_at=now,
            customer_id=customer,
        )
        return mint_session_token(replace(claims, **changed), signer=Ed25519Signer(self.key, kid=self.kid))


class _World:
    """two issuers, where their keys are, and a clock that is moved by hand."""

    def __init__(self) -> None:
        self.one, self.two = _Issuer(_ONE), _Issuer(_TWO)
        self.now = 1000.0
        self.fetched: list[str] = []
        self.answer: httpx.Response | None = None
        self.issuers = TrustedIssuers(
            [
                TrustedIssuer(_ONE, f"{_ONE}/keys", frozenset({"c-1"})),
                TrustedIssuer(_TWO, f"{_TWO}/keys", frozenset({"c-2"})),
            ],
            audience=_SERVICE,
            client=httpx.AsyncClient(transport=httpx.MockTransport(self._serve), follow_redirects=True),
            clock=lambda: self.now,
        )

    def _serve(self, request: httpx.Request) -> httpx.Response:
        self.fetched.append(str(request.url))
        if self.answer is not None:
            return self.answer
        issuer = self.one if request.url.host == "one.example" else self.two
        return httpx.Response(200, json={"keys": [issuer.jwk()]})


@pytest.fixture
def world() -> _World:
    return _World()


async def test_a_token_for_the_issuer_s_own_customer_is_believed(world: _World) -> None:
    claims = await world.issuers.verify(world.one.token("c-1"))
    assert (claims.sub, claims.customer_id) == ("p-1", "c-1")


@pytest.mark.parametrize("customer", ["c-2", None])
async def test_an_issuer_speaks_for_its_own_customers_only(world: _World, customer: str | None) -> None:
    """the signature is good and the customer exists: it is another issuer's, or none is named."""
    with pytest.raises(TokenError, match="may not speak for"):
        await world.issuers.verify(world.one.token(customer))


async def test_an_issuer_cannot_sign_as_another(world: _World) -> None:
    """naming the other in ``iss`` has the other's keys tried, which its signature does not match."""
    with pytest.raises(TokenError, match="InvalidSignatureError"):
        await world.issuers.verify(world.one.token("c-2", iss=_TWO))


async def test_an_issuer_nobody_listed_is_refused_and_never_fetched(world: _World) -> None:
    with pytest.raises(TokenError, match="not trusted"):
        await world.issuers.verify(_Issuer("https://three.example").token("c-1"))
    assert world.fetched == []


@pytest.mark.parametrize(
    "changed",
    [{"aud": ("https://other.example",)}, {"lasts": -60}, {"type": TokenType.REFRESH}],
    ids=["another service's", "expired", "a refresh token"],
)
async def test_a_token_that_is_not_for_here_and_now_is_refused(world: _World, changed: dict[str, Any]) -> None:
    with pytest.raises(TokenError):
        await world.issuers.verify(world.one.token("c-1", **changed))


async def test_what_is_no_token_is_refused(world: _World) -> None:
    with pytest.raises(TokenError, match="malformed"):
        await world.issuers.verify("nothing")


async def test_keys_are_kept_and_a_new_key_is_found_at_once(world: _World) -> None:
    await world.issuers.verify(world.one.token("c-1"))
    await world.issuers.verify(world.one.token("c-1"))
    assert len(world.fetched) == 1
    world.one.key, world.one.kid = Ed25519PrivateKey.generate(), "k2"
    world.now += 6
    await world.issuers.verify(world.one.token("c-1"))
    assert len(world.fetched) == 2


async def test_made_up_key_ids_do_not_make_a_fetch_each(world: _World) -> None:
    await world.issuers.verify(world.one.token("c-1"))
    forger = _Issuer(_ONE)
    for number in range(20):
        forger.kid = f"made-up-{number}"
        with pytest.raises(TokenError, match="no JWKS key"):
            await world.issuers.verify(forger.token("c-1"))
    assert len(world.fetched) == 1


async def test_a_key_the_issuer_withdrew_stops_working(world: _World) -> None:
    """its id is still held, so only the keys' age has them fetched again."""
    old = world.one.token("c-1")
    await world.issuers.verify(old)
    world.one.key, world.one.kid = Ed25519PrivateKey.generate(), "k2"
    world.now += 301
    with pytest.raises(TokenError, match="no JWKS key"):
        await world.issuers.verify(old)


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(503),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={"keys": []}),
        httpx.Response(200, json=[]),
        httpx.Response(302, headers={"location": f"{_TWO}/keys"}),
    ],
    ids=["down", "no json", "no keys", "no key set", "a redirect"],
)
async def test_held_keys_outlive_a_bad_fetch_but_not_for_ever(world: _World, answer: httpx.Response) -> None:
    await world.issuers.verify(world.one.token("c-1"))
    world.answer = answer
    world.now += 301
    await world.issuers.verify(world.one.token("c-1"))
    world.now += 3600
    with pytest.raises(IssuerKeysUnavailableError):
        await world.issuers.verify(world.one.token("c-1"))
    # asked its own address each time, and never where a redirect pointed
    assert world.fetched == [f"{_ONE}/keys"] * 3


@pytest.mark.parametrize(
    ("url", "customers"),
    [("http://one.example/keys", {"c-1"}), ("https:///keys", {"c-1"}), (f"{_ONE}/keys", set()), (f"{_ONE}/keys", {""})],
)
def test_an_entry_that_could_trust_anybody_is_refused(url: str, customers: set[str]) -> None:
    with pytest.raises(ValueError, match="https|customers"):
        TrustedIssuer(_ONE, url, frozenset(customers))


def test_an_issuer_is_listed_once() -> None:
    entry = TrustedIssuer(_ONE, f"{_ONE}/keys", frozenset({"c-1"}))
    with pytest.raises(ValueError, match="twice"):
        TrustedIssuers([entry, entry], audience=_SERVICE, client=httpx.AsyncClient())
