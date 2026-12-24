"""Generalized NATS auth-callout responder (platform-auth A).

The NATS server delegates each connection's authentication to a callout responder: it publishes an
AuthorizationRequest on ``$SYS.REQ.USER.AUTH`` and applies the AuthorizationResponse the responder
replies with. :mod:`threetears.nats.auth_callout` holds the generic ``jwt/v2`` request/response
codecs; THIS module holds the generic responder LOOP, parameterized by two consumer seams so every
3tears consumer (aibots, scriob, ...) shares one responder and supplies only its own policy:

* :class:`PrincipalResolver` -- "who is this connection?": map an :class:`AuthCalloutRequest` to a
  :class:`ResolvedPrincipal`, or ``None`` to DENY. Each consumer implements its own (a
  bootstrap-token-hash lookup; an EdDSA identity-JWT verification; ...). Fail closed: a resolver
  returns ``None`` for anything it does not positively authenticate. A resolver that refuses an
  authenticated principal ON PURPOSE -- a superseded identity -- returns a
  :class:`~threetears.nats.credential_refusal.RefusedPrincipal`: the connection is denied exactly
  as for ``None``, and the refusal is also published to the principal's own inbox, because
  nats-server tells a denied client only "Authorization Violation"
  (:mod:`threetears.nats.credential_refusal`).
* :class:`GrantPolicy` -- "what may this principal do?": the least-privilege
  :class:`PrincipalPermissions` allow-list for a resolved principal.

The responder owns only the generic mechanics: subscribe the callout subject on the system account
(a queue group, so one responder in the group answers each request), decode the request, delegate
resolve + grant, mint the admit (a scoped user JWT) or the deny response, and reply. It fails closed
everywhere -- an unresolved principal denies, an undecodable request is left unanswered (the server
times out and denies), and a bad account signing key refuses to start.
"""

from __future__ import annotations

import base64
import binascii
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from nkeys import PREFIX_BYTE_ACCOUNT, NkeysError

from threetears.nats.auth_callout import AuthCalloutRequest, decode_auth_request, mint_auth_response
from threetears.nats.credential_refusal import RefusedPrincipal
from threetears.nats.credential_renewal import (
    NATS_USER_JWT_TTL_ENV,
    PLATFORM_DEFAULT_NATS_USER_JWT_TTL_SECONDS,
    has_schedulable_ttl,
    nats_user_jwt_ttl_seconds,
    unsafe_renewal_reason,
)
from threetears.nats.result_delivery import SYNC_REPLY_BUDGET_SECONDS
from threetears.nats.subject_permissions import PrincipalPermissions
from threetears.nats.subjects import Subject, Subjects
from threetears.nats.user_jwt import account_public_key, mint_user_jwt
from threetears.observe import contain, get_logger

__all__ = [
    "AUTH_CALLOUT_SUBJECT",
    "DEFAULT_AUTH_CALLOUT_QUEUE_GROUP",
    "DEFAULT_NATS_USER_JWT_TTL_SECONDS",
    "AdmissionRecorder",
    "AuthAccountKeyError",
    "AuthCalloutDecision",
    "AuthCalloutResponder",
    "GrantPolicy",
    "PrincipalResolver",
    "ResolvedPrincipal",
]

log = get_logger(__name__)

#: the system subject the NATS server publishes each AuthorizationRequest on.
AUTH_CALLOUT_SUBJECT = "$SYS.REQ.USER.AUTH"

#: the default queue group the responder joins, so only ONE responder in the group answers each
#: request when a consumer runs several (e.g. one per pod). Override per deployment.
DEFAULT_AUTH_CALLOUT_QUEUE_GROUP = "auth-callout"

#: default TTL (seconds) for each minted NATS user JWT: the platform's backstop,
#: :data:`~threetears.nats.credential_renewal.PLATFORM_DEFAULT_NATS_USER_JWT_TTL_SECONDS`, and not a
#: second number. The TTL is not how access is taken away -- nats-server closes a connection only at
#: its JWT's ``exp``, and every renewal is a handover a client would rather not make -- so it is long,
#: and a principal that must lose access now has its connection kicked
#: (:func:`threetears.nats.kick_connection`, fed by an :class:`AdmissionRecorder`) and its reconnect
#: refused. It is one number with the renewal side's default because a client that assumed a LONGER
#: lifetime than the one minted would renew after its credential expired, which nats-py treats as a
#: terminal close. A responder given no TTL mints this, or what
#: :data:`~threetears.nats.credential_renewal.NATS_USER_JWT_TTL_ENV` says, exactly as a client reads it.
DEFAULT_NATS_USER_JWT_TTL_SECONDS = PLATFORM_DEFAULT_NATS_USER_JWT_TTL_SECONDS


def _ttl_from_environment() -> int:
    """the TTL a responder given none mints with: the one its clients assume, from the same reading.

    :return: the TTL, in seconds
    :rtype: int
    :raises ValueError: when :data:`~threetears.nats.credential_renewal.NATS_USER_JWT_TTL_ENV` holds no
        positive whole number of seconds. A client reads that as an unknown TTL and only re-checks; a
        responder cannot mint an unknown lifetime, and minting any other would leave the two sides apart
    """
    ttl = nats_user_jwt_ttl_seconds()
    if ttl is None:
        raise ValueError(
            f"{NATS_USER_JWT_TTL_ENV}={os.environ.get(NATS_USER_JWT_TTL_ENV)!r} is not a positive whole number of "
            "seconds, so the auth-callout responder cannot mint the TTL its clients assume; set it to one, or "
            "unset it for the default"
        )
    return ttl


def _renewable_ttl(ttl_seconds: int, *, longest_request_seconds: float) -> int:
    """``ttl_seconds``, once it is known to carry the longest request across a renewal.

    The floor is the client's own judge, :func:`~threetears.nats.credential_renewal.unsafe_renewal_reason`, so the
    responder and its clients cannot disagree on it. A client can only log an unsafe TTL every cycle and run on; a
    responder that mints one cuts every such request off at a renewal, so it refuses to start instead.

    :param ttl_seconds: the TTL the responder would mint
    :ptype ttl_seconds: int
    :param longest_request_seconds: the longest request its clients carry across a renewal
    :ptype longest_request_seconds: float
    :return: ``ttl_seconds``
    :rtype: int
    :raises ValueError: naming the TTL, when it is not positive; naming
        :data:`~threetears.nats.credential_renewal.NATS_USER_JWT_TTL_ENV` and the reason, when it is too short
    """
    if not has_schedulable_ttl(ttl_seconds):
        # the judge below passes a TTL it cannot schedule against, which a client only re-checks; minted, it is a
        # credential expired as it is issued (exp = iat + ttl), and every connection admitted with it dies at once
        raise ValueError(
            f"the auth-callout responder will not mint a TTL of {ttl_seconds!r}s: a credential minted with it is "
            "expired as it is issued; give a positive whole number of seconds"
        )
    unsafe = unsafe_renewal_reason(ttl_seconds, longest_request_seconds=longest_request_seconds)
    if unsafe is not None:
        raise ValueError(f"the auth-callout responder will not mint a TTL no renewal can carry: {unsafe}")
    return ttl_seconds


class AuthAccountKeyError(ValueError):
    """a configured NATS auth-account key is not usable (fail closed).

    Raised at :class:`AuthCalloutResponder` construction (every path) for either bad account-key
    input -- the signing ``account_seed`` (not a usable nkey seed) or the ``issuer_account`` identity
    key (not an account public key) -- so a misconfigured key aborts startup rather than yielding a
    responder that mints unverifiable (server-rejected) responses.
    """


def _validated_seed(account_seed: bytes) -> bytes:
    """the stripped account seed, or raise :class:`AuthAccountKeyError` (validates WITHOUT leaking it)."""
    seed = account_seed.strip()
    try:
        account_public_key(seed)
    except (ValueError, NkeysError) as exc:
        raise AuthAccountKeyError(
            f"NATS auth account signing key is not a usable nkey seed ({type(exc).__name__})"
        ) from None
    return seed


def _validated_issuer_account(issuer_account: str) -> str:
    """the account IDENTITY public key (``A...``), or raise :class:`AuthAccountKeyError`.

    When ``account_seed`` is a subordinate SIGNING key rather than the account's identity key, every
    minted JWT must name the account it belongs to via ``issuer_account`` -- the account's public
    IDENTITY key -- or the NATS server cannot bind the connection to the account and denies it. A
    misconfigured value would therefore fail EVERY connect at runtime; validating it here fails closed
    at construction instead (mirroring :func:`_validated_seed`). Validates the nkey shape the same way
    ``nkeys`` itself does -- base32-decodable with the ACCOUNT prefix byte -- without trusting the input.
    """
    candidate = issuer_account.strip()
    try:
        raw = base64.b32decode(candidate + "=" * (-len(candidate) % 8))
    except binascii.Error, ValueError:
        raise AuthAccountKeyError("NATS issuer_account is not a decodable nkey public key") from None
    # a 32-byte ed25519 account public key encodes to prefix(1) + key(32) + crc(2) = 35 bytes, prefix first.
    if len(raw) != 35 or raw[0] != PREFIX_BYTE_ACCOUNT:
        raise AuthAccountKeyError("NATS issuer_account is not an ACCOUNT public key (expects 'A...')") from None
    return candidate


@dataclass(frozen=True, slots=True)
class ResolvedPrincipal:
    """an authenticated principal the responder mints a user JWT for + a :class:`GrantPolicy` scopes.

    :param conn_id: the AUTHENTICATED id a scoped reply inbox keys on -- from the verified identity,
        NEVER the spoofable connect ``name`` -- so one principal cannot key its inbox onto another's
        subtree and intercept its replies. A :class:`GrantPolicy` typically feeds it to
        :func:`~threetears.nats.inbox_prefix_for`.
    :ptype conn_id: str
    :param name: the human-readable name the minted user JWT carries (for operator visibility).
    :ptype name: str
    :param claims: the resolver->policy payload -- the identity + scoping fields a
        :class:`GrantPolicy` reads to build the allow-list (e.g. a principal kind, a tenant id, an
        agent id). Opaque to the responder; each consumer defines its own shape.
    :ptype claims: Mapping[str, Any]
    """

    conn_id: str
    name: str
    claims: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class PrincipalResolver(Protocol):
    """maps an inbound auth-callout request to an authenticated principal, or denies (fail closed)."""

    async def resolve(self, request: AuthCalloutRequest) -> ResolvedPrincipal | RefusedPrincipal | None:
        """resolve ``request`` to a :class:`ResolvedPrincipal`, or DENY the connection.

        :param request: the decoded AuthorizationRequest (the presented credential + connect opts).
        :ptype request: AuthCalloutRequest
        :return: the authenticated principal; a :class:`RefusedPrincipal` to deny an authenticated
            principal on purpose and tell it why; or ``None`` when nothing is positively
            authenticated.
        :rtype: ResolvedPrincipal | RefusedPrincipal | None
        """
        ...


@runtime_checkable
class GrantPolicy(Protocol):
    """the least-privilege NATS subject allow-list for one resolved principal."""

    def permissions(self, principal: ResolvedPrincipal) -> PrincipalPermissions:
        """the pub/sub allow-list + JetStream resources ``principal`` is scoped to.

        :param principal: the authenticated principal to scope.
        :ptype principal: ResolvedPrincipal
        :return: the resolved allow-list the minted user JWT carries.
        :rtype: PrincipalPermissions
        """
        ...


@runtime_checkable
class AdmissionRecorder(Protocol):
    """keeps what it takes to close an admitted connection later.

    Every admission the responder grants is handed here before the server is answered: the request
    names the connection (:attr:`AuthCalloutRequest.connection`), the principal says whose it is.
    A recorder that raises DENIES the connection -- an admission nobody could revoke would keep
    its credential until the credential expires.
    """

    async def record_admission(self, request: AuthCalloutRequest, principal: ResolvedPrincipal) -> None:
        """record that ``request``'s connection was admitted as ``principal``.

        :param request: the admitted authorization request
        :ptype request: AuthCalloutRequest
        :param principal: the principal it was admitted as
        :ptype principal: ResolvedPrincipal
        :return: nothing
        :rtype: None
        :raises Exception: any failure, which denies the connection
        """
        ...


@dataclass(frozen=True, slots=True)
class AuthCalloutDecision:
    """what the responder answers one authorization request with.

    :param response: the signed AuthorizationResponse JWT (admit, or deny)
    :ptype response: str
    :param refused: the deliberate refusal to tell the principal about, when the resolver refused it
        on purpose; ``None`` for an admit and for any other denial
    :ptype refused: RefusedPrincipal | None
    """

    response: str
    refused: RefusedPrincipal | None = None


class AuthCalloutResponder:
    """answers NATS auth-callout requests by minting per-connection user JWTs from a grant policy.

    :param nc: a connected NATS client that is a member of the system account (so it can subscribe
        ``$SYS.REQ.USER.AUTH``), and that may publish to a refused principal's inbox. Only
        ``subscribe``/``unsubscribe``/``publish_raw_reply``/``publish`` are used.
    :ptype nc: Any
    :param account_seed: the NATS auth-account nkey seed that SIGNS the response + user JWTs. Either
        the account's identity seed, or a subordinate SIGNING seed registered in the account's
        ``signing_keys`` -- in which case pass ``issuer_account`` so the identity seed can stay offline.
    :ptype account_seed: bytes
    :param resolver: the consumer's :class:`PrincipalResolver` ("who is this?").
    :ptype resolver: PrincipalResolver
    :param policy: the consumer's :class:`GrantPolicy` ("what may they do?").
    :ptype policy: GrantPolicy
    :param account_name: the NATS account name minted users are placed in (the user JWT ``aud`` in
        config-mode callout); ``None`` in operator mode (placement follows the issuer).
    :ptype account_name: str | None
    :param issuer_account: the account's public IDENTITY key (``A...``) to stamp on every minted JWT
        when ``account_seed`` is a subordinate SIGNING key distinct from the identity key -- the NATS
        server reads it to bind the connection to the account. OMIT (``None``) when the identity seed
        itself signs. Supplying it lets the root identity seed stay OFFLINE (only the rotatable
        signing seed is deployed), which shrinks the blast radius of a compromised responder host.
    :ptype issuer_account: str | None
    :param queue_group: the callout subscription's queue group (one responder per group answers).
    :ptype queue_group: str
    :param user_jwt_ttl_seconds: TTL on each minted user JWT: the backstop that bounds how long a
        connection keeps its credential when nothing closed it sooner. Taking access away NOW is a
        kick (:func:`threetears.nats.kick_connection`) of the connection the ``admission_recorder``
        recorded, then a refusal of its reconnect. ``None`` (the default) reads it where a client
        reads the TTL it assumes (:func:`~threetears.nats.credential_renewal.nats_user_jwt_ttl_seconds`:
        :data:`~threetears.nats.credential_renewal.NATS_USER_JWT_TTL_ENV`, else
        :data:`DEFAULT_NATS_USER_JWT_TTL_SECONDS`), so with no argument the responder mints exactly what
        its clients schedule their renewals against. A value given here wins. Either way the TTL must carry
        ``longest_request_seconds`` across a renewal, or construction refuses it.
    :ptype user_jwt_ttl_seconds: int | None
    :param longest_request_seconds: the longest request a client of this responder carries across a renewal, as it
        passes to :meth:`~threetears.nats.NatsClient.renew_credential` (the same default,
        :data:`~threetears.nats.SYNC_REPLY_BUDGET_SECONDS`). A TTL at or below it plus
        :data:`~threetears.nats.credential_renewal.REAUTH_MARGIN_SECONDS` is refused at construction
        (:func:`~threetears.nats.credential_renewal.unsafe_renewal_reason`, the client's own judge).
    :ptype longest_request_seconds: float
    :param admission_recorder: records every admission, so its connection can be closed later;
        ``None`` records nothing. A recorder that raises denies the connection
    :ptype admission_recorder: AdmissionRecorder | None
    """

    def __init__(
        self,
        nc: Any,
        *,
        account_seed: bytes,
        resolver: PrincipalResolver,
        policy: GrantPolicy,
        account_name: str | None = None,
        issuer_account: str | None = None,
        queue_group: str = DEFAULT_AUTH_CALLOUT_QUEUE_GROUP,
        user_jwt_ttl_seconds: int | None = None,
        admission_recorder: AdmissionRecorder | None = None,
        longest_request_seconds: float = SYNC_REPLY_BUDGET_SECONDS,
    ) -> None:
        self._nc = nc
        self._account_seed = _validated_seed(account_seed)
        self._resolver = resolver
        self._policy = policy
        self._account_name = account_name
        self._issuer_account = _validated_issuer_account(issuer_account) if issuer_account is not None else None
        self._queue_group = queue_group
        self._ttl_seconds = _renewable_ttl(
            user_jwt_ttl_seconds if user_jwt_ttl_seconds is not None else _ttl_from_environment(),
            longest_request_seconds=longest_request_seconds,
        )
        self._admission_recorder = admission_recorder
        self._subscription: Any = None

    @classmethod
    def from_secret(
        cls,
        account_seed: str | bytes,
        *,
        nc: Any,
        resolver: PrincipalResolver,
        policy: GrantPolicy,
        account_name: str | None = None,
        issuer_account: str | None = None,
        queue_group: str = DEFAULT_AUTH_CALLOUT_QUEUE_GROUP,
        user_jwt_ttl_seconds: int | None = None,
        admission_recorder: AdmissionRecorder | None = None,
        longest_request_seconds: float = SYNC_REPLY_BUDGET_SECONDS,
    ) -> AuthCalloutResponder:
        """build a responder from the account signing seed, FAILING CLOSED on a bad key.

        :param account_seed: the account nkey seed (``SA...``), as ``str`` or ``bytes``; never logged.
        :ptype account_seed: str | bytes
        :param issuer_account: the account's public IDENTITY key (``A...``) when ``account_seed`` is a
            subordinate signing seed; ``None`` when the identity seed signs. See :class:`AuthCalloutResponder`.
        :ptype issuer_account: str | None
        :param admission_recorder: records every admission; see :class:`AuthCalloutResponder`.
        :ptype admission_recorder: AdmissionRecorder | None
        :param longest_request_seconds: the longest request a client carries across a renewal; see
            :class:`AuthCalloutResponder`.
        :ptype longest_request_seconds: float
        :return: a ready responder.
        :rtype: AuthCalloutResponder
        :raises AuthAccountKeyError: when the seed is not a usable NATS account nkey seed, or
            ``issuer_account`` is not an account public key.
        :raises ValueError: when no TTL is given and
            :data:`~threetears.nats.credential_renewal.NATS_USER_JWT_TTL_ENV` holds an unusable value, or when the
            TTL cannot carry ``longest_request_seconds`` across a renewal.
        """
        seed = account_seed.encode("ascii") if isinstance(account_seed, str) else bytes(account_seed)
        # __init__ validates the seed + issuer_account (fail closed) — a str convenience over the same guard.
        return cls(
            nc,
            account_seed=seed,
            resolver=resolver,
            policy=policy,
            account_name=account_name,
            issuer_account=issuer_account,
            queue_group=queue_group,
            user_jwt_ttl_seconds=user_jwt_ttl_seconds,
            admission_recorder=admission_recorder,
            longest_request_seconds=longest_request_seconds,
        )

    async def start(self) -> None:
        """subscribe the auth-callout subject on the system account (in the queue group)."""
        # sender-posture: unauthenticated open H3 -- the request JWT is not verified against the server's key
        self._subscription = await self._nc.subscribe(
            subject=Subject.raw(AUTH_CALLOUT_SUBJECT),
            queue=self._queue_group,
            cb=self.handle_request,
        )
        log.info("auth-callout responder started: subject=%s queue=%s", AUTH_CALLOUT_SUBJECT, self._queue_group)

    async def stop(self) -> None:
        """unsubscribe the auth-callout subject."""
        if self._subscription is not None:
            await self._nc.unsubscribe(self._subscription)
            self._subscription = None

    async def handle_request(self, msg: Any) -> None:
        """decode an AuthorizationRequest, mint the response, and reply on the request's inbox.

        A request without a reply subject, or one we cannot even decode, is left UNANSWERED -- the
        NATS server then times out and denies. (An undecodable request is not ours to answer; a
        malformed one cannot be safely admitted.)

        :param msg: the inbound message; ``data`` is the request JWT, ``reply_subject`` the inbox.
        :ptype msg: Any
        :return: nothing.
        :rtype: None
        """
        if not msg.reply_subject:
            return
        try:
            request = decode_auth_request(bytes(msg.data).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, TypeError) as exc:
            # malformed / non-UTF-8 / absent (``data is None``) payload — not ours to answer.
            log.warning("auth-callout: undecodable request (%s)", type(exc).__name__)
            return
        decision = await self.build_decision(request)
        await self._nc.publish_raw_reply(reply_subject=msg.reply_subject, payload=decision.response.encode("utf-8"))
        if decision.refused is not None:
            await self.publish_refusal(decision.refused)

    async def publish_refusal(self, refused: RefusedPrincipal) -> None:
        """tell a principal refused on purpose why, over the connection it still holds; never raises.

        Published to the principal's own inbox subtree, which its grant always admits. A failure is
        logged and nothing more: the connection is denied either way, and the principal falls back to
        retrying until its current credential expires -- what it does for a refusal it cannot see.

        :param refused: the deliberate refusal
        :ptype refused: RefusedPrincipal
        :return: nothing
        :rtype: None
        """
        try:
            await self._nc.publish(subject=Subjects.credential_refusal(refused.inbox_prefix), message=refused.refusal)
        # NOSILENT: logged; see the docstring for what the principal does without it
        except Exception as exc:  # noqa: BLE001 -- the denial stands whether or not the notice is sent
            contain(
                exc,
                log=log,
                what=(
                    "auth-callout: could not tell a refused principal why "
                    f"(reason={refused.refusal.reason.value} pod_id={refused.refusal.pod_id}): {exc}"
                ),
            )

    async def build_response(self, request: AuthCalloutRequest) -> str:
        """the signed AuthorizationResponse for ``request``; see :meth:`build_decision`.

        :param request: the decoded AuthorizationRequest.
        :ptype request: AuthCalloutRequest
        :return: the signed AuthorizationResponse JWT (admit with a scoped user JWT, or deny).
        :rtype: str
        """
        return (await self.build_decision(request)).response

    async def build_decision(self, request: AuthCalloutRequest) -> AuthCalloutDecision:
        """resolve + authorize the principal, then mint the admit/deny AuthorizationResponse.

        Delegates "who is this?" to the :class:`PrincipalResolver` and "what may they do?" to the
        :class:`GrantPolicy` (via :meth:`_authorize`). ANYTHING short of a fully resolved, granted,
        minted user JWT DENIES (fail closed) with a signed error the server applies.

        ``server_id_value`` is read FIRST and is allowed to propagate: a request with no server id
        cannot be signed a deny (there is no ``aud`` to bind it to), so it is left unanswered and the
        server times out — the only fail-closed option when a deny itself cannot be minted.

        A resolver's deliberate refusal denies with the refusal's reason as the response's error --
        which nats-server logs and does not pass on -- and is returned with the decision so
        :meth:`handle_request` can tell the principal.

        :param request: the decoded AuthorizationRequest.
        :ptype request: AuthCalloutRequest
        :return: the signed response, and the deliberate refusal when there is one
        :rtype: AuthCalloutDecision
        """
        server_id = request.server_id_value
        user_nkey = request.user_nkey
        outcome = await self._authorize(request)
        if isinstance(outcome, str):
            decision = AuthCalloutDecision(
                response=mint_auth_response(
                    account_seed=self._account_seed,
                    server_id=server_id,
                    user_nkey=user_nkey,
                    issuer_account=self._issuer_account,
                    user_jwt=outcome,
                )
            )
        else:
            decision = AuthCalloutDecision(
                response=mint_auth_response(
                    account_seed=self._account_seed,
                    server_id=server_id,
                    user_nkey=user_nkey,
                    issuer_account=self._issuer_account,
                    error=outcome.refusal.reason.value if outcome is not None else "authentication failed",
                ),
                refused=outcome,
            )
        return decision

    async def _authorize(self, request: AuthCalloutRequest) -> str | RefusedPrincipal | None:
        """resolve + grant + mint the scoped user JWT, or DENY: ``None``, or the resolver's refusal.

        The security boundary. The resolver + policy are consumer-supplied code, so ANY exception
        they (or the mint) raise must DENY — never propagate to admit-by-accident or wedge the
        callback. A resolver that returns ``None``, or that raises, both deny; only a fully resolved,
        granted, minted JWT admits.

        :param request: the decoded AuthorizationRequest.
        :ptype request: AuthCalloutRequest
        :return: the minted user JWT to admit with; the resolver's deliberate refusal; or ``None``
            to deny.
        :rtype: str | RefusedPrincipal | None
        """
        try:
            resolved = await self._resolver.resolve(request)
            if resolved is None:
                log.warning("auth-callout: denied -- no principal resolved for the presented credential")
                return None
            if isinstance(resolved, RefusedPrincipal):
                log.warning(
                    "auth-callout: refused on purpose -- reason=%s pod_id=%s",
                    resolved.refusal.reason.value,
                    resolved.refusal.pod_id,
                )
                return resolved
            permissions = self._policy.permissions(resolved)
            user_jwt = mint_user_jwt(
                account_seed=self._account_seed,
                user_public_key=request.user_nkey,
                permissions=permissions,
                name=resolved.name,
                expires_in_seconds=self._ttl_seconds,
                audience=self._account_name,
                issuer_account=self._issuer_account,
            )
        except Exception as exc:  # noqa: BLE001 - auth boundary: any resolver/policy/mint fault denies (fail closed)
            contain(exc, log=log, what=f"auth-callout: denied -- resolve/grant/mint raised ({type(exc).__name__})")
            return None
        if not await self._record(request, resolved):
            return None
        log.info("auth-callout: admitted name=%s conn_id=%s", resolved.name, resolved.conn_id)
        return user_jwt

    async def _record(self, request: AuthCalloutRequest, principal: ResolvedPrincipal) -> bool:
        """hand an admission to the :class:`AdmissionRecorder`, if one is wired; ``False`` denies.

        The recorder is what lets the consumer close this connection later
        (:func:`threetears.nats.kick_connection`), so an admission it could not record is denied
        rather than admitted unreachable: the connection would otherwise hold its credential until
        the credential expires, whatever happens to the principal meanwhile. The denial is not
        deliberate, so nothing is published to the principal; it retries as for any refused connect.

        :param request: the request being admitted
        :ptype request: AuthCalloutRequest
        :param principal: the principal it was admitted as
        :ptype principal: ResolvedPrincipal
        :return: ``True`` when there is no recorder or it recorded the admission
        :rtype: bool
        """
        recorded = True
        if self._admission_recorder is not None:
            try:
                await self._admission_recorder.record_admission(request, principal)
            except Exception as exc:  # noqa: BLE001 - auth boundary: an admission that cannot be recorded is denied (fail closed)
                contain(
                    exc,
                    log=log,
                    what=(
                        f"auth-callout: DENIED name={principal.name} conn_id={principal.conn_id} -- the admission "
                        f"could not be recorded, so the connection could not be closed later: "
                        f"{type(exc).__name__}: {exc}"
                    ),
                    level="error",
                )
                recorded = False
        return recorded
