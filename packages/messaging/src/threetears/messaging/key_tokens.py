"""proof by key, for one kind of holder: a one-time code registers a key, and proof of that key gets a short token.

What is the same for an agent (:mod:`~threetears.messaging.agent_keys`) and for a person
(:mod:`~threetears.messaging.person_keys`) is here: the code's ticket, the proof, and the token made and read. Whose key it is,
and whether it still stands, is theirs to say: this looks in no table.

**A token of one kind is never one of another.** Each kind has an issuer name of its own, which is signed and checked, though
all share one secret.

No code, proof, token or key is ever logged.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID

from threetears.core.coordination import ReplayLedger
from threetears.core.security import ISSUE_TIME_FUTURE_TOLERANCE
from threetears.iam.dpop import DpopError, DpopProof, validate_dpop_proof
from threetears.iam.stores import SingleUseTicketStore
from threetears.iam.tokens import (
    HmacSigner,
    HmacVerifier,
    SessionClaims,
    TokenError,
    TokenType,
    mint_session_token,
    new_session_id,
    new_token_id,
    verify_session_token,
)
from threetears.observe import get_logger

from threetears.messaging.identity import IdentityRefusal, IdentityRefused

__all__ = ["KeyToken", "KeyTokens", "TokenHolder", "bad_code", "bad_token"]

log = get_logger(__name__)

#: the shortest secret HS256 is safe with, in bytes (RFC 7518, section 3.2)
_SECRET_BYTES: Final[int] = 32


@dataclass(frozen=True, slots=True)
class KeyToken:
    """a token, for whoever proved that they hold the key.

    :ivar token: what each call carries. A secret
    :ivar expires_at: when it runs out
    """

    token: str
    expires_at: datetime

    def __repr__(self) -> str:
        """itself without the token, so that printing it gives nothing away.

        :return: the text
        :rtype: str
        """
        return f"KeyToken(expires_at={self.expires_at!r})"


@dataclass(frozen=True, slots=True)
class TokenHolder:
    """who a token says it is from. That its key still stands is not checked yet.

    :ivar customer_id: the customer
    :ivar holder_id: the agent or the person
    :ivar thumbprint: the key
    :ivar expires_at: when the token runs out
    """

    customer_id: UUID
    holder_id: UUID
    thumbprint: str
    expires_at: datetime


class KeyTokens:
    """the codes, proofs and tokens of one kind of holder. See the module."""

    def __init__(
        self,
        codes: SingleUseTicketStore,
        proofs: ReplayLedger,
        *,
        code_for: str,
        issuer: str,
        audience: str,
        secret: str,
        register_url: str,
        token_url: str,
        code_lasts: timedelta,
        token_lasts: timedelta,
    ) -> None:
        """prove one kind of holder to one service.

        :param codes: where codes wait, shared by every pod
        :ptype codes: SingleUseTicketStore
        :param proofs: which proofs were used, shared by every pod
        :ptype proofs: ReplayLedger
        :param code_for: what a code's ticket says it is for, as its store holds tickets of other kinds
        :ptype code_for: str
        :param issuer: the name this kind's tokens are issued under, and no other kind's
        :ptype issuer: str
        :param audience: this service, the only one its tokens are for
        :ptype audience: str
        :param secret: what tokens are signed with, the same on every pod and known to no other service
        :ptype secret: str
        :param register_url: the full address a key is registered at, as its holder calls it
        :ptype register_url: str
        :param token_url: the full address a token is got at, as its holder calls it
        :ptype token_url: str
        :param code_lasts: how long a code works
        :ptype code_lasts: timedelta
        :param token_lasts: how long a token lasts: a stolen one works no longer
        :ptype token_lasts: timedelta
        :raises ValueError: when the secret is too short, or both addresses are the same
        """
        if len(secret.encode()) < _SECRET_BYTES:
            raise ValueError(f"the secret tokens are signed with needs at least {_SECRET_BYTES} bytes")
        if register_url == token_url:
            raise ValueError("a proof is tied to one address, so registering and getting a token need one each")
        self._codes = codes
        self._proofs = proofs
        self._code_for = code_for
        self._issuer = issuer
        self._audience = audience
        self._register_url = register_url
        self._token_url = token_url
        self._code_lasts = code_lasts
        self._token_lasts = token_lasts
        self._signer = HmacSigner(secret)
        self._verifier = HmacVerifier(
            secret,
            issuer=issuer,
            audience=audience,
            # another pod's clock may be a little ahead of this one's
            leeway_seconds=int(ISSUE_TIME_FUTURE_TOLERANCE.total_seconds()),
        )

    async def make_code(self, about: Mapping[str, str]) -> str:
        """a code that registers one key.

        :param about: what is known again when it is used: whose key, and who made it
        :ptype about: Mapping[str, str]
        :return: the code, which exists nowhere else
        :rtype: str
        """
        ticket = await self._codes.issue({"for": self._code_for, **about}, ttl=self._code_lasts)
        return ticket.secret

    async def redeem(self, code: str, proof: str) -> tuple[Mapping[str, Any], DpopProof]:
        """use up a code, for the key a proof was signed with.

        :param code: the code
        :ptype code: str
        :param proof: a proof made for ``register_url``
        :ptype proof: str
        :return: what the code was made with, and the key
        :rtype: tuple[Mapping[str, Any], DpopProof]
        :raises IdentityRefused: when the code or the proof is no good
        """
        # the proof first: a bad one must not use up the code
        proven = await self._proof(proof, self._register_url)
        ticket = await self._codes.redeem(code)
        if ticket is None or ticket.get("for") != self._code_for:
            raise bad_code()
        return ticket, proven

    async def thumbprint(self, proof: str) -> str:
        """the key that asks for a token.

        :param proof: a proof made for ``token_url``
        :ptype proof: str
        :return: the key's thumbprint
        :rtype: str
        :raises IdentityRefused: when the proof is no good
        """
        return (await self._proof(proof, self._token_url)).jkt

    def mint(self, customer_id: UUID, holder_id: UUID, thumbprint: str) -> KeyToken:
        """a token for a holder whose key was proved and stands.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param holder_id: the agent or the person
        :ptype holder_id: UUID
        :param thumbprint: the key
        :ptype thumbprint: str
        :return: the token
        :rtype: KeyToken
        """
        now = datetime.now(UTC)
        issued, expires = int(now.timestamp()), int((now + self._token_lasts).timestamp())
        claims = SessionClaims(
            sub=f"{holder_id}",
            sid=new_session_id(),
            jti=new_token_id(),
            iss=self._issuer,
            aud=(self._audience,),
            iat=issued,
            exp=expires,
            type=TokenType.ACCESS,
            auth_time=issued,
            step_up_window=0,
            session_started_at=issued,
            customer_id=f"{customer_id}",
            cnf=thumbprint,
        )
        return KeyToken(mint_session_token(claims, signer=self._signer), datetime.fromtimestamp(expires, UTC))

    def read(self, token: str) -> TokenHolder | None:
        """who a token says it is from.

        :param token: the token
        :ptype token: str
        :return: who, or ``None`` when it ran out or is not one this service made for this kind of holder
        :rtype: TokenHolder | None
        """
        try:
            claims = verify_session_token(token, verifier=self._verifier, expected_type=TokenType.ACCESS)
        except TokenError as refused:
            # NOSILENT: the answer itself, which the caller refuses on or asks another issuer about
            log.debug("a token is not one of these", extra={"extra_data": {"reason": str(refused)}})
            return None
        if claims.customer_id is None or claims.cnf is None:
            return None
        return TokenHolder(
            UUID(claims.customer_id), UUID(claims.sub), claims.cnf, datetime.fromtimestamp(claims.exp, UTC)
        )

    async def _proof(self, proof: str, url: str) -> DpopProof:
        """the key a proof shows its sender to hold.

        :param proof: the proof
        :ptype proof: str
        :param url: the address it must have been made for
        :ptype url: str
        :return: the key
        :rtype: DpopProof
        :raises IdentityRefused: when it is no good, or nothing can be told yet
        """
        try:
            return await validate_dpop_proof(proof, expected_htm="POST", expected_htu=url, replay_guard=self._proofs)
        except DpopError as refused:
            log.info("a proof was refused", extra={"extra_data": {"reason": str(refused), **refused.detail}})
            if await self._proofs.refusing_until() is not None:
                raise IdentityRefused(
                    IdentityRefusal.TRY_AGAIN, "no proof can be checked for about a minute; then send a new one"
                ) from refused
            raise IdentityRefused(
                IdentityRefusal.BAD_PROOF, "the proof of the key was refused: sign a new one for this address"
            ) from refused


def bad_code() -> IdentityRefused:
    """the one refusal of a code, whatever is wrong with it.

    :return: the refusal
    :rtype: IdentityRefused
    """
    return IdentityRefused(
        IdentityRefusal.BAD_CODE, "the code is wrong, was used or has expired: another one is needed"
    )


def bad_token() -> IdentityRefused:
    """the one refusal of a token, whatever is wrong with it.

    :return: the refusal
    :rtype: IdentityRefused
    """
    return IdentityRefused(IdentityRefusal.BAD_TOKEN, "the token was refused or ran out: get another one")
