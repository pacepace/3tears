"""what the service refuses to start with, and how each refusal reaches a caller: with a word, and never with what was sent."""

from __future__ import annotations

import json
import pickle
from uuid import uuid4

import pytest
from pydantic import ValidationError

from threetears.conversations.requests import RequestRefused
from threetears.iam.tokens import TokenError
from threetears.messaging import IdentityRefused
from threetears.messaging.identity import IdentityRefusal
from threetears.messaging.service.refusals import CallRefused, refusal_of
from threetears.messaging.service.settings import ServiceSettings, SettingRefused
from threetears.messaging.service.stream import hidden
from threetears.messaging.service.wire import MessageBody

_SECRET = "a secret long enough to sign a token with"
_GOOD = {
    "THREETEARS_NATS_URL": "nats://nats:4222",
    "THREETEARS_NATS_SUBJECT_NAMESPACE": "one",
    "THREETEARS_MESSAGING_DATABASE_REF": "env://TEST_DATABASE",
    "THREETEARS_MESSAGING_TOKEN_SECRET_REF": "env://TEST_SECRET",
    "THREETEARS_MESSAGING_PUBLIC_URL": "https://messages.example/",
    "THREETEARS_MESSAGING_TRUSTED_ISSUERS": json.dumps(
        [{"issuer": "https://a.example", "jwks_url": "https://a.example/keys", "customers": [f"{uuid4()}"]}]
    ),
}


@pytest.fixture(autouse=True)
def _secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_DATABASE", "postgresql://u:the-password@db/one")
    monkeypatch.setenv("TEST_SECRET", _SECRET)


def test_settings_are_read_with_their_defaults_and_show_no_secret() -> None:
    settings = ServiceSettings.read(_GOOD)
    assert (settings.public_url, settings.audience) == ("https://messages.example", "https://messages.example")
    assert (settings.max_text, settings.port, settings.schema) == (32_000, 8080, "messaging")
    assert settings.token_secret.get_secret_value() == _SECRET
    assert "the-password" not in repr(settings) and _SECRET not in repr(settings)


@pytest.mark.parametrize("name", sorted(_GOOD.keys() - {"THREETEARS_MESSAGING_TRUSTED_ISSUERS"}))
def test_it_does_not_start_without_a_setting_it_needs(name: str) -> None:
    with pytest.raises(SettingRefused, match=name):
        ServiceSettings.read({key: value for key, value in _GOOD.items() if key != name})


def test_it_trusts_no_issuer_and_keeps_its_record_when_nothing_else_is_said() -> None:
    settings = ServiceSettings.read(
        {key: value for key, value in _GOOD.items() if key != "THREETEARS_MESSAGING_TRUSTED_ISSUERS"}
    )
    assert (settings.issuers, settings.audit, settings.audit_kept.days) == ((), True, 90)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MAX_TEXT", "0"),
        ("MAX_TEXT", "many"),
        ("PORT", "-1"),
        ("PUBLIC_URL", "messages.example"),
        ("DATABASE_SCHEMA", 'x"; DROP'),
        ("AUDIT", "false"),
        ("AUDIT_DAYS", "0"),
        ("TRUSTED_ISSUERS", "[{}]"),
        ("TRUSTED_ISSUERS", "nonsense"),
    ],
)
def test_it_does_not_start_with_a_setting_it_cannot_use(name: str, value: str) -> None:
    with pytest.raises(SettingRefused, match=name):
        ServiceSettings.read(_GOOD | {f"THREETEARS_MESSAGING_{name}": value})


@pytest.mark.parametrize(
    ("exc", "code", "status", "again"),
    [
        (TokenError("the signature eyJsecret is wrong"), "bad_token", 401, False),
        (IdentityRefused(IdentityRefusal.TRY_AGAIN, "not now"), "try_again", 503, True),
        (IdentityRefused(IdentityRefusal.CLAIM_LOST, "another took over"), "claim_lost", 409, False),
        (RequestRefused("may_not_send", "no"), "may_not_send", 403, False),
        (RequestRefused("try_again", "not now"), "try_again", 503, True),
    ],
)
def test_a_refusal_says_what_to_do_next(exc: Exception, code: str, status: int, again: bool) -> None:
    refused = refusal_of(exc)
    assert refused is not None
    said = refused.body()["refusal"]
    assert (said["code"], refused.status, said["try_again"]) == (code, status, again)
    assert (said["retry_after_seconds"] is not None) is again
    assert "eyJsecret" not in json.dumps(said)


def test_what_was_sent_is_never_in_a_refusal_or_a_log() -> None:
    with pytest.raises(ValidationError) as caught:
        MessageBody.model_validate({"from": "a", "to": "b", "text": ["the words"], "dedupe_key": {"the": "words"}})
    refused = refusal_of(caught.value)
    assert refused is not None and refused.code == "bad_request" and "text" in refused.message
    assert "words" not in json.dumps(refused.body())
    # a failure nobody expected is no refusal, and is logged by its kind
    unexpected = RuntimeError("row ('the words')")
    assert refusal_of(unexpected) is None
    assert f"{hidden(unexpected)}" == "RuntimeError"


def test_a_refusal_crosses_a_process_whole() -> None:
    refused = CallRefused("busy", "not now", 503, "an administrator", retry_after=3)
    again = pickle.loads(pickle.dumps(refused))  # noqa: S301 - its own bytes
    assert (again.code, again.body()) == ("busy", refused.body())
