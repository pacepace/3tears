"""a rule a tool declares is said on every face that shows its schema, though the tool never states it itself.

The TearsTool here declares ``argument_rules`` and writes its schema plainly; the base states the rules. Each face
reads the schema its own way: the mesh registration copies it onto the manifest, the LangChain adapter hands it to
the model as the tool's arguments. A pydantic input that mixes in ``HoldsArgumentRules`` is read as LangChain reads
any ``args_schema``.
"""

from __future__ import annotations

from typing import Any, ClassVar
from unittest.mock import AsyncMock
from uuid import uuid7

import pytest
from langchain_core.tools import StructuredTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import BaseModel, Field

from threetears.agent.tools.base_tool import MCPToolDefinition, TearsTool, ToolResult, never_together
from threetears.agent.tools.langchain_adapter import to_langchain_tool
from threetears.agent.tools.server import RegistrationManifest, ToolServer
from threetears.tool_contract import ArgumentRule, HoldsArgumentRules, at_least_one_of

_RULE = "Give add or until, never both."

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "add": {"type": "string", "description": "An amount to add."},
        "until": {"type": "string", "description": "A date to count to."},
    },
}


class _CountsOnce(TearsTool):
    """adds an amount or counts to a date, one of the two; it declares the rule and never applies it."""

    argument_rules = (never_together("add", "until"),)

    def mcp_name(self) -> str:
        return "example.counts_once"

    def mcp_version(self) -> str:
        return "1.0.0"

    def mcp_schema(self) -> MCPToolDefinition:
        return MCPToolDefinition(
            name=self.mcp_name(), version=self.mcp_version(), description="count", input_schema=_SCHEMA
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        return ToolResult(success=True, content="counted")


def _said(properties: dict[str, Any]) -> dict[str, str]:
    """each argument's description."""
    return {name: str(spec.get("description")) for name, spec in properties.items()}


_EXPECTED = {"add": f"An amount to add. {_RULE}", "until": f"A date to count to. {_RULE}"}


@pytest.mark.asyncio
async def test_the_mesh_manifest_says_the_rule() -> None:
    """Flips if the registration a ToolServer publishes carries a schema that does not say a declared rule."""
    nats = AsyncMock()
    server = ToolServer(agent_id=uuid7(), customer_id=uuid7(), nats_client=nats)
    server.register(_CountsOnce())
    await server.publish_registration()
    manifest = nats.publish.await_args.kwargs["message"]
    assert isinstance(manifest, RegistrationManifest)
    (entry,) = manifest.tools
    assert _said(entry.input_schema["properties"]) == _EXPECTED


def test_the_langchain_face_says_the_rule() -> None:
    """Flips if the LangChain tool a TearsTool becomes shows the model a schema without a declared rule."""
    tool = to_langchain_tool(_CountsOnce())
    properties = convert_to_openai_tool(tool)["function"]["parameters"]["properties"]
    assert _said(properties) == _EXPECTED


@pytest.mark.asyncio
async def test_the_langchain_face_refuses_what_the_schema_says() -> None:
    """Flips if the call the schema now forbids reaches the tool's body through the LangChain face."""
    tool = to_langchain_tool(_CountsOnce())
    answer = await tool.ainvoke({"add": "3 days", "until": "friday"})
    assert "call refused, nothing ran" in str(answer)
    assert _RULE in str(answer)


class _Rename(HoldsArgumentRules, BaseModel):
    """a pydantic tool input with one rule."""

    argument_rules: ClassVar[tuple[ArgumentRule, ...]] = (at_least_one_of("title", "done"),)

    title: str | None = Field(default=None, description="A new title.")
    done: bool | None = Field(default=None, description="Whether it is done.")


def test_a_pydantic_input_says_its_rule_in_the_schema_langchain_shows_the_model() -> None:
    """Flips if a HoldsArgumentRules model's rule reaches its own JSON schema but not the one LangChain builds."""

    def rename(**kwargs: Any) -> str:
        return "renamed"

    tool = StructuredTool.from_function(rename, name="rename", description="rename", args_schema=_Rename)
    properties = convert_to_openai_tool(tool)["function"]["parameters"]["properties"]
    assert _said(properties) == {
        "title": "A new title. Give at least one of title and done.",
        "done": "Whether it is done. Give at least one of title and done.",
    }
