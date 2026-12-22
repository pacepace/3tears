"""The process's request facts: published below, learned above, one key per (provider, model)."""

from __future__ import annotations

from collections.abc import Iterator
from uuid import uuid4

import pytest

import threetears.interfaces.negotiation as negotiation
from threetears.interfaces.negotiation import (
    SettingFacts,
    SettingRefusal,
    WireSettings,
    publish_request_facts,
    published_request_facts,
    request_facts,
    shared_learned_settings,
)


@pytest.fixture
def model() -> Iterator[str]:
    """A model id no other test names, with what it published and taught taken back after."""
    model_id = f"model-{uuid4().hex}"
    yield model_id
    publish_request_facts("p", model_id, SettingFacts())
    shared_learned_settings().forget("p", model_id)


def test_every_exported_name_resolves() -> None:
    for name in negotiation.__all__:
        assert getattr(negotiation, name) is not None


def test_nothing_known_until_something_is_published_or_learned(model: str) -> None:
    assert request_facts("p", model) == SettingFacts()


def test_published_facts_are_read_per_provider_and_replaced_whole(model: str) -> None:
    publish_request_facts("p", model, SettingFacts(max_output_tokens=64000, reasoning_disable=False))
    publish_request_facts("p", model, SettingFacts(max_output_tokens=32000))

    assert published_request_facts("p", model) == SettingFacts(max_output_tokens=32000)
    assert request_facts("other", model) == SettingFacts()


def test_a_learned_fact_wins_over_a_published_one_and_forget_drops_it(model: str) -> None:
    publish_request_facts("p", model, SettingFacts(forced_tool_choice=True))
    shared_learned_settings().learn(
        "p", model, [SettingRefusal("tool_choice", "refused")], declared=SettingFacts(), sent=WireSettings()
    )

    assert request_facts("p", model).forced_tool_choice is False
    shared_learned_settings().forget("p", model)
    assert request_facts("p", model).forced_tool_choice is True
