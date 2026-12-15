"""A handler's text annotations are read by its own module, whatever wraps it, and a module's source is parsed once.

A ``functools.partial`` has no ``__globals__`` and ``inspect.getmodule`` of one is ``functools``, so its annotations were
read by ``functools``' imports: all of ``functools.py`` parsed and walked once per tool, on the event loop (a hub start
held it 0.64 s in one turn, 50 tools = 50 parses), and a ``CallContext`` imported for type checking went unfound.
"""

from __future__ import annotations

import ast
import functools
import importlib.util
import inspect
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from threetears.mcp.tool import McpTool

from . import type_checking_handlers

_EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}

_FUNCTOOLS_SOURCE = inspect.getsource(functools)


def _tool(handler: Any, *, name: str = "probe") -> McpTool:
    """a tool over ``handler``, with no input properties."""
    return McpTool(
        name=name,
        description="probe tool",
        input_schema=_EMPTY_SCHEMA,
        required_permission="t.probe.call",
        handler=handler,
    )


def _parse_counter(monkeypatch: pytest.MonkeyPatch, source: str) -> list[int]:
    """count every ``ast.parse`` of ``source`` from here on; the one-item list holds the count."""
    count = [0]
    real_parse: Callable[..., ast.AST] = ast.parse

    def _counting(text: Any, *args: Any, **kwargs: Any) -> ast.AST:
        """parse as ``ast.parse`` does, counting the parses of ``source``."""
        if text == source:
            count[0] += 1
        return real_parse(text, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", _counting)
    return count


class TestAPartialIsSeenThrough:
    def test_a_partial_finds_its_context_and_never_parses_functools(self, monkeypatch: pytest.MonkeyPatch) -> None:
        parses = _parse_counter(monkeypatch, _FUNCTOOLS_SOURCE)
        tool = _tool(functools.partial(type_checking_handlers.aliased_mcp_context))
        assert parses[0] == 0
        assert tool.context_parameter == "ctx"

    def test_a_nested_partial_finds_its_context_and_never_parses_functools(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        parses = _parse_counter(monkeypatch, _FUNCTOOLS_SOURCE)
        nested = functools.partial(functools.partial(type_checking_handlers.aliased_mcp_context))
        tool = _tool(nested)
        assert parses[0] == 0
        assert tool.context_parameter == "ctx"

    def test_a_partialmethod_finds_its_context_and_never_parses_functools(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        parses = _parse_counter(monkeypatch, _FUNCTOOLS_SOURCE)
        tool = _tool(type_checking_handlers.MethodHandlers().through_partialmethod)
        assert parses[0] == 0
        assert tool.context_parameter == "ctx"

    def test_a_bound_method_is_unchanged(self) -> None:
        assert _tool(type_checking_handlers.MethodHandlers().bound).context_parameter == "ctx"

    def test_a_plain_function_is_unchanged(self) -> None:
        assert _tool(type_checking_handlers.aliased_mcp_context).context_parameter == "ctx"
        assert _tool(type_checking_handlers.core_context).context_parameter is None


_MANY = 50


def _module_of_handlers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str]:
    """a freshly imported module of ``_MANY`` handlers, each with a text annotation only its imports can read."""
    name = f"handlers_parsed_once_{id(tmp_path)}"
    lines = [
        "from __future__ import annotations",
        "from typing import TYPE_CHECKING",
        "if TYPE_CHECKING:",
        "    from threetears.mcp import CallContext as McpCallContext",
    ]
    lines += [f"async def h{i}(*, ctx: McpCallContext | None = None) -> str:\n    return 'ok'" for i in range(_MANY)]
    source = "\n".join(lines) + "\n"
    path = tmp_path / f"{name}.py"
    path.write_text(source)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module, source


def test_many_tools_over_one_module_parse_it_at_most_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module, source = _module_of_handlers(tmp_path, monkeypatch)
    parses = _parse_counter(monkeypatch, source)
    tools = [_tool(getattr(module, f"h{i}"), name=f"t{i}") for i in range(_MANY)]
    assert parses[0] <= 1
    assert all(tool.context_parameter == "ctx" for tool in tools)
