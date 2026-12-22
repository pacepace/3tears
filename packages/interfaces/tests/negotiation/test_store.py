"""The process's request facts: a deployment's override over what was learned, over what was published."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from uuid import uuid4

import pytest

import threetears.interfaces.negotiation as negotiation
from threetears.interfaces.negotiation import (
    DeclaredFacts,
    SettingFacts,
    SettingRefusal,
    WireSettings,
    declared_facts,
    request_facts,
    set_declared_facts_source,
    shared_learned_settings,
)

#: Declares facts of a model for the test: (model id, what is declared).
Declare = Callable[[str, DeclaredFacts], None]


@pytest.fixture
def declare() -> Iterator[Declare]:
    """A source over the test's own declarations, put over whatever source the process had, and taken back after."""
    held: dict[str, DeclaredFacts] = {}
    before = set_declared_facts_source(lambda provider, model: held.get(model, DeclaredFacts()))

    def put(model: str, facts: DeclaredFacts) -> None:
        held[model] = facts

    yield put
    set_declared_facts_source(before)


@pytest.fixture
def model() -> Iterator[str]:
    """A model id no other test names, with what it taught taken back after."""
    model_id = f"model-{uuid4().hex}"
    yield model_id
    shared_learned_settings().forget("p", model_id)


def teach(model: str, refusal: SettingRefusal) -> None:
    shared_learned_settings().learn("p", model, [refusal], declared=SettingFacts(), sent=WireSettings())


def test_every_exported_name_resolves() -> None:
    for name in negotiation.__all__:
        assert getattr(negotiation, name) is not None


def test_nothing_known_until_something_is_declared_or_learned(declare: Declare, model: str) -> None:
    assert request_facts("p", model) == SettingFacts()


def test_learned_wins_over_published_and_an_override_wins_over_learned(declare: Declare, model: str) -> None:
    declare(model, DeclaredFacts(published=SettingFacts(forced_tool_choice=True, max_output_tokens=32000)))
    teach(model, SettingRefusal("tool_choice", "refused"))

    assert request_facts("p", model).forced_tool_choice is False
    assert request_facts("p", model).max_output_tokens == 32000

    declare(model, DeclaredFacts(override=SettingFacts(forced_tool_choice=True)))
    assert request_facts("p", model).forced_tool_choice is True, "a deployment's override has the last word"


def test_forget_drops_what_was_learned(declare: Declare, model: str) -> None:
    declare(model, DeclaredFacts(published=SettingFacts(forced_tool_choice=True)))
    teach(model, SettingRefusal("tool_choice", "refused"))

    shared_learned_settings().forget("p", model)

    assert request_facts("p", model).forced_tool_choice is True


def test_the_source_is_asked_per_provider_and_handed_back_when_replaced(model: str) -> None:
    asked: list[tuple[str, str]] = []

    def source(provider: str, model_id: str) -> DeclaredFacts:
        asked.append((provider, model_id))
        return DeclaredFacts(published=SettingFacts(max_output_tokens=1 if provider == "p" else 2))

    before = set_declared_facts_source(source)
    try:
        assert declared_facts("p", model).published.max_output_tokens == 1
        assert request_facts("q", model).max_output_tokens == 2
    finally:
        assert set_declared_facts_source(before) is source
    assert asked == [("p", model), ("q", model)]
