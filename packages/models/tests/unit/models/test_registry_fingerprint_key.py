"""a registry can be given its fingerprint key, so a credential's fingerprint is deterministic.

the key is otherwise drawn lazily on the first fingerprint; a given key is used as-is and
nothing is drawn.
"""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from threetears.models import circuit_breaker as circuit_breaker_module
from threetears.models.circuit_breaker import CircuitBreakerRegistry

_KEY_A = b"a" * 32
_KEY_B = b"b" * 32


def _blake2b_keys_seen(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """record the key of every blake2b the module makes, still returning the real hash."""
    seen: list[bytes] = []
    real = hashlib.blake2b

    def spy(data: bytes, **kwargs: Any) -> Any:
        seen.append(kwargs["key"])
        return real(data, **kwargs)

    monkeypatch.setattr(circuit_breaker_module.hashlib, "blake2b", spy)
    return seen


def _draw_forbidden(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_n: int = 32) -> bytes:
        raise AssertionError("a registry given a key must draw no randomness")

    monkeypatch.setattr(circuit_breaker_module.secrets, "token_bytes", refuse)


def test_a_given_key_is_used_as_is_and_nothing_is_drawn(monkeypatch: pytest.MonkeyPatch) -> None:
    _draw_forbidden(monkeypatch)
    seen = _blake2b_keys_seen(monkeypatch)
    CircuitBreakerRegistry(fingerprint_key=_KEY_A).get("p", credential="sk-1")
    assert seen == [_KEY_A]


def test_a_registry_without_a_key_still_draws_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _blake2b_keys_seen(monkeypatch)
    registry = CircuitBreakerRegistry()
    assert seen == []
    registry.get("p", credential="sk-1")
    registry.get("p", credential="sk-2")
    assert len(seen) == 2 and seen[0] == seen[1] and len(seen[0]) == 32


def test_the_same_key_gives_the_same_fingerprint_and_another_key_another(monkeypatch: pytest.MonkeyPatch) -> None:
    results: dict[bytes, str] = {}
    real = hashlib.blake2b

    def spy(data: bytes, **kwargs: Any) -> Any:
        digest = real(data, **kwargs)
        results.setdefault(kwargs["key"], digest.hexdigest())
        assert results[kwargs["key"]] == digest.hexdigest()
        return digest

    monkeypatch.setattr(circuit_breaker_module.hashlib, "blake2b", spy)
    CircuitBreakerRegistry(fingerprint_key=_KEY_A).get("p", credential="sk-1")
    CircuitBreakerRegistry(fingerprint_key=_KEY_A).get("p", credential="sk-1")
    CircuitBreakerRegistry(fingerprint_key=_KEY_B).get("p", credential="sk-1")
    assert set(results) == {_KEY_A, _KEY_B}
    assert results[_KEY_A] != results[_KEY_B]


@pytest.mark.parametrize("length", [0, 15, 65])
def test_a_key_outside_16_to_64_bytes_is_refused(length: int) -> None:
    with pytest.raises(ValueError, match=f"got {length}"):
        CircuitBreakerRegistry(fingerprint_key=b"k" * length)


@pytest.mark.parametrize("length", [16, 64])
def test_the_bounds_are_accepted(length: int) -> None:
    CircuitBreakerRegistry(fingerprint_key=b"k" * length).get("p", credential="sk-1")
