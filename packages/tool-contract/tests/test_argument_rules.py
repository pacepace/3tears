"""a TearsTool's argument rules: run refuses a call that breaks one before the tool runs, and the schema says each.

The tools here declare their rules and write their schema plainly: the base states the rules in whatever schema
``mcp_schema`` returns, so a tool that never calls ``with_argument_rules`` still says them.
"""

from __future__ import annotations

from typing import Any

import pytest
from threetears.tool_contract import (
    MALFORMED_REQUEST,
    MCPToolDefinition,
    TearsTool,
    ToolResult,
    at_least_one_of,
    given_arguments,
    needs,
    never_together,
    with_argument_rules,
)
from threetears.tool_contract.tool import TOOL_ERROR_PREFIX

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "a": {"type": "string", "description": "The a."},
        "b": {"type": "string", "description": "The b."},
        "c": {"type": "array", "items": {"type": "string"}},
    },
}


class _Ruled(TearsTool):
    """a tool with one rule of each kind, recording every call its body sees."""

    argument_rules = (at_least_one_of("a", "b", "c"), never_together("a", "b"), needs("c", "a"))

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def mcp_name(self) -> str:
        return "example.ruled"

    def mcp_version(self) -> str:
        return "1.0.0"

    def mcp_schema(self) -> MCPToolDefinition:
        return MCPToolDefinition(
            name=self.mcp_name(),
            version=self.mcp_version(),
            description="a tool with argument rules",
            input_schema=_SCHEMA,
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        self.calls.append(kwargs)
        return ToolResult(success=True, content="ran")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "says"),
    [
        ({}, "none of a, b or c was given. Give at least one of a, b and c."),
        ({"a": "  ", "b": "", "c": []}, "none of a, b or c was given"),
        ({"a": "x", "b": "y"}, "a and b were given together. Give a or b, never both."),
        ({"c": ["x"]}, "c was given without a. Give a with c."),
        ({"c": '["x"]'}, "c was given without a."),
    ],
)
async def test_a_call_that_breaks_a_rule_is_refused_before_the_tool_runs(arguments: dict[str, Any], says: str) -> None:
    """Flips if run lets a call that breaks a rule reach execute, or refuses it without naming what to give."""
    tool = _Ruled()
    result = await tool.run(**arguments)
    assert result.success is False
    assert result.error_code == MALFORMED_REQUEST
    assert result.content == result.error
    assert result.content.startswith(f"{TOOL_ERROR_PREFIX} example.ruled: call refused, nothing ran: ")
    assert says in result.content
    assert tool.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"a": "x"}, {"b": "y"}, {"a": "x", "c": ["z"]}, {"b": "y", "a": None}])
async def test_a_call_that_keeps_every_rule_runs(arguments: dict[str, Any]) -> None:
    """Flips if a rule refuses a call it allows: the guard must let legitimate calls through."""
    tool = _Ruled()
    result = await tool.run(**arguments)
    assert result.content == "ran"
    assert tool.calls == [arguments]


def test_every_rule_is_said_in_the_description_of_each_argument_it_is_on() -> None:
    """Flips if the schema the model reads stops saying a rule the call boundary holds."""
    properties = _Ruled().mcp_schema().input_schema["properties"]
    assert properties["a"]["description"] == ("The a. Give at least one of a, b and c. Give a or b, never both.")
    assert properties["b"]["description"] == "The b. Give at least one of a, b and c. Give a or b, never both."
    assert properties["c"]["description"] == "Give at least one of a, b and c. Give a with c."


class _StatesItsOwn(_Ruled):
    """a tool that applies its rules itself as well, as a tool written before the base stated them does."""

    def mcp_schema(self) -> MCPToolDefinition:
        written = super().mcp_schema()
        return MCPToolDefinition(
            name=written.name,
            version=written.version,
            description=written.description,
            input_schema=with_argument_rules(_SCHEMA, self.argument_rules),
        )


class _Plain(TearsTool):
    """a tool with no argument rules."""

    definition = MCPToolDefinition(name="example.plain", version="1.0.0", description="plain", input_schema=_SCHEMA)

    def mcp_name(self) -> str:
        return "example.plain"

    def mcp_version(self) -> str:
        return "1.0.0"

    def mcp_schema(self) -> MCPToolDefinition:
        return self.definition

    async def execute(self, **kwargs: Any) -> ToolResult:
        return ToolResult(success=True, content="ran")


def test_a_tool_that_states_its_rules_itself_says_each_once() -> None:
    """Flips if the base says a rule again in a schema that already says it, or a parent's call stacks on a child's."""
    assert _StatesItsOwn().mcp_schema().input_schema == _Ruled().mcp_schema().input_schema


def test_the_rules_are_said_in_a_copy_and_a_tool_without_rules_is_returned_as_written() -> None:
    """Flips if the base edits the schema a tool keeps, or rewrites the definition of a tool that has no rules."""
    _Ruled().mcp_schema()
    assert _SCHEMA["properties"]["a"]["description"] == "The a."
    assert _Plain().mcp_schema() is _Plain.definition


def test_an_mcp_schema_the_base_cannot_wrap_is_refused_when_the_class_is_made() -> None:
    """Flips if a tool whose mcp_schema is not called with the tool is accepted: its schema would not say its rules."""
    with pytest.raises(TypeError, match="not a method called with the tool"):

        class _Property(_Ruled):
            @property
            def mcp_schema(self) -> MCPToolDefinition:  # type: ignore[override]
                return _Ruled.mcp_schema(self)


_FLAGGED: dict[str, Any] = {
    "type": "object",
    "properties": {
        "value": {"type": "string", "description": "A value to set."},
        "clear": {"type": "boolean", "default": False, "description": "True clears the value."},
    },
}


class _SetOrClear(TearsTool):
    """a value and the flag that clears it, never both."""

    argument_rules = (never_together("value", "clear"),)

    def mcp_name(self) -> str:
        return "example.set_or_clear"

    def mcp_version(self) -> str:
        return "1.0.0"

    def mcp_schema(self) -> MCPToolDefinition:
        return MCPToolDefinition(name="example.set_or_clear", version="1.0.0", description="x", input_schema=_FLAGGED)

    async def execute(self, **kwargs: Any) -> ToolResult:
        return ToolResult(success=True, content="ran")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "runs"), [({"value": "x", "clear": False}, True), ({"value": "x", "clear": True}, False)]
)
async def test_an_argument_sent_at_its_default_is_not_given(arguments: dict[str, Any], runs: bool) -> None:
    """Flips if run reads clear=false, the schema's default, as given beside value, or misses clear=true."""
    result = await _SetOrClear().run(**arguments)
    assert (result.content == "ran") is runs


@pytest.mark.parametrize(
    ("arguments", "defaults", "kept"),
    [
        ({"a": False, "b": "x"}, {"a": False}, {"b": "x"}),
        ({"a": 0}, {"a": False}, {"a": 0}),
        ({"a": False}, {"a": None}, {"a": False}),
        ({"a": True}, {"a": False}, {"a": True}),
    ],
)
def test_given_arguments_drops_only_a_value_at_its_default(
    arguments: dict[str, Any], defaults: dict[str, Any], kept: dict[str, Any]
) -> None:
    """Flips if a value at its default is kept, or a value of another type that compares equal (0, False) is dropped."""
    assert given_arguments(arguments, defaults) == kept


def test_describing_the_rules_copies_the_schema_and_is_idempotent() -> None:
    """Flips if the helper edits the tool's own schema in place, or says a rule twice when applied twice."""
    rules = _Ruled.argument_rules
    once = with_argument_rules(_SCHEMA, rules)
    assert with_argument_rules(once, rules) == once
    assert _SCHEMA["properties"]["a"]["description"] == "The a."
    assert "description" not in _SCHEMA["properties"]["c"]


def test_a_rule_over_an_undeclared_argument_is_refused() -> None:
    """Flips if a rule naming an argument the schema lacks is accepted: it could never be given."""
    with pytest.raises(ValueError, match="does not declare"):
        with_argument_rules(_SCHEMA, [never_together("a", "z")])


@pytest.mark.parametrize("fields", [("a",), ("a", "a")])
def test_a_rule_is_over_two_distinct_arguments(fields: tuple[str, ...]) -> None:
    """Flips if a rule over one argument is built: the schema's required says that."""
    with pytest.raises(ValueError, match="two or more distinct"):
        at_least_one_of(*fields)


@pytest.mark.parametrize(
    ("value", "given"),
    [(None, False), ("", False), ("   ", False), ([], False), ({}, False), (0, True), (False, True), ("x", True)],
)
def test_what_counts_as_given(value: object, given: bool) -> None:
    """Flips if a blank or empty value counts as given, or a falsy number or flag does not."""
    assert (at_least_one_of("a", "b").refusal({"a": value}) is None) is given
