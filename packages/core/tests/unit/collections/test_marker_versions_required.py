"""a writer that stamps its run and reset markers with its write's version refuses, at its start, a hub whose broker
would drop the version without a word: an older broker reads no ``source_version`` on a prefix delete or a reset."""

from __future__ import annotations

import pytest

from threetears.core.backends.broker_generation import GENERATION_BY_EPOCH, MARKER_VERSIONS
from threetears.core.collections.run_markers import MarkerVersionsMissingError, require_marker_versions


class _Hub:
    """an L3 reached through the hub's broker, announcing what it was built with."""

    def __init__(self, announced: frozenset[str]) -> None:
        self.announced = announced
        self.asked = 0

    async def hub_capabilities(self) -> frozenset[str]:
        self.asked += 1
        return self.announced


class _Direct:
    """an L3 reached directly: no broker between, and nothing to ask."""


async def test_a_hub_that_does_not_write_marker_versions_is_refused_with_the_fix() -> None:
    """Flips if a writer starts on a hub built before it wrote markers' versions: every marker it wrote would be
    unversioned, a dead write's clear counting for every reader, and nothing would say so."""
    with pytest.raises(MarkerVersionsMissingError) as refused:
        await require_marker_versions(_Hub(frozenset({GENERATION_BY_EPOCH})))
    assert refused.value.capability == MARKER_VERSIONS
    message = str(refused.value)
    assert MARKER_VERSIONS in message
    assert "source_version" in message
    assert "before" in message and "pods" in message


async def test_a_hub_that_announces_it_is_accepted_after_one_ask() -> None:
    hub = _Hub(frozenset({GENERATION_BY_EPOCH, MARKER_VERSIONS, "dialect:yugabyte"}))
    await require_marker_versions(hub)
    assert hub.asked == 1


async def test_an_l3_with_no_broker_between_is_not_asked() -> None:
    await require_marker_versions(_Direct())


def test_the_capability_has_its_own_name_on_the_wire() -> None:
    """Flips if the name is renamed: a hub announces it as this exact string."""
    assert MARKER_VERSIONS == "marker_versions"
