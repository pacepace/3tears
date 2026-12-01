"""tests for registry configuration getters."""

from __future__ import annotations

import pytest

from threetears.nats.tool_events import TOOL_EVENTS_MAX_BYTES, TOOL_EVENTS_RETENTION_SECONDS
from threetears.registry.config import get_heartbeat_max_misses, get_tool_events_max_age, get_tool_events_max_bytes


class TestHeartbeatMaxMisses:
    """tests for get_heartbeat_max_misses env parsing + clamping."""

    def test_default_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """returns platform default of 3 when the env var is unset."""
        monkeypatch.delenv("THREETEARS_REGISTRY_HEARTBEAT_MAX_MISSES", raising=False)
        assert get_heartbeat_max_misses() == 3

    def test_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """reads an integer override from the env var."""
        monkeypatch.setenv("THREETEARS_REGISTRY_HEARTBEAT_MAX_MISSES", "5")
        assert get_heartbeat_max_misses() == 5

    def test_clamps_below_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """values below 1 clamp to 1 (evict on the first miss)."""
        monkeypatch.setenv("THREETEARS_REGISTRY_HEARTBEAT_MAX_MISSES", "0")
        assert get_heartbeat_max_misses() == 1

    def test_invalid_falls_back_to_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """a non-integer value falls back to the platform default."""
        monkeypatch.setenv("THREETEARS_REGISTRY_HEARTBEAT_MAX_MISSES", "not-an-int")
        assert get_heartbeat_max_misses() == 3


class TestToolEventsMaxAge:
    """how long the tool-events stream keeps an event: the operator's seconds, else seven days."""

    def test_default_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("THREETEARS_REGISTRY_TOOL_EVENTS_MAX_AGE", raising=False)
        assert get_tool_events_max_age() == TOOL_EVENTS_RETENTION_SECONDS == 7 * 24 * 3600

    def test_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("THREETEARS_REGISTRY_TOOL_EVENTS_MAX_AGE", "86400")
        assert get_tool_events_max_age() == 86400.0

    @pytest.mark.parametrize("raw", ["not-a-number", "0", "-5", "inf", "nan"])
    def test_a_value_that_is_not_a_positive_number_falls_back_to_the_default(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        """zero would mean no age limit at all, which is not what an operator setting an age asked for."""
        monkeypatch.setenv("THREETEARS_REGISTRY_TOOL_EVENTS_MAX_AGE", raw)
        assert get_tool_events_max_age() == TOOL_EVENTS_RETENTION_SECONDS


class TestToolEventsMaxBytes:
    """the most bytes the tool-events stream holds: the operator's, else 128 MiB."""

    def test_default_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("THREETEARS_REGISTRY_TOOL_EVENTS_MAX_BYTES", raising=False)
        assert get_tool_events_max_bytes() == TOOL_EVENTS_MAX_BYTES == 128 * 1024 * 1024

    def test_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("THREETEARS_REGISTRY_TOOL_EVENTS_MAX_BYTES", "1048576")
        assert get_tool_events_max_bytes() == 1048576

    @pytest.mark.parametrize("raw", ["lots", "0", "-1", "1.5"])
    def test_a_value_that_is_not_a_positive_integer_falls_back_to_the_default(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        """an unbounded memory stream is the failure the bound exists to prevent, so nothing here turns it off."""
        monkeypatch.setenv("THREETEARS_REGISTRY_TOOL_EVENTS_MAX_BYTES", raw)
        assert get_tool_events_max_bytes() == TOOL_EVENTS_MAX_BYTES
