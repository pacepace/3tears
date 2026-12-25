"""a pydantic tool input that mixes in HoldsArgumentRules: validation refuses a broken rule, and its fields say each.

The model is what a LangChain tool takes as ``args_schema``; LangChain builds the schema a model is shown from its
fields' descriptions, which agent-tools' tests read through ``convert_to_openai_tool``.
"""

from __future__ import annotations

from typing import Any, ClassVar

import pytest
from pydantic import BaseModel, Field, ValidationError
from threetears.tool_contract import ArgumentRule, HoldsArgumentRules, at_least_one_of, needs, never_together


class _Change(HoldsArgumentRules, BaseModel):
    """a change: at least one of title and tags, a list that needs a title; the target is required."""

    argument_rules: ClassVar[tuple[ArgumentRule, ...]] = (at_least_one_of("title", "tags"), needs("tags", "title"))

    target: str = Field(description="What to change.")
    title: str | None = Field(default=None, description="A new title.")
    tags: list[str] = Field(default_factory=list, description="New tags.")
    done: bool | None = Field(default=None, description="Whether it is done.")
    clear_title: bool = Field(default=False, description="True removes the title.")


class _ChangeOrClear(_Change):
    """the same change with done counted, and a title never set and cleared at once: its own rules replace its parent's."""

    argument_rules: ClassVar[tuple[ArgumentRule, ...]] = (
        at_least_one_of("title", "tags", "done"),
        never_together("title", "clear_title"),
    )


def _refusal(model: type[BaseModel], arguments: dict[str, Any]) -> str | None:
    """the refusal validation gives ``arguments``, or ``None`` when it accepts them."""
    try:
        model.model_validate(arguments)
    except ValidationError as exc:
        (error,) = exc.errors()
        return str(error["msg"])
    return None


@pytest.mark.parametrize(
    ("arguments", "says"),
    [
        ({"target": "t"}, "none of title or tags was given. Give at least one of title and tags."),
        ({"target": "t", "title": "   ", "tags": []}, "none of title or tags was given."),
        ({"target": "t", "tags": ["x"]}, "tags was given without title. Give title with tags."),
    ],
)
def test_a_call_that_breaks_a_rule_is_refused_naming_what_to_give(arguments: dict[str, Any], says: str) -> None:
    """Flips if validation lets a broken rule through, or refuses it in other words than the TearsTool's."""
    refusal = _refusal(_Change, arguments)
    assert refusal is not None
    assert says in refusal


@pytest.mark.parametrize(
    "arguments",
    [
        {"target": "t", "title": "x"},
        {"target": "t", "title": "x", "tags": ["a"]},
        {"target": "t", "title": "x", "done": False},
    ],
)
def test_a_call_that_keeps_every_rule_validates(arguments: dict[str, Any]) -> None:
    """Flips if a rule refuses a call it allows."""
    assert _refusal(_Change, arguments) is None


@pytest.mark.parametrize(
    ("arguments", "refused"),
    [
        ({"target": "t", "done": False}, False),
        ({"target": "t", "title": "x", "clear_title": False}, False),
        ({"target": "t", "title": "x", "clear_title": True}, True),
        ({"target": "t", "tags": ["x"]}, False),
    ],
)
def test_a_subclass_holds_its_own_rules_and_a_field_at_its_default_is_not_given(
    arguments: dict[str, Any], refused: bool
) -> None:
    """Flips if a subclass still holds its parent's rules, reads done=false (default None) as not given, or reads
    clear_title=false (its default) as given beside title."""
    assert (_refusal(_ChangeOrClear, arguments) is not None) is refused


def test_every_rule_is_said_in_the_fields_it_is_on_and_nowhere_else() -> None:
    """Flips if a field a rule is on does not end with the rule's sentence, or a subclass's field still says a rule
    of its parent's that the subclass dropped."""
    parent = _Change.model_json_schema()["properties"]
    assert parent["title"]["description"] == "A new title. Give at least one of title and tags."
    assert parent["tags"]["description"] == "New tags. Give at least one of title and tags. Give title with tags."
    assert parent["target"]["description"] == "What to change."
    child = _ChangeOrClear.model_json_schema()["properties"]
    assert child["title"]["description"] == (
        "A new title. Give at least one of title, tags and done. Give title or clear_title, never both."
    )
    assert child["tags"]["description"] == "New tags. Give at least one of title, tags and done."
    assert child["clear_title"]["description"] == "True removes the title. Give title or clear_title, never both."


def test_a_rule_over_a_field_the_model_lacks_is_refused_when_the_class_is_made() -> None:
    """Flips if a rule naming an undeclared field is accepted: it could never be given."""
    with pytest.raises(ValueError, match="does not declare"):

        class _Unknown(HoldsArgumentRules, BaseModel):
            argument_rules: ClassVar[tuple[ArgumentRule, ...]] = (never_together("a", "z"),)

            a: str | None = None
