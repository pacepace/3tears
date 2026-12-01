"""Session token claims, signing, and verification."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import itertools
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jwt.algorithms import ECAlgorithm

from threetears.core.security.identity_token import build_jwks
from threetears.iam.tokens import (
    BASE_CLAIMS,
    FORBIDDEN_CLAIMS,
    KNOWN_CLAIMS,
    Ed25519JwksVerifier,
    Ed25519Signer,
    HmacSigner,
    HmacVerifier,
    SessionClaims,
    TokenError,
    TokenPair,
    TokenType,
    mint_session_token,
    mint_token_pair,
    new_session_id,
    new_token_id,
    sole_audience,
    verify_session_token,
)

_ISSUER = "https://issuer.example"
_AUDIENCE = "platform:internal"
_SECRET = "a" * 48


@pytest.fixture
def signing_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@pytest.fixture
def ed_signer(signing_key: Ed25519PrivateKey) -> Ed25519Signer:
    return Ed25519Signer(signing_key, kid="key-1")


@pytest.fixture
def ed_verifier(signing_key: Ed25519PrivateKey) -> Ed25519JwksVerifier:
    return Ed25519JwksVerifier(
        jwks=build_jwks({"key-1": signing_key.public_key()}),
        issuer=_ISSUER,
        audience=_AUDIENCE,
    )


def _claims(**overrides: object) -> SessionClaims:
    now = int(datetime.now(UTC).timestamp())
    base: dict[str, object] = {
        "sub": "user-1",
        "sid": new_session_id(),
        "jti": "token-1",
        "iss": _ISSUER,
        "aud": (_AUDIENCE,),
        "iat": now,
        "exp": now + 900,
        "type": TokenType.ACCESS,
        "auth_time": now,
        "step_up_window": 300,
        "session_started_at": now,
    }
    base.update(overrides)
    return SessionClaims(**base)  # type: ignore[arg-type]


def _wire_payload(claims: SessionClaims, **extra: object) -> dict[str, object]:
    """The on-the-wire claim mapping, for tests that must forge a token by hand."""
    return {
        "sub": claims.sub,
        "sid": claims.sid,
        "jti": claims.jti,
        "iss": claims.iss,
        "aud": claims.aud[0],
        "iat": claims.iat,
        "exp": claims.exp,
        "type": claims.type.value,
        "auth_time": claims.auth_time,
        "step_up_window": claims.step_up_window,
        "session_started_at": claims.session_started_at,
        **extra,
    }


def test_eddsa_round_trip(ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier) -> None:
    claims = _claims(customer_id="tenant-1")
    verified = verify_session_token(
        mint_session_token(claims, signer=ed_signer), verifier=ed_verifier, expected_type=TokenType.ACCESS
    )
    assert verified.sub == "user-1"
    assert verified.customer_id == "tenant-1"
    assert verified.aud == (_AUDIENCE,)
    assert verified.type is TokenType.ACCESS


def test_hs256_round_trip() -> None:
    signer = HmacSigner(_SECRET)
    verifier = HmacVerifier(_SECRET, issuer=_ISSUER, audience=_AUDIENCE)
    verified = verify_session_token(
        mint_session_token(_claims(), signer=signer), verifier=verifier, expected_type=TokenType.ACCESS
    )
    assert verified.sub == "user-1"


def test_both_schemes_produce_the_same_claims(ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier) -> None:
    # The signing choice must change the signature and nothing else, or the two paths drift
    # into different security postures.
    claims = _claims(customer_id="tenant-1", act="admin-1", act_reason="support")
    hmac_verifier = HmacVerifier(_SECRET, issuer=_ISSUER, audience=_AUDIENCE)
    from_ed = verify_session_token(
        mint_session_token(claims, signer=ed_signer), verifier=ed_verifier, expected_type=TokenType.ACCESS
    )
    from_hs = verify_session_token(
        mint_session_token(claims, signer=HmacSigner(_SECRET)), verifier=hmac_verifier, expected_type=TokenType.ACCESS
    )
    assert from_ed == from_hs


def test_impersonation_claims_survive_the_round_trip(
    ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier
) -> None:
    claims = _claims(act="admin-1", act_reason="impersonation", act_restriction="view")
    verified = verify_session_token(
        mint_session_token(claims, signer=ed_signer), verifier=ed_verifier, expected_type=TokenType.ACCESS
    )
    assert verified.is_impersonation
    assert verified.act == "admin-1"
    assert verified.act_restriction == "view"
    # sub stays the impersonated subject so downstream checks see the session as the user does.
    assert verified.sub == "user-1"


def test_a_plain_token_is_not_an_impersonation(ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier) -> None:
    verified = verify_session_token(
        mint_session_token(_claims(), signer=ed_signer), verifier=ed_verifier, expected_type=TokenType.ACCESS
    )
    assert not verified.is_impersonation
    assert verified.act is None


def test_dpop_binding_survives_the_round_trip(ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier) -> None:
    verified = verify_session_token(
        mint_session_token(_claims(cnf="thumbprint-value"), signer=ed_signer),
        verifier=ed_verifier,
        expected_type=TokenType.ACCESS,
    )
    assert verified.cnf == "thumbprint-value"


def test_tampered_token_is_rejected(ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier) -> None:
    token = mint_session_token(_claims(), signer=ed_signer)
    header, payload, signature = token.split(".")
    # Flip a bit in R, the signature's first byte. Overwriting the base64url tail is not always a change: the last
    # characters can encode only zero bits, since S < 2**253 keeps the final byte's top bits clear.
    raw = bytearray(base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)))
    raw[0] ^= 0x01
    tampered = base64.urlsafe_b64encode(bytes(raw)).rstrip(b"=").decode()
    assert tampered != signature
    with pytest.raises(TokenError):
        verify_session_token(f"{header}.{payload}.{tampered}", verifier=ed_verifier, expected_type=TokenType.ACCESS)


def test_expired_token_is_rejected(ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier) -> None:
    past = int((datetime.now(UTC) - timedelta(hours=2)).timestamp())
    with pytest.raises(TokenError):
        verify_session_token(
            mint_session_token(_claims(iat=past, exp=past + 60), signer=ed_signer),
            verifier=ed_verifier,
            expected_type=TokenType.ACCESS,
        )


def test_wrong_issuer_is_rejected(ed_signer: Ed25519Signer, signing_key: Ed25519PrivateKey) -> None:
    verifier = Ed25519JwksVerifier(
        jwks=build_jwks({"key-1": signing_key.public_key()}),
        issuer="https://somewhere-else.example",
        audience=_AUDIENCE,
    )
    with pytest.raises(TokenError):
        verify_session_token(
            mint_session_token(_claims(), signer=ed_signer), verifier=verifier, expected_type=TokenType.ACCESS
        )


def test_wrong_audience_is_rejected(ed_signer: Ed25519Signer, signing_key: Ed25519PrivateKey) -> None:
    # The check that stops a token which has legitimately left one trust boundary from being
    # accepted at another.
    verifier = Ed25519JwksVerifier(
        jwks=build_jwks({"key-1": signing_key.public_key()}),
        issuer=_ISSUER,
        audience="platform:external",
    )
    with pytest.raises(TokenError):
        verify_session_token(
            mint_session_token(_claims(), signer=ed_signer), verifier=verifier, expected_type=TokenType.ACCESS
        )


def test_unknown_kid_is_rejected(ed_signer: Ed25519Signer) -> None:
    other = Ed25519PrivateKey.generate()
    verifier = Ed25519JwksVerifier(jwks=build_jwks({"key-2": other.public_key()}), issuer=_ISSUER, audience=_AUDIENCE)
    with pytest.raises(TokenError, match="no JWKS key matches"):
        verify_session_token(
            mint_session_token(_claims(), signer=ed_signer), verifier=verifier, expected_type=TokenType.ACCESS
        )


def test_empty_jwks_fails_closed(ed_signer: Ed25519Signer) -> None:
    # The normal state of a verifier whose key set has not warmed yet: reject, and say so.
    verifier = Ed25519JwksVerifier(jwks={"keys": []}, issuer=_ISSUER, audience=_AUDIENCE)
    with pytest.raises(TokenError, match="no keys"):
        verify_session_token(
            mint_session_token(_claims(), signer=ed_signer), verifier=verifier, expected_type=TokenType.ACCESS
        )


def test_alg_none_is_rejected(ed_verifier: Ed25519JwksVerifier) -> None:
    # The classic unsigned-token attack.
    unsigned = jwt.encode(_wire_payload(_claims()), key="", algorithm="none")
    with pytest.raises(TokenError, match="only EdDSA is accepted"):
        verify_session_token(unsigned, verifier=ed_verifier, expected_type=TokenType.ACCESS)


def test_hs256_token_is_rejected_by_the_eddsa_verifier(ed_verifier: Ed25519JwksVerifier) -> None:
    # Algorithm confusion: the header must not get to choose how verification happens.
    token = mint_session_token(_claims(), signer=HmacSigner(_SECRET))
    with pytest.raises(TokenError, match="only EdDSA is accepted"):
        verify_session_token(token, verifier=ed_verifier, expected_type=TokenType.ACCESS)


def test_eddsa_token_is_rejected_by_the_hs256_verifier(ed_signer: Ed25519Signer) -> None:
    verifier = HmacVerifier(_SECRET, issuer=_ISSUER, audience=_AUDIENCE)
    with pytest.raises(TokenError, match="only HS256 is accepted"):
        verify_session_token(
            mint_session_token(_claims(), signer=ed_signer), verifier=verifier, expected_type=TokenType.ACCESS
        )


def test_a_smuggled_role_claim_is_rejected(signing_key: Ed25519PrivateKey, ed_verifier: Ed25519JwksVerifier) -> None:
    # The invariant that makes "identity only" enforceable rather than aspirational.
    payload = _wire_payload(_claims(), role="platform-admin")
    smuggled = jwt.encode(payload, key=signing_key, algorithm="EdDSA", headers={"kid": "key-1"})
    with pytest.raises(TokenError, match="forbidden claims"):
        verify_session_token(smuggled, verifier=ed_verifier, expected_type=TokenType.ACCESS)


def test_type_confusion_is_rejected(ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier) -> None:
    # A refresh token accepted where an access token was expected is an escalation: refresh
    # tokens live far longer and are handled far more casually.
    refresh = mint_session_token(_claims(type=TokenType.REFRESH), signer=ed_signer)
    with pytest.raises(TokenError, match="expected a access token"):
        verify_session_token(refresh, verifier=ed_verifier, expected_type=TokenType.ACCESS)


def test_mint_rejects_an_empty_audience(ed_signer: Ed25519Signer) -> None:
    # An empty audience encodes as `"aud": []`, which no verifier can ever match -- a token
    # broken on arrival. Refuse to mint it rather than shipping it.
    with pytest.raises(TokenError, match="audience"):
        mint_session_token(_claims(aud=()), signer=ed_signer)


def test_signers_reject_empty_key_material(signing_key: Ed25519PrivateKey) -> None:
    with pytest.raises(TokenError, match="kid"):
        Ed25519Signer(signing_key, kid="")
    with pytest.raises(TokenError, match="secret"):
        HmacSigner("")


def test_token_pair_shares_a_session_and_differs_by_type(
    ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier
) -> None:
    pair = mint_token_pair(
        subject="user-1",
        session_id=new_session_id(),
        issuer=_ISSUER,
        audience=_AUDIENCE,
        signer=ed_signer,
        step_up_window=300,
    )
    access = verify_session_token(pair.access_token, verifier=ed_verifier, expected_type=TokenType.ACCESS)
    refresh = verify_session_token(pair.refresh_token, verifier=ed_verifier, expected_type=TokenType.REFRESH)
    assert access.sid == refresh.sid
    assert access.auth_time == refresh.auth_time
    assert access.session_started_at == refresh.session_started_at
    # Distinct jti: rotation marks the refresh token used, which needs its own identifier.
    assert access.jti != refresh.jti
    assert refresh.exp > access.exp


def test_a_pair_minted_with_cnf_binds_both_halves(ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier) -> None:
    # Bind-at-issuance rests on this: rotation refuses any refresh token without a cnf, so
    # the pair minted at login must carry the binding on BOTH tokens, not only the access
    # half whose claims the pair happens to expose.
    pair = mint_token_pair(
        subject="user-1",
        session_id=new_session_id(),
        issuer=_ISSUER,
        audience=_AUDIENCE,
        signer=ed_signer,
        cnf="thumbprint-value",
    )
    access = verify_session_token(pair.access_token, verifier=ed_verifier, expected_type=TokenType.ACCESS)
    refresh = verify_session_token(pair.refresh_token, verifier=ed_verifier, expected_type=TokenType.REFRESH)
    assert access.cnf == "thumbprint-value"
    assert refresh.cnf == "thumbprint-value"
    # On the wire the binding is RFC 7800's confirmation claim: {"cnf": {"jkt": ...}}.
    for token in (pair.access_token, pair.refresh_token):
        payload = jwt.decode(token, options={"verify_signature": False})
        assert payload["cnf"] == {"jkt": "thumbprint-value"}


def test_token_pair_defaults_auth_time_and_session_start_to_now(ed_signer: Ed25519Signer) -> None:
    pair = mint_token_pair(
        subject="user-1", session_id=new_session_id(), issuer=_ISSUER, audience=_AUDIENCE, signer=ed_signer
    )
    assert pair.claims.auth_time == pair.claims.iat
    assert pair.claims.session_started_at == pair.claims.iat


def test_token_pair_carries_a_supplied_auth_time_forward(ed_signer: Ed25519Signer) -> None:
    # What a rotation must do: a refresh moves iat and must NOT move auth_time, or every
    # refresh silently re-satisfies step-up.
    original = int(datetime.now(UTC).timestamp()) - 3600
    pair = mint_token_pair(
        subject="user-1",
        session_id=new_session_id(),
        issuer=_ISSUER,
        audience=_AUDIENCE,
        signer=ed_signer,
        auth_time=original,
        session_started_at=original,
    )
    assert pair.claims.auth_time == original
    assert pair.claims.iat > original


def test_a_token_may_not_name_several_audiences(ed_signer: Ed25519Signer, signing_key: Ed25519PrivateKey) -> None:
    """One audience per token, refused at BOTH ends.

    This replaces a test that asserted the opposite. An audience says which side of a trust
    boundary a credential belongs to, so a token naming two is valid on both at once and this
    model has no meaning for it. PyJWT cannot refuse it -- it matches on INTERSECTION, so
    `aud: [internal, external]` satisfies a verifier accepting only `internal`, which is how a
    token that has left the platform comes back in. Both consumers of this package had
    independently reimplemented the refusal, each documenting the same reasoning; it belongs
    here instead.

    A VERIFIER may still accept several audiences -- one verifier serving several boundaries.
    The rule is about what a single token may claim.
    """
    with pytest.raises(TokenError, match="exactly one audience"):
        mint_session_token(_claims(aud=("platform:internal", "platform:external")), signer=ed_signer)

    # And refused on the way in, for a token some other minter produced.
    verifier = Ed25519JwksVerifier(
        jwks=build_jwks({"key-1": signing_key.public_key()}),
        issuer=_ISSUER,
        audience=["platform:internal", "platform:external"],
    )
    forged = ed_signer.sign({**_wire_payload(_claims()), "aud": ["platform:internal", "platform:external"]})
    with pytest.raises(TokenError, match="exactly one audience"):
        verify_session_token(forged, verifier=verifier, expected_type=TokenType.ACCESS)


def test_a_verifier_may_still_accept_several_audiences(
    ed_signer: Ed25519Signer, signing_key: Ed25519PrivateKey
) -> None:
    """The distinction the rule above turns on: the verifier's set, not the token's claim."""
    verifier = Ed25519JwksVerifier(
        jwks=build_jwks({"key-1": signing_key.public_key()}),
        issuer=_ISSUER,
        audience=["platform:internal", "platform:external"],
    )
    token = mint_session_token(_claims(aud=("platform:external",)), signer=ed_signer)

    assert sole_audience(verify_session_token(token, verifier=verifier, expected_type=TokenType.ACCESS)) == (
        "platform:external"
    )


def test_error_never_leaks_the_token(ed_signer: Ed25519Signer, signing_key: Ed25519PrivateKey) -> None:
    verifier = Ed25519JwksVerifier(
        jwks=build_jwks({"key-1": signing_key.public_key()}), issuer="other", audience=_AUDIENCE
    )
    token = mint_session_token(_claims(), signer=ed_signer)
    with pytest.raises(TokenError) as excinfo:
        verify_session_token(token, verifier=verifier, expected_type=TokenType.ACCESS)
    assert token not in str(excinfo.value)


@pytest.mark.parametrize("missing", sorted(BASE_CLAIMS))
def test_missing_required_claim_is_rejected(
    signing_key: Ed25519PrivateKey, ed_verifier: Ed25519JwksVerifier, missing: str
) -> None:
    """Every base claim is load-bearing: a token missing any one of them is rejected rather
    than verified with a hole in it."""
    payload = _wire_payload(_claims())
    del payload[missing]
    token = jwt.encode(payload, key=signing_key, algorithm="EdDSA", headers={"kid": "key-1"})
    with pytest.raises(TokenError):
        verify_session_token(token, verifier=ed_verifier, expected_type=TokenType.ACCESS)


def test_unrecognized_token_type_is_rejected(signing_key: Ed25519PrivateKey, ed_verifier: Ed25519JwksVerifier) -> None:
    """A `type` outside the enum is refused, not coerced to a default."""
    payload = _wire_payload(_claims(), type="not-a-real-type")
    token = jwt.encode(payload, key=signing_key, algorithm="EdDSA", headers={"kid": "key-1"})
    with pytest.raises(TokenError, match="unrecognized token type"):
        verify_session_token(token, verifier=ed_verifier, expected_type=TokenType.ACCESS)


def test_jwks_entry_that_is_not_ed25519_is_rejected(ed_signer: Ed25519Signer) -> None:
    """The kid matches but the key is EC. Verifying against it anyway would mean the key
    type came from the JWKS rather than from this module's pin."""
    token = mint_session_token(_claims(), signer=ed_signer)
    ec_jwk = ECAlgorithm.to_jwk(ec.generate_private_key(ec.SECP256R1()).public_key(), as_dict=True)
    ec_jwk["kid"] = "key-1"
    verifier = Ed25519JwksVerifier(jwks={"keys": [ec_jwk]}, issuer=_ISSUER, audience=_AUDIENCE)
    with pytest.raises(TokenError, match="not an Ed25519 public key"):
        verify_session_token(token, verifier=verifier, expected_type=TokenType.ACCESS)


@pytest.mark.parametrize("bad_jwks", [{"keys": []}, {"no_keys": 1}, []])
def test_malformed_or_empty_jwks_fails_closed(ed_signer: Ed25519Signer, bad_jwks: object) -> None:
    """A JWKS that is empty, shaped wrong, or not a mapping at all denies rather than
    crashing -- the normal state of a verifier whose key set has not warmed yet."""
    token = mint_session_token(_claims(), signer=ed_signer)
    verifier = Ed25519JwksVerifier(jwks=bad_jwks, issuer=_ISSUER, audience=_AUDIENCE)  # type: ignore[arg-type]
    with pytest.raises(TokenError):
        verify_session_token(token, verifier=verifier, expected_type=TokenType.ACCESS)


def test_sole_audience_returns_the_single_value() -> None:
    assert sole_audience(_claims()) == _AUDIENCE


@pytest.mark.parametrize("audience", [("a", "b"), ("a", "b", "c")])
def test_sole_audience_refuses_a_multi_valued_audience(audience: tuple[str, ...]) -> None:
    """A token claiming two boundaries is usable on either side of the split the claim
    exists to enforce."""
    with pytest.raises(TokenError, match="exactly one audience"):
        sole_audience(_claims(aud=audience))


class TestIdentityOnlyIsEnforcedAsymmetrically:
    """Mint pins the claim set exactly; verify refuses only what is dangerous.

    Verification sees payloads minted by peers that may run a different version of this
    package. Refusing everything unrecognized there made adding one identity claim a
    fleet-wide flag day -- the older side rejects every token the newer side issues, total
    rather than partial. Refusing the authorization-shaped names keeps the property that
    matters: a grant cannot be smuggled past a verifier, including by a second legitimate
    signer inside the platform, which is the case the signature check cannot catch.
    """

    @pytest.mark.parametrize("claim", ["role", "roles", "scope", "scp", "groups", "permissions", "is_admin"])
    def test_an_authorization_claim_is_refused(
        self, claim: str, ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier
    ) -> None:
        """The property the module docstring promises, held at the verification boundary."""
        token = ed_signer.sign(_wire_payload(_claims(), **{claim: "anything"}))

        with pytest.raises(TokenError, match="forbidden"):
            verify_session_token(token, verifier=ed_verifier, expected_type=TokenType.ACCESS)

    def test_every_forbidden_name_is_refused(self, ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier) -> None:
        """Membership implies proof: no name sits in the set untested."""
        for claim in sorted(FORBIDDEN_CLAIMS):
            token = ed_signer.sign(_wire_payload(_claims(), **{claim: "anything"}))
            with pytest.raises(TokenError, match="forbidden"):
                verify_session_token(token, verifier=ed_verifier, expected_type=TokenType.ACCESS)

    def test_an_unrecognized_identity_claim_verifies(
        self, ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier
    ) -> None:
        """A newer peer's benign claim must not 401 every request an older peer sees."""
        token = ed_signer.sign(_wire_payload(_claims(), locale="en-IE"))

        claims = verify_session_token(token, verifier=ed_verifier, expected_type=TokenType.ACCESS)

        assert claims.sub == "user-1"

    def test_an_unrecognized_claim_reaches_no_field(
        self, ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier
    ) -> None:
        """Ignored means ignored -- it is readable nowhere on the returned claims."""
        token = ed_signer.sign(_wire_payload(_claims(), locale="en-IE"))

        claims = verify_session_token(token, verifier=ed_verifier, expected_type=TokenType.ACCESS)

        assert not hasattr(claims, "locale")

    def test_every_claims_field_is_a_known_claim(self) -> None:
        """What mint's exact-set guard exists to catch: a field added without a claim name.

        The guard itself is unreachable through the public API by design -- mint assembles
        the payload from :class:`SessionClaims`, so it can only fire if that class gains a
        field this module was never taught to encode. Asserting the correspondence directly
        is what actually protects against that, and it fails at the moment the field is
        added rather than the first time someone mints.
        """
        fields = {f.name for f in dataclasses.fields(SessionClaims)}
        assert fields <= KNOWN_CLAIMS

    def test_forbidden_and_known_sets_do_not_overlap(self) -> None:
        """A name in both would make a legitimate claim unverifiable -- and is a typo."""
        assert not (FORBIDDEN_CLAIMS & KNOWN_CLAIMS)


# -- caller-supplied clock and entropy -------------------------------------------------------

_FIXED = datetime(2026, 11, 29, 12, 0, 0, 123000, tzinfo=UTC)
_FIXED_MILLIS = int(_FIXED.timestamp() * 1000)


def _byte_stream(seed: bytes = b"sign-in") -> Callable[[int], bytes]:
    """A repeatable byte source standing in for a host's own id source.

    A hash of a seed and a counter rather than a seeded ``random.Random``: a seeded generator is
    still a random draw to a recorder deciding whether a test's result may be reused, and the
    point of the seam is that the caller's test makes none.
    """
    counter = itertools.count()
    return lambda count: hashlib.shake_256(seed + next(counter).to_bytes(8)).digest(count)


def _uuid7_millis(value: str) -> int:
    """The time field of ``value``, after asserting it is an RFC 9562 uuid7."""
    parsed = UUID(value)
    assert parsed.version == 7
    assert parsed.variant == "specified in RFC 4122"
    return parsed.int >> 80


def test_a_default_session_id_is_a_fresh_uuid7() -> None:
    ids = {new_session_id() for _ in range(20)}
    assert len(ids) == 20
    for value in ids:
        _uuid7_millis(value)


def test_a_session_id_from_a_supplied_instant_and_source_repeats_and_is_a_uuid7() -> None:
    first = new_session_id(now=_FIXED, entropy=_byte_stream())
    second = new_session_id(now=_FIXED, entropy=_byte_stream())

    assert first == second
    assert _uuid7_millis(first) == _FIXED_MILLIS


def test_successive_session_ids_from_one_source_differ() -> None:
    source = _byte_stream()
    assert new_session_id(now=_FIXED, entropy=source) != new_session_id(now=_FIXED, entropy=source)


def test_a_session_id_from_a_supplied_instant_alone_carries_that_instant() -> None:
    assert _uuid7_millis(new_session_id(now=_FIXED)) == _FIXED_MILLIS


@pytest.mark.parametrize("returned", [b"", b"\x00" * 9, b"\x00" * 11])
def test_a_session_id_source_returning_the_wrong_count_is_refused(returned: bytes) -> None:
    with pytest.raises(TokenError, match="entropy source"):
        new_session_id(now=_FIXED, entropy=lambda _count: returned)


def test_a_session_id_before_the_epoch_is_refused() -> None:
    with pytest.raises(TokenError, match="48-bit"):
        new_session_id(now=datetime(1969, 12, 31, tzinfo=UTC), entropy=_byte_stream())


def test_a_default_token_id_is_fresh_random_hex() -> None:
    ids = {new_token_id() for _ in range(20)}
    assert len(ids) == 20
    assert all(len(value) == 32 and int(value, 16) >= 0 for value in ids)


def test_a_token_id_from_a_supplied_source_is_those_bytes() -> None:
    assert new_token_id(entropy=lambda count: bytes(range(count))) == bytes(range(16)).hex()


def test_a_token_id_source_returning_the_wrong_count_is_refused() -> None:
    with pytest.raises(TokenError, match="entropy source"):
        new_token_id(entropy=lambda _count: b"\x01" * 8)


def test_a_default_pair_carries_two_distinct_uuid7_jtis(
    ed_signer: Ed25519Signer, ed_verifier: Ed25519JwksVerifier
) -> None:
    pair = mint_token_pair(
        subject="user-1", session_id=new_session_id(), issuer=_ISSUER, audience=_AUDIENCE, signer=ed_signer
    )
    refresh = verify_session_token(pair.refresh_token, verifier=ed_verifier, expected_type=TokenType.REFRESH)
    assert pair.claims.jti != refresh.jti
    _uuid7_millis(pair.claims.jti)
    _uuid7_millis(refresh.jti)


def test_a_pair_from_a_supplied_instant_and_source_repeats() -> None:
    """The whole sign-in mint is a function of its inputs: no clock read, no draw of its own.

    HMAC-signed so the test itself generates no key, and so draws nothing either.
    """

    def mint() -> TokenPair:
        source = _byte_stream()
        return mint_token_pair(
            subject="user-1",
            session_id=new_session_id(now=_FIXED, entropy=source),
            issuer=_ISSUER,
            audience=_AUDIENCE,
            signer=HmacSigner(_SECRET),
            now=_FIXED,
            entropy=source,
        )

    assert mint() == mint()


def test_a_pair_from_a_supplied_source_stamps_its_jtis_with_the_issuing_instant() -> None:
    pair = mint_token_pair(
        subject="user-1",
        session_id=new_session_id(),
        issuer=_ISSUER,
        audience=_AUDIENCE,
        signer=HmacSigner(_SECRET),
        now=_FIXED,
        entropy=_byte_stream(),
    )
    refresh = jwt.decode(pair.refresh_token, options={"verify_signature": False})
    assert pair.claims.jti != refresh["jti"]
    assert _uuid7_millis(pair.claims.jti) == _uuid7_millis(refresh["jti"]) == _FIXED_MILLIS


def test_a_source_repeating_itself_cannot_give_a_pair_one_jti(ed_signer: Ed25519Signer) -> None:
    with pytest.raises(TokenError, match="same bytes twice"):
        mint_token_pair(
            subject="user-1",
            session_id=new_session_id(),
            issuer=_ISSUER,
            audience=_AUDIENCE,
            signer=ed_signer,
            now=_FIXED,
            entropy=bytes,  # all zeroes, every call
        )
