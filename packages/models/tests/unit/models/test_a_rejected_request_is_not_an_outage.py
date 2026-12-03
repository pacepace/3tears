"""a request the provider rejects (too long, malformed) never opens a breaker.

samhla, 2026-12-03: one conversation's summary call ran past the context window ("Prompt is too
long", the Claude CLI's ``invalid_request``). Five of those opened the breaker on its subscription
credential, and every half-open probe was the same oversized call, so the breaker re-opened every
30 seconds and every other conversation on that key was refused. The provider was up the whole time.
"""

from __future__ import annotations

import pytest

from threetears.models.circuit_breaker import CircuitBreakerRegistry, CircuitOpenError, CircuitState
from threetears.models.errors import ModelProviderError, ModelRateLimitError, is_request_rejected


def _too_long() -> ModelProviderError:
    return ModelProviderError("Prompt is too long", provider="Anthropic", reason="invalid_request")


def _status(code: int) -> Exception:
    error: Exception = type(f"Status{code}", (Exception,), {"status_code": code})()
    return error


class TestWhatIsARejectedRequest:
    @pytest.mark.parametrize(
        ("error", "rejected"),
        [
            (_too_long(), True),
            (ModelProviderError("bad", provider="Anthropic", status=400), True),
            (_status(400), True),
            (_status(404), True),
            (_status(413), True),
            (_status(422), True),
            (_status(401), False),
            (_status(402), False),
            (_status(403), False),
            (_status(429), False),
            (_status(500), False),
            (ModelProviderError("down", provider="Anthropic", reason="server_error"), False),
            (ModelProviderError("key revoked", provider="Anthropic", reason="authentication_failed"), False),
            (ModelRateLimitError("slow down", provider="Anthropic"), False),
            (ConnectionError("refused"), False),
        ],
    )
    def test_each_shape(self, error: Exception, rejected: bool) -> None:
        assert is_request_rejected(error) is rejected


class TestTheBreakerIgnoresIt:
    def test_rejected_requests_never_open_the_breaker(self) -> None:
        registry = CircuitBreakerRegistry(failure_threshold=2)
        callback = registry.get("anthropic", credential="k").make_callback(
            rate_limit=registry.get("anthropic", credential="k", model="m")
        )
        for _ in range(10):
            callback.on_llm_error(_too_long())
            callback.on_llm_error(_status(400))
        callback.on_chat_model_start({}, [[]])
        assert registry.status() == {"anthropic": CircuitState.CLOSED}

    def test_a_rejected_probe_closes_an_open_breaker(self) -> None:
        """the provider answered, so it is up: the probe has its verdict."""
        now = [0.0]
        registry = CircuitBreakerRegistry(failure_threshold=1, recovery_timeout_seconds=30.0, clock=lambda: now[0])
        breaker = registry.get("anthropic", credential="k")
        callback = breaker.make_callback()
        callback.on_llm_error(_status(503))
        with pytest.raises(CircuitOpenError):
            callback.on_chat_model_start({}, [[]])
        now[0] = 31.0
        callback.on_chat_model_start({}, [[]])  # the probe
        assert breaker.state == CircuitState.HALF_OPEN
        callback.on_llm_error(_too_long())
        assert registry.status() == {"anthropic": CircuitState.CLOSED}
        callback.on_chat_model_start({}, [[]])

    def test_an_outage_still_opens_it(self) -> None:
        registry = CircuitBreakerRegistry(failure_threshold=2)
        callback = registry.get("anthropic", credential="k").make_callback()
        for _ in range(2):
            callback.on_llm_error(ModelProviderError("down", provider="Anthropic", reason="server_error"))
        with pytest.raises(CircuitOpenError):
            callback.on_chat_model_start({}, [[]])
