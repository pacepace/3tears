"""Tokens from other issuers: which are trusted, and for which customers each may speak.

A service that accepts tokens it did not mint keeps a list of :class:`TrustedIssuer`. Each names
where its public keys are and **which customers it may speak for**: a token its key signed
perfectly, for a customer not on its list, is refused. Without that, one customer's identity
provider could sign somebody in as another customer's.

The token is a session token (:mod:`threetears.iam.tokens`), signed EdDSA, made out to this service.
:class:`TrustedIssuers` adds the choice of issuer, its keys and the customer check to what
:func:`~threetears.iam.tokens.verify_session_token` already refuses.

**Keys come over HTTPS only, and no redirect is followed.** Whoever answers that address decides who
may sign in, so it is the configured address or nothing.

**Keys are fetched again** once they are five minutes old, and at once for a token naming a key that
is not held, which is how a new key is found. Either way there is at most one fetch an issuer in each
window (:class:`~threetears.core.security.jwks_trust.RefreshGate`), so a stream of made-up key ids
costs one fetch a window and not one each. A failed fetch leaves the held keys in use until they are
an hour old. After that nothing verifies, as a key the issuer withdrew would otherwise last for ever.

**Requires the ``core`` extra** (``3tears-iam[core]``) for that gate.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from types import MappingProxyType
from typing import Any, Final

import httpx
import jwt

from threetears.iam._core_extra import core_extra_missing
from threetears.iam.tokens import (
    Ed25519JwksVerifier,
    SessionClaims,
    TokenError,
    TokenType,
    verify_session_token,
)
from threetears.observe import get_logger

try:
    from threetears.core.security.jwks_trust import REACTIVE_REFRESH_WINDOW_SECONDS, RefreshGate, jwks_keys
except ModuleNotFoundError as _exc:
    raise core_extra_missing(_exc, needed_by="threetears.iam.trusted_issuers") from _exc

__all__ = ["IssuerKeysUnavailableError", "TrustedIssuer", "TrustedIssuers"]

log = get_logger(__name__)

#: how old held keys get before the next token has them fetched again
_REFRESH_AFTER: Final[timedelta] = timedelta(minutes=5)

#: how old held keys may be and still verify a token, when fetching them again fails
_KEYS_LAST: Final[timedelta] = timedelta(hours=1)


class IssuerKeysUnavailableError(TokenError):
    """The issuer is trusted and its keys cannot be had now: refuse, and say it may be tried again."""


@dataclass(frozen=True, slots=True)
class TrustedIssuer:
    """Somebody whose tokens are accepted, for the customers named and no others.

    :ivar issuer: the ``iss`` its tokens carry
    :ivar jwks_url: where its public keys are, over HTTPS
    :ivar customers: the ``customer_id`` values it may speak for, as its tokens spell them
    """

    issuer: str
    jwks_url: str
    customers: frozenset[str]

    def __post_init__(self) -> None:
        """Refuse an entry that could trust nobody, or anybody.

        :return: nothing
        :rtype: None
        :raises ValueError: when the issuer is empty, the address is not HTTPS, or no customer is named
        """
        if not self.issuer:
            raise ValueError("a trusted issuer needs its issuer name")
        url = httpx.URL(self.jwks_url)
        if url.scheme != "https" or not url.host:
            raise ValueError(f"the keys of {self.issuer!r} must be fetched over https")
        if not self.customers or not all(self.customers):
            raise ValueError(f"name the customers {self.issuer!r} may speak for")


class _IssuerKeys:
    """One issuer's public keys, fetched when needed and no more often than its gate allows."""

    def __init__(
        self, trusted: TrustedIssuer, client: httpx.AsyncClient, *, window_seconds: float, clock: Callable[[], float]
    ) -> None:
        """Hold no key yet.

        :param trusted: the issuer
        :ptype trusted: TrustedIssuer
        :param client: what to fetch with
        :ptype client: httpx.AsyncClient
        :param window_seconds: the shortest gap between two fetches
        :ptype window_seconds: float
        :param clock: monotonic seconds
        :ptype clock: Callable[[], float]
        """
        self.trusted = trusted
        self._client = client
        self._clock = clock
        self._gate = RefreshGate(self._fetch, window_seconds=window_seconds, clock=clock)
        self._jwks: Mapping[str, Any] = MappingProxyType({"keys": ()})
        self._fetched_at: float | None = None

    def _younger_than(self, age: timedelta) -> bool:
        """Whether keys are held and were fetched less than ``age`` ago.

        :param age: the age
        :ptype age: timedelta
        :return: whether they were
        :rtype: bool
        """
        return self._fetched_at is not None and self._clock() - self._fetched_at < age.total_seconds()

    async def holding(self, kid: object) -> Mapping[str, Any]:
        """The keys to verify a token with, fetched first when they are old or lack the one it names.

        :param kid: the key id in the token's header, which nobody has verified
        :ptype kid: object
        :return: the key set, which may still lack ``kid``
        :rtype: Mapping[str, Any]
        :raises IssuerKeysUnavailableError: when no keys are held that are recent enough to use
        """
        known = any(key.get("kid") == kid for key in self._jwks["keys"])
        if not known or not self._younger_than(_REFRESH_AFTER):
            await self._gate.run()
        if not self._younger_than(_KEYS_LAST):
            raise IssuerKeysUnavailableError("the issuer's keys could not be fetched; try again.")
        return self._jwks

    async def _fetch(self) -> None:
        """Fetch the keys once, keeping the held ones when that fails.

        :return: nothing
        :rtype: None
        """
        try:
            answer = await self._client.get(self.trusted.jwks_url, follow_redirects=False)
            answer.raise_for_status()
            document = answer.json()
            keys = [key for key in jwks_keys(document) if isinstance(key, dict)] if isinstance(document, dict) else []
            if not keys:
                raise ValueError("the answer is not a key set with a key in it")
        except (httpx.HTTPError, ValueError) as exc:
            log.warning(
                "a trusted issuer's keys could not be fetched; those held stay in use until they are too old",
                extra={"extra_data": {"issuer": self.trusted.issuer, "reason": type(exc).__name__}},
            )
            return
        self._jwks = MappingProxyType({"keys": keys})
        self._fetched_at = self._clock()


class TrustedIssuers:
    """Verifies tokens from the issuers listed, each for its own customers."""

    def __init__(
        self,
        issuers: Iterable[TrustedIssuer],
        *,
        audience: str,
        client: httpx.AsyncClient,
        leeway_seconds: int = 5,
        fetch_window_seconds: float = REACTIVE_REFRESH_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Trust ``issuers``. Nothing is fetched until a token comes.

        :param issuers: who is trusted
        :ptype issuers: Iterable[TrustedIssuer]
        :param audience: this service, as a token addressed to it names it
        :ptype audience: str
        :param client: what to fetch keys with; its timeouts and its closing are the caller's
        :ptype client: httpx.AsyncClient
        :param leeway_seconds: how far an issuer's clock may be from this one's
        :ptype leeway_seconds: int
        :param fetch_window_seconds: the shortest gap between two fetches of one issuer's keys
        :ptype fetch_window_seconds: float
        :param clock: monotonic seconds, for how old keys are
        :ptype clock: Callable[[], float]
        :raises ValueError: when an issuer is listed twice
        """
        listed = tuple(issuers)
        self._keys: Mapping[str, _IssuerKeys] = MappingProxyType(
            {one.issuer: _IssuerKeys(one, client, window_seconds=fetch_window_seconds, clock=clock) for one in listed}
        )
        if len(self._keys) != len(listed):
            raise ValueError("an issuer is listed twice; name all its customers in one entry")
        self._audience = audience
        self._leeway = leeway_seconds

    async def verify(self, token: str, *, expected_type: TokenType = TokenType.ACCESS) -> SessionClaims:
        """The claims of a token from a trusted issuer, for a customer it may speak for.

        :param token: the compact JWS, with no ``Bearer `` prefix
        :ptype token: str
        :param expected_type: the type it must be
        :ptype expected_type: TokenType
        :return: the verified claims, whose ``customer_id`` is always one of the issuer's customers
        :rtype: SessionClaims
        :raises IssuerKeysUnavailableError: when the issuer's keys cannot be had now
        :raises TokenError: on any other failure
        """
        try:
            # read to choose whose keys to try, and for nothing else: the verifier below checks both again
            kid = jwt.get_unverified_header(token).get("kid")
            issuer = jwt.decode(token, options={"verify_signature": False}).get("iss")
        except jwt.PyJWTError as exc:
            raise TokenError(f"malformed token ({type(exc).__name__}).") from None
        keys = self._keys.get(issuer) if isinstance(issuer, str) else None
        if keys is None:
            raise TokenError("the token's issuer is not trusted here.")
        verifier = Ed25519JwksVerifier(
            jwks=await keys.holding(kid),
            issuer=keys.trusted.issuer,
            audience=self._audience,
            leeway_seconds=self._leeway,
        )
        claims = verify_session_token(token, verifier=verifier, expected_type=expected_type)
        if claims.customer_id not in keys.trusted.customers:
            raise TokenError("the token's issuer may not speak for that customer.")
        return claims
