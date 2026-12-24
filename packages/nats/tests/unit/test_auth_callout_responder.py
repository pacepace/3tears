"""offline contract tests for the generalized NATS auth-callout responder (platform-auth A).

The responder owns the generic loop: subscribe the callout subject, decode the request, delegate
"who is this?" to a :class:`PrincipalResolver` and "what may they do?" to a :class:`GrantPolicy`,
then mint the admit (a scoped user JWT) or the deny response. These drive it with fake resolver /
policy / NATS client and assert the fail-closed contract; the codecs + user-JWT minting are proven
in ``test_auth_callout.py`` / ``test_user_jwt.py``.
"""

from __future__ import annotations

import base64
import inspect
import json
import os
from typing import Any

import nkeys
import pytest

from threetears.nats import NatsClient
from threetears.nats.auth_callout import decode_auth_request
from threetears.nats.auth_callout_responder import (
    AUTH_CALLOUT_SUBJECT,
    AuthAccountKeyError,
    AuthCalloutResponder,
    ResolvedPrincipal,
)
from threetears.nats.credential_renewal import (
    NATS_USER_JWT_TTL_ENV,
    REAUTH_MARGIN_SECONDS,
    nats_user_jwt_ttl_seconds,
    seconds_until_reauth,
    unsafe_renewal_reason,
)
from threetears.nats.subject_permissions import PrincipalPermissions
from threetears.nats.subjects import Subject
from threetears.nats.user_jwt import account_public_key, generate_account_seed


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(seg: str) -> bytes:
    return base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4))


def _request_jwt(*, server_id: str = "NSERVER1", user_nkey: str = "UUSER1", auth_token: str = "tok-1") -> str:
    """a decode-shaped (signature-unverified) AuthorizationRequest JWT."""
    header = _b64url(json.dumps({"typ": "JWT", "alg": "ed25519-nkey"}).encode())
    payload = _b64url(
        json.dumps(
            {
                "nats": {
                    "server_id": {"id": server_id},
                    "user_nkey": user_nkey,
                    "connect_opts": {"auth_token": auth_token, "name": "pod-7"},
                    "client_info": {},
                }
            }
        ).encode()
    )
    return f"{header}.{payload}.{_b64url(b'sig')}"


def _decode_payload(jwt: str) -> dict[str, Any]:
    """the JSON payload of a compact JWT (middle segment); signature not checked."""
    _, payload_seg, _ = jwt.split(".")
    result: dict[str, Any] = json.loads(_b64url_decode(payload_seg))
    return result


def _perms() -> PrincipalPermissions:
    return PrincipalPermissions(
        publish=("scriob.>",),
        subscribe=("scriob.>", "_INBOX_scriob-pod_c1.>"),
        allow_responses=True,
        inbox_prefix="_INBOX_scriob-pod_c1",
    )


# parity-with: threetears.nats.auth_callout_responder.PrincipalResolver
class _FakeResolver:
    def __init__(self, result: ResolvedPrincipal | None) -> None:
        self._result = result
        self.seen: list[Any] = []

    async def resolve(self, request: Any) -> ResolvedPrincipal | None:
        self.seen.append(request)
        return self._result


# parity-with: threetears.nats.auth_callout_responder.GrantPolicy
class _FakePolicy:
    def __init__(self, perms: PrincipalPermissions) -> None:
        self._perms = perms
        self.seen: list[ResolvedPrincipal] = []

    def permissions(self, principal: ResolvedPrincipal) -> PrincipalPermissions:
        self.seen.append(principal)
        return self._perms


# parity-exempt: narrow offline double for the NATS subscription handle; the responder holds it opaquely (unsubscribe target only)
class _FakeSub:
    pass


# parity-exempt: narrow offline double for the NATS wire client, which AuthCalloutResponder types as `nc: Any` (no production protocol to bind)
class _FakeNats:
    def __init__(self) -> None:
        self.subscribed: dict[str, Any] | None = None
        self.unsubscribed: list[Any] = []
        self.replies: list[tuple[str, bytes]] = []
        self._sub = _FakeSub()

    async def subscribe(self, *, subject: Any, queue: str, cb: Any) -> _FakeSub:
        self.subscribed = {"subject": subject, "queue": queue, "cb": cb}
        return self._sub

    async def unsubscribe(self, sub: Any) -> None:
        self.unsubscribed.append(sub)

    async def publish_raw_reply(self, *, reply_subject: str, payload: bytes) -> None:
        self.replies.append((reply_subject, payload))


# parity-exempt: narrow offline double for the raw NATS callout message (data + reply_subject only)
class _FakeMsg:
    def __init__(self, data: bytes, reply_subject: str) -> None:
        self.data = data
        self.reply_subject = reply_subject


def _responder(nc: _FakeNats, *, resolver: Any, policy: Any) -> AuthCalloutResponder:
    return AuthCalloutResponder(
        nc,
        account_seed=generate_account_seed(),
        resolver=resolver,
        policy=policy,
        account_name="SCRIOB",
    )


def _principal() -> ResolvedPrincipal:
    return ResolvedPrincipal(conn_id="c1", name="scriob-pod:c1", claims={"role": "scriob-server-pod"})


async def test_admit_mints_a_scoped_user_jwt_for_the_resolved_principal() -> None:
    """A resolved principal → the response ADMITS with a user JWT scoped by the grant policy."""
    resolver = _FakeResolver(_principal())
    policy = _FakePolicy(_perms())
    responder = _responder(_FakeNats(), resolver=resolver, policy=policy)

    from threetears.nats.auth_callout import decode_auth_request

    request = decode_auth_request(_request_jwt(server_id="NSRV", user_nkey="UME", auth_token="tok"))
    response = await responder.build_response(request)

    payload = _decode_payload(response)
    assert payload["aud"] == "NSRV" and payload["sub"] == "UME", "response is bound to the server + user nkey"
    nats_claim = payload["nats"]
    assert "error" not in nats_claim, "an admit carries no error"
    assert "jwt" in nats_claim, "an admit carries the minted user JWT"
    # the policy scoped the ACTUAL resolved principal; the minted JWT carries its name.
    assert policy.seen == [_principal()], "the grant policy scoped the resolved principal"
    user_payload = _decode_payload(nats_claim["jwt"])
    assert user_payload["sub"] == "UME", "the user JWT is issued for the server-supplied user nkey"
    assert user_payload["name"] == "scriob-pod:c1", "the user JWT carries the principal's name"
    assert user_payload["aud"] == "SCRIOB", "account_name routes to the user JWT aud (config-mode placement)"


async def test_resolver_that_raises_denies_fail_closed() -> None:
    """A resolver that RAISES (a third-party fault) denies with a signed error — never propagates."""

    class _RaisingResolver:
        async def resolve(self, request: Any) -> ResolvedPrincipal | None:
            raise RuntimeError("resolver blew up")

    responder = _responder(_FakeNats(), resolver=_RaisingResolver(), policy=_FakePolicy(_perms()))
    from threetears.nats.auth_callout import decode_auth_request

    request = decode_auth_request(_request_jwt(server_id="NSRV", user_nkey="UME"))
    nats_claim = _decode_payload(await responder.build_response(request))["nats"]
    assert nats_claim.get("error") == "authentication failed", "a resolver fault fails closed to a signed deny"
    assert "jwt" not in nats_claim


async def test_grant_policy_that_raises_denies_fail_closed() -> None:
    """A grant policy that RAISES after a successful resolve still denies (fail closed)."""

    class _RaisingPolicy:
        def permissions(self, principal: ResolvedPrincipal) -> PrincipalPermissions:
            raise RuntimeError("policy blew up")

    responder = _responder(_FakeNats(), resolver=_FakeResolver(_principal()), policy=_RaisingPolicy())
    from threetears.nats.auth_callout import decode_auth_request

    request = decode_auth_request(_request_jwt(server_id="NSRV", user_nkey="UME"))
    nats_claim = _decode_payload(await responder.build_response(request))["nats"]
    assert nats_claim.get("error") == "authentication failed", "a grant/mint fault fails closed to a signed deny"
    assert "jwt" not in nats_claim


async def test_a_request_without_a_server_id_cannot_be_signed_and_is_left_unanswered() -> None:
    """No ``server_id.id`` → no ``aud`` → a deny cannot be signed either, so build_response raises
    (the caller leaves it unanswered; the server times out and denies — the only fail-closed path)."""
    from threetears.nats.auth_callout import AuthCalloutRequest

    request = AuthCalloutRequest(server_id={}, user_nkey="UME", connect_opts={}, client_info={})
    responder = _responder(_FakeNats(), resolver=_FakeResolver(_principal()), policy=_FakePolicy(_perms()))
    with pytest.raises(ValueError):
        await responder.build_response(request)


def test_constructing_with_a_bad_seed_fails_closed_on_every_path() -> None:
    """A garbage seed passed to __init__ directly (not just from_secret) also fails closed."""
    with pytest.raises(AuthAccountKeyError):
        AuthCalloutResponder(
            _FakeNats(),
            account_seed=b"not-a-real-nkey-seed",
            resolver=_FakeResolver(_principal()),
            policy=_FakePolicy(_perms()),
        )


async def test_deny_when_no_principal_resolves_and_policy_is_not_consulted() -> None:
    """An unresolved principal → DENY (fail closed); the grant policy is never asked."""
    resolver = _FakeResolver(None)
    policy = _FakePolicy(_perms())
    responder = _responder(_FakeNats(), resolver=resolver, policy=policy)

    from threetears.nats.auth_callout import decode_auth_request

    request = decode_auth_request(_request_jwt(server_id="NSRV", user_nkey="UME"))
    response = await responder.build_response(request)

    nats_claim = _decode_payload(response)["nats"]
    assert nats_claim.get("error") == "authentication failed", "an unresolved principal is denied"
    assert "jwt" not in nats_claim, "a deny carries no user JWT"
    assert policy.seen == [], "the grant policy is not consulted for a denied connection"


async def test_handle_request_decodes_then_replies_on_the_inbox() -> None:
    """A well-formed request over a reply-subject → the signed response is published on that inbox."""
    nc = _FakeNats()
    responder = _responder(nc, resolver=_FakeResolver(_principal()), policy=_FakePolicy(_perms()))

    await responder.handle_request(_FakeMsg(_request_jwt().encode("utf-8"), reply_subject="_INBOX.reply.1"))

    assert len(nc.replies) == 1
    reply_subject, payload = nc.replies[0]
    assert reply_subject == "_INBOX.reply.1"
    assert "jwt" in _decode_payload(payload.decode("utf-8"))["nats"], "the reply admits the resolved principal"


async def test_handle_request_undecodable_request_is_left_unanswered() -> None:
    """A request we cannot decode is NOT answered — the server times out and denies (fail closed)."""
    nc = _FakeNats()
    resolver = _FakeResolver(_principal())
    responder = _responder(nc, resolver=resolver, policy=_FakePolicy(_perms()))

    await responder.handle_request(_FakeMsg(b"this-is-not-a-jwt", reply_subject="_INBOX.reply.2"))

    assert nc.replies == [], "an undecodable request produces no reply"
    assert resolver.seen == [], "resolution is never attempted on an undecodable request"


async def test_handle_request_without_a_reply_subject_is_ignored() -> None:
    """A request with no reply subject is a no-op (nowhere to answer)."""
    nc = _FakeNats()
    resolver = _FakeResolver(_principal())
    responder = _responder(nc, resolver=resolver, policy=_FakePolicy(_perms()))

    await responder.handle_request(_FakeMsg(_request_jwt().encode("utf-8"), reply_subject=""))

    assert nc.replies == [] and resolver.seen == [], "no reply subject → nothing is done"


async def test_start_subscribes_the_callout_subject_on_the_queue_group_then_stop_unsubscribes() -> None:
    """start() joins the callout subject in the queue group; stop() unsubscribes it."""
    nc = _FakeNats()
    responder = AuthCalloutResponder(
        nc,
        account_seed=generate_account_seed(),
        resolver=_FakeResolver(_principal()),
        policy=_FakePolicy(_perms()),
        queue_group="scriob-auth-callout",
    )

    await responder.start()
    assert nc.subscribed is not None
    assert nc.subscribed["subject"] == Subject.raw(AUTH_CALLOUT_SUBJECT), "subscribes the auth-callout subject"
    assert nc.subscribed["queue"] == "scriob-auth-callout", "joins the configured queue group"
    assert nc.subscribed["cb"] == responder.handle_request, "the callback is the responder's handler"

    await responder.stop()
    assert len(nc.unsubscribed) == 1, "stop() unsubscribes the callout subscription"


def test_from_secret_rejects_a_seed_that_is_not_a_usable_nkey() -> None:
    """A bad account signing key FAILS CLOSED at construction (never mints unverifiable responses)."""
    with pytest.raises(AuthAccountKeyError):
        AuthCalloutResponder.from_secret(
            "not-a-real-nkey-seed",
            nc=_FakeNats(),
            resolver=_FakeResolver(_principal()),
            policy=_FakePolicy(_perms()),
        )


def test_from_secret_accepts_a_valid_account_seed() -> None:
    """A valid account nkey seed builds a ready responder (str or bytes)."""
    responder = AuthCalloutResponder.from_secret(
        generate_account_seed(),
        nc=_FakeNats(),
        resolver=_FakeResolver(_principal()),
        policy=_FakePolicy(_perms()),
        account_name="SCRIOB",
    )
    assert isinstance(responder, AuthCalloutResponder)


# --- issuer_account: signing-key custody (mint with a subordinate key; keep the identity seed offline)


def _account_public_key() -> str:
    """a standalone valid account IDENTITY public key (``A...``), distinct from the signing seed."""
    return account_public_key(generate_account_seed())


def _user_public_key() -> str:
    """a valid USER public key (``U...``) — a WRONG-TYPE key for issuer_account (must be account)."""
    pub = nkeys.from_seed(nkeys.encode_seed(os.urandom(32), nkeys.PREFIX_BYTE_USER)).public_key
    return pub if isinstance(pub, str) else bytes(pub).decode("ascii")


async def test_admit_stamps_issuer_account_on_both_the_response_and_the_user_jwt() -> None:
    """A subordinate SIGNING seed signs, and ``issuer_account`` (the account identity key) is stamped
    on BOTH the auth response and the minted user JWT — the split that lets the identity seed stay
    offline while the server still binds the connection to the account."""
    signing_seed = generate_account_seed()
    identity_pub = _account_public_key()
    responder = AuthCalloutResponder(
        _FakeNats(),
        account_seed=signing_seed,
        resolver=_FakeResolver(_principal()),
        policy=_FakePolicy(_perms()),
        account_name="SCRIOB",
        issuer_account=identity_pub,
    )
    from threetears.nats.auth_callout import decode_auth_request

    request = decode_auth_request(_request_jwt(server_id="NSRV", user_nkey="UME"))
    response_payload = _decode_payload(await responder.build_response(request))

    # signed by the SIGNING key (iss), but names the account via issuer_account — the custody split.
    assert response_payload["iss"] == account_public_key(signing_seed), "response signed by the signing key"
    assert response_payload["iss"] != identity_pub, "the signing key is NOT the identity key"
    assert response_payload["nats"]["issuer_account"] == identity_pub, "response names the account identity"
    user_payload = _decode_payload(response_payload["nats"]["jwt"])
    assert user_payload["iss"] == account_public_key(signing_seed), "user JWT signed by the signing key"
    assert user_payload["nats"]["issuer_account"] == identity_pub, "user JWT names the account identity"


async def test_deny_response_also_carries_issuer_account_when_a_signing_key_signs() -> None:
    """A DENY signed by a signing key must ALSO name the account, or the server rejects the deny
    itself — which would silently break the fail-closed guarantee."""
    responder = AuthCalloutResponder(
        _FakeNats(),
        account_seed=generate_account_seed(),
        resolver=_FakeResolver(None),  # unresolved → deny
        policy=_FakePolicy(_perms()),
        issuer_account=_account_public_key(),
    )
    from threetears.nats.auth_callout import decode_auth_request

    request = decode_auth_request(_request_jwt(server_id="NSRV", user_nkey="UME"))
    nats_claim = _decode_payload(await responder.build_response(request))["nats"]
    assert nats_claim.get("error") == "authentication failed"
    assert "issuer_account" in nats_claim, "the deny response also names the account identity"


async def test_without_issuer_account_no_such_claim_is_stamped() -> None:
    """The default (the identity seed itself signs) omits ``issuer_account`` entirely — the
    unchanged legacy behavior every existing consumer (aibots) relies on."""
    responder = _responder(_FakeNats(), resolver=_FakeResolver(_principal()), policy=_FakePolicy(_perms()))
    from threetears.nats.auth_callout import decode_auth_request

    request = decode_auth_request(_request_jwt(server_id="NSRV", user_nkey="UME"))
    response_payload = _decode_payload(await responder.build_response(request))
    assert "issuer_account" not in response_payload["nats"], "no issuer_account on the response by default"
    user_payload = _decode_payload(response_payload["nats"]["jwt"])
    assert "issuer_account" not in user_payload["nats"], "no issuer_account on the user JWT by default"


async def test_from_secret_threads_issuer_account_through_to_the_mint() -> None:
    """``from_secret`` passes ``issuer_account`` all the way to the minted JWTs (not just construction)."""
    responder = AuthCalloutResponder.from_secret(
        generate_account_seed(),
        nc=_FakeNats(),
        resolver=_FakeResolver(_principal()),
        policy=_FakePolicy(_perms()),
        issuer_account=(identity_pub := _account_public_key()),
    )
    from threetears.nats.auth_callout import decode_auth_request

    request = decode_auth_request(_request_jwt(server_id="NSRV", user_nkey="UME"))
    user_payload = _decode_payload(_decode_payload(await responder.build_response(request))["nats"]["jwt"])
    assert user_payload["nats"]["issuer_account"] == identity_pub


@pytest.mark.parametrize(
    "label",
    ["garbage", "seed", "user_key"],
)
def test_constructing_with_a_bad_issuer_account_fails_closed(label: str) -> None:
    """A malformed / wrong-type ``issuer_account`` fails closed at construction — never mints JWTs the
    server would reject (garbage, an account SEED instead of a public key, or a USER public key)."""
    bad = {
        "garbage": "not-a-real-account-key",
        "seed": generate_account_seed().decode("ascii"),  # an SA... seed, not an A... public key
        "user_key": _user_public_key(),  # a U... key — wrong nkey type
    }[label]
    with pytest.raises(AuthAccountKeyError):
        AuthCalloutResponder(
            _FakeNats(),
            account_seed=generate_account_seed(),
            resolver=_FakeResolver(_principal()),
            policy=_FakePolicy(_perms()),
            issuer_account=bad,
        )


# parity-exempt: narrow offline double for the NATS wire client, extended with the typed publish a deliberate refusal is sent with
class _FakeNatsWithPublish(_FakeNats):
    def __init__(self) -> None:
        super().__init__()
        self.published: list[tuple[Any, Any]] = []

    async def publish(self, *, subject: Any, message: Any) -> None:
        self.published.append((subject, message))


async def test_a_deliberate_refusal_denies_with_its_reason_and_tells_the_principal() -> None:
    """nats-server tells the refused client only "Authorization Violation", so the reason is sent too.

    the denial carries the typed reason as its error (the server logs it), and the refusal itself is
    published to the principal's own inbox subtree, over which the refused pod still listens.
    """
    from threetears.nats.auth_callout import decode_auth_request
    from threetears.nats.credential_refusal import CredentialRefusal, CredentialRefusalReason, RefusedPrincipal

    refusal = CredentialRefusal(reason=CredentialRefusalReason.SUPERSEDED, pod_id="pod-7", identity_generation="g-3")
    resolver = _FakeResolver(RefusedPrincipal(inbox_prefix="_INBOX_agent_pod_a1", refusal=refusal))  # type: ignore[arg-type]
    nc = _FakeNatsWithPublish()
    responder = _responder(nc, resolver=resolver, policy=_FakePolicy(_perms()))

    request_jwt = _request_jwt(server_id="NSRV", user_nkey="UME")
    decision = await responder.build_decision(decode_auth_request(request_jwt))
    nats_claim = _decode_payload(decision.response)["nats"]
    assert nats_claim.get("error") == "superseded", "the deny carries the typed reason, not prose"
    assert "jwt" not in nats_claim

    await responder.handle_request(_FakeMsg(request_jwt.encode(), "_INBOX.srv.1"))
    assert len(nc.replies) == 1, "the server still gets its signed deny"
    assert nc.published == [(Subject.raw("_INBOX_agent_pod_a1.credential-refused"), refusal)]


async def test_an_ordinary_denial_tells_nobody() -> None:
    """a credential nothing authenticates is denied and nothing is published: it names no principal."""
    nc = _FakeNatsWithPublish()
    responder = _responder(nc, resolver=_FakeResolver(None), policy=_FakePolicy(_perms()))

    await responder.handle_request(_FakeMsg(_request_jwt().encode(), "_INBOX.srv.1"))

    assert len(nc.replies) == 1
    assert nc.published == []


# parity-exempt: narrow offline double for the NATS wire client whose publish fails, as a broken connection's does
class _FakeNatsPublishFails(_FakeNats):
    async def publish(self, *, subject: Any, message: Any) -> None:
        raise RuntimeError("nats: connection closed")


async def test_a_refusal_that_cannot_be_sent_never_raises_and_the_denial_still_stands(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """the notice is best-effort: the principal falls back to retrying until its credential expires."""
    from threetears.nats.credential_refusal import CredentialRefusal, CredentialRefusalReason, RefusedPrincipal

    refusal = CredentialRefusal(reason=CredentialRefusalReason.SUPERSEDED, pod_id="pod-7", identity_generation="g-3")
    resolver = _FakeResolver(RefusedPrincipal(inbox_prefix="_INBOX_agent_pod_a1", refusal=refusal))  # type: ignore[arg-type]
    nc = _FakeNatsPublishFails()
    responder = _responder(nc, resolver=resolver, policy=_FakePolicy(_perms()))

    await responder.publish_refusal(RefusedPrincipal(inbox_prefix="_INBOX_agent_pod_a1", refusal=refusal))
    await responder.handle_request(_FakeMsg(_request_jwt().encode(), "_INBOX.srv.1"))

    assert len(nc.replies) == 1, "the server still gets its signed deny"
    assert "could not tell a refused principal why" in caplog.text


# parity-with: threetears.nats.auth_callout_responder.AdmissionRecorder
class _FakeRecorder:
    """records what it is handed, or raises the error it was given."""

    def __init__(self, error: Exception | None = None) -> None:
        self.recorded: list[tuple[Any, ResolvedPrincipal]] = []
        self._error = error

    async def record_admission(self, request: Any, principal: ResolvedPrincipal) -> None:
        if self._error is not None:
            raise self._error
        self.recorded.append((request, principal))


def _recording_responder(recorder: _FakeRecorder, resolver: Any) -> AuthCalloutResponder:
    return AuthCalloutResponder(
        _FakeNats(),
        account_seed=generate_account_seed(),
        resolver=resolver,
        policy=_FakePolicy(_perms()),
        account_name="SCRIOB",
        admission_recorder=recorder,
    )


async def test_an_admission_is_recorded_with_its_request_and_principal() -> None:
    """what it takes to close the connection later is handed over before the server is answered."""
    from threetears.nats.auth_callout import decode_auth_request

    recorder = _FakeRecorder()
    responder = _recording_responder(recorder, _FakeResolver(_principal()))
    request = decode_auth_request(_request_jwt(server_id="NSRV", user_nkey="UME"))

    nats_claim = _decode_payload(await responder.build_response(request))["nats"]

    assert "jwt" in nats_claim
    assert recorder.recorded == [(request, _principal())]


async def test_an_admission_that_cannot_be_recorded_is_denied() -> None:
    """a connection nobody could close later is refused rather than admitted unreachable."""
    from threetears.nats.auth_callout import decode_auth_request

    recorder = _FakeRecorder(error=RuntimeError("the store is down"))
    responder = _recording_responder(recorder, _FakeResolver(_principal()))
    request = decode_auth_request(_request_jwt(server_id="NSRV", user_nkey="UME"))

    decision = await responder.build_decision(request)

    nats_claim = _decode_payload(decision.response)["nats"]
    assert nats_claim.get("error") == "authentication failed"
    assert "jwt" not in nats_claim
    assert decision.refused is None, "an unrecorded admission is not a deliberate refusal: nothing is published"


async def test_a_denied_connection_is_never_recorded() -> None:
    """only admissions are recorded: a denial has no connection to close."""
    from threetears.nats.auth_callout import decode_auth_request

    recorder = _FakeRecorder()
    responder = _recording_responder(recorder, _FakeResolver(None))
    request = decode_auth_request(_request_jwt(server_id="NSRV", user_nkey="UME"))

    await responder.build_response(request)

    assert recorder.recorded == []


class TestTheMintedTtlIsTheOneTheClientAssumes:
    """with no TTL given, the responder reads the same variable, through the same reading, as a client's renewal
    loop, so one setting keeps the minted ``exp`` and the client's renewal cadence together."""

    @staticmethod
    async def _minted_ttl(responder: AuthCalloutResponder) -> int:
        request = decode_auth_request(_request_jwt())
        user = _decode_payload(_decode_payload(await responder.build_response(request))["nats"]["jwt"])
        return int(user["exp"]) - int(user["iat"])

    async def test_one_value_reaches_the_minted_exp_and_the_clients_renewal_cadence(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("THREETEARS_NATS_USER_JWT_TTL_SECONDS", "600")
        responder = _responder(_FakeNats(), resolver=_FakeResolver(_principal()), policy=_FakePolicy(_perms()))

        minted = await self._minted_ttl(responder)
        # the client's renew_credential schedules against nats_user_jwt_ttl_seconds unless told otherwise
        client_ttl_source = inspect.signature(NatsClient.renew_credential).parameters["ttl_seconds"].default
        assumed = client_ttl_source()

        assert client_ttl_source is nats_user_jwt_ttl_seconds
        assert minted == assumed == 600
        assert seconds_until_reauth(assumed, longest_request_seconds=30.0) == 600 - REAUTH_MARGIN_SECONDS - 30.0

    async def test_unset_mints_the_platform_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(NATS_USER_JWT_TTL_ENV, raising=False)
        responder = _responder(_FakeNats(), resolver=_FakeResolver(_principal()), policy=_FakePolicy(_perms()))

        assert await self._minted_ttl(responder) == 86_400

    async def test_a_ttl_given_wins_over_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(NATS_USER_JWT_TTL_ENV, "600")
        responder = AuthCalloutResponder(
            _FakeNats(),
            account_seed=generate_account_seed(),
            resolver=_FakeResolver(_principal()),
            policy=_FakePolicy(_perms()),
            account_name="SCRIOB",
            user_jwt_ttl_seconds=900,
        )

        assert await self._minted_ttl(responder) == 900

    @pytest.mark.parametrize("raw", ["0", "-30", "not-a-number"])
    def test_an_unusable_value_is_refused_at_construction_naming_the_variable(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        """a client reads it as an unknown TTL and only re-checks; a responder cannot mint an unknown lifetime,
        and minting any other would leave it apart from its clients."""
        monkeypatch.setenv(NATS_USER_JWT_TTL_ENV, raw)

        with pytest.raises(ValueError, match="THREETEARS_NATS_USER_JWT_TTL_SECONDS"):
            _responder(_FakeNats(), resolver=_FakeResolver(_principal()), policy=_FakePolicy(_perms()))
        with pytest.raises(ValueError, match="THREETEARS_NATS_USER_JWT_TTL_SECONDS"):
            AuthCalloutResponder.from_secret(
                generate_account_seed(), nc=_FakeNats(), resolver=_FakeResolver(None), policy=_FakePolicy(_perms())
            )


class TestTheResponderRefusesATtlNoRenewalCanCarry:
    """the floor is the client's own judge (:func:`unsafe_renewal_reason`), applied once at construction: a TTL at
    or below the longest request plus :data:`REAUTH_MARGIN_SECONDS` would cut that request off at a renewal, and
    the client could only log it every cycle while running on."""

    @staticmethod
    def _build(ttl: int | None = None, *, longest_request_seconds: float | None = None) -> AuthCalloutResponder:
        """a responder minting ``ttl``; ``longest_request_seconds`` is left to its default when ``None``."""
        resolver, policy, seed = _FakeResolver(_principal()), _FakePolicy(_perms()), generate_account_seed()
        return (
            AuthCalloutResponder(
                _FakeNats(), account_seed=seed, resolver=resolver, policy=policy, user_jwt_ttl_seconds=ttl
            )
            if longest_request_seconds is None
            else AuthCalloutResponder(
                _FakeNats(),
                account_seed=seed,
                resolver=resolver,
                policy=policy,
                user_jwt_ttl_seconds=ttl,
                longest_request_seconds=longest_request_seconds,
            )
        )

    def test_the_last_unsafe_ttl_is_refused_naming_the_variable_and_the_reason(self) -> None:
        assert REAUTH_MARGIN_SECONDS + 120 == 210, "the boundary below assumes today's margin"
        with pytest.raises(ValueError, match="THREETEARS_NATS_USER_JWT_TTL_SECONDS") as refused:
            self._build(210, longest_request_seconds=120.0)

        reason = unsafe_renewal_reason(210, longest_request_seconds=120.0)
        assert reason is not None and reason in str(refused.value)

    def test_the_first_safe_ttl_is_accepted(self) -> None:
        self._build(211, longest_request_seconds=120.0)

    @pytest.mark.parametrize("ttl", [0, -1])
    def test_a_ttl_that_is_not_positive_is_refused_naming_it(self, ttl: int) -> None:
        """the judge passes a TTL it cannot schedule against, and a client only re-checks one; minted, it is a
        credential expired as it is issued, so every connection the responder admits would die at once."""
        with pytest.raises(ValueError, match=rf"will not mint a TTL of {ttl}s"):
            self._build(ttl, longest_request_seconds=0.0)

    def test_the_longest_request_defaults_to_the_clients_own(self) -> None:
        """the client's ``renew_credential`` and the responder default to the same synchronous reply budget."""
        client_default = inspect.signature(NatsClient.renew_credential).parameters["longest_request_seconds"].default
        responder_default = inspect.signature(AuthCalloutResponder).parameters["longest_request_seconds"].default

        assert responder_default == client_default
        with pytest.raises(ValueError, match="THREETEARS_NATS_USER_JWT_TTL_SECONDS"):
            self._build(int(REAUTH_MARGIN_SECONDS + client_default))
        self._build(int(REAUTH_MARGIN_SECONDS + client_default) + 1)

    def test_the_environment_reading_is_judged_the_same_way(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(NATS_USER_JWT_TTL_ENV, "210")
        with pytest.raises(ValueError, match="THREETEARS_NATS_USER_JWT_TTL_SECONDS"):
            self._build(longest_request_seconds=120.0)
        with pytest.raises(ValueError, match="THREETEARS_NATS_USER_JWT_TTL_SECONDS"):
            AuthCalloutResponder.from_secret(
                generate_account_seed(),
                nc=_FakeNats(),
                resolver=_FakeResolver(None),
                policy=_FakePolicy(_perms()),
                longest_request_seconds=120.0,
            )

        monkeypatch.setenv(NATS_USER_JWT_TTL_ENV, "211")
        self._build(longest_request_seconds=120.0)

    def test_the_platform_default_is_accepted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(NATS_USER_JWT_TTL_ENV, raising=False)
        self._build()
        self._build(86_400, longest_request_seconds=120.0)
