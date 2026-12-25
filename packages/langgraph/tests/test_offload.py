"""tests for the large tool-result offload contract + the offload middleware seam.

covers the framework half of Path-1 / 2a:

- :class:`OffloadResult` value shape + the
  :const:`DEFAULT_OFFLOAD_THRESHOLD_CHARS` default.
- the :class:`~threetears.langgraph.middleware_offload.ToolResultOffloadMiddleware`
  ``wrap_tool_call`` seam (the ``create_agent`` successor to the old ``tool_node``
  offload branch): offload fires above the threshold (model sees
  ``summary + [ctx:<id>]``), does NOT fire below it, is byte-for-byte
  unchanged with no offloader injected, soft-fails to the full content
  when the offloader raises, skips failed tool results, skips when no
  ``conversation_id`` is known, and never swallows ``GraphBubbleUp``.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from langchain.agents.middleware import ToolCallRequest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from langgraph.errors import GraphBubbleUp
from langgraph.prebuilt import ToolRuntime
from threetears.langgraph.middleware_offload import ToolResultOffloadMiddleware
from threetears.langgraph.offload import (
    DEFAULT_OFFLOAD_THRESHOLD_CHARS,
    NEVER_OFFLOAD_TOOLS,
    OffloadResult,
    ToolResultOffloader,
    format_offload_handle,
    has_offload_handle,
    is_never_offload_tool,
)


# parity-with: threetears.langgraph.offload.ToolResultOffloader
class _FakeOffloader:
    """records offload calls and returns a canned :class:`OffloadResult`.

    stands in for a concrete :class:`ToolResultOffloader` (e.g. the SDK's
    ``ContextItemOffloader``). ``handle`` defaults to a fixed id so the
    seam's ``[ctx:<id>]`` shaping is assertable; ``raises`` / ``returns``
    let individual tests exercise the soft-fail and decline branches.
    """

    def __init__(
        self,
        *,
        handle: str = "ctxid-1",
        summary: str = "stored",
        raises: Exception | None = None,
        returns_none: bool = False,
    ) -> None:
        self.handle = handle
        self.summary = summary
        self._raises = raises
        self._returns_none = returns_none
        self.calls: list[dict[str, Any]] = []

    async def offload(
        self,
        *,
        tool_name: str,
        content: str,
        conversation_id: UUID,
        user_id: UUID | None,
        tool_summary: str | None = None,
    ) -> OffloadResult | None:
        """record the call, then raise / decline / return per construction."""
        self.calls.append(
            {
                "tool_name": tool_name,
                "content": content,
                "conversation_id": conversation_id,
                "user_id": user_id,
                "tool_summary": tool_summary,
            },
        )
        if self._raises is not None:
            raise self._raises
        if self._returns_none:
            return None
        return OffloadResult(summary=self.summary, handle=self.handle)


def _ai_with_tool_call(name: str = "scan", args: dict[str, Any] | None = None) -> AIMessage:
    """build an AIMessage carrying a single tool_call for the seam."""
    msg = AIMessage(content="")
    msg.tool_calls = [{"id": "tc1", "name": name, "args": args or {}}]
    return msg


class _StubTool:
    """minimal langchain-tool-shaped object returning a fixed payload."""

    def __init__(self, name: str, payload: str) -> None:
        self.name = name
        self._payload = payload

    async def ainvoke(self, args: Any, config: Any = None) -> str:
        """return the canned payload regardless of args."""
        return self._payload


def _ca_tool(name: str, content: str, artifact: Any) -> StructuredTool:
    """build a REAL LangChain ``content_and_artifact`` StructuredTool.

    invoking it ToolCall-style yields a ToolMessage carrying both content
    and ``artifact`` -- the actual LangChain behavior the seam threads (a
    plain-args invoke would drop the artifact, which is the whole point).
    """

    async def _impl(**kwargs: Any) -> tuple[str, Any]:
        return content, artifact

    return StructuredTool.from_function(
        coroutine=_impl,
        name=name,
        description="content_and_artifact stub",
        response_format="content_and_artifact",
    )


def _config(
    tool: Any,
    *,
    offloader: Any = None,
    threshold: int | None = None,
    conversation_id: UUID | None = None,
    user_id: UUID | None = None,
) -> RunnableConfig:
    """assemble a ``configurable`` with the offload seam inputs."""
    configurable: dict[str, Any] = {
        "tools": [tool],
        "_hook_heartbeat_seconds": 0.0,
    }
    if offloader is not None:
        configurable["tool_result_offloader"] = offloader
    if threshold is not None:
        configurable["offload_threshold_chars"] = threshold
    if conversation_id is not None:
        configurable["conversation_id"] = conversation_id
    if user_id is not None:
        configurable["user_id"] = user_id
    return {"configurable": configurable}


def _make_handler(tool_map: dict[str, Any], config: RunnableConfig) -> Any:
    """build an async tool-dispatch handler mirroring LangGraph's ``ToolNode``.

    faithfully reproduces the dispatch the middleware wraps: a registered tool is
    invoked ToolCall-style (so a ``content_and_artifact`` tool yields a ToolMessage
    carrying its ``artifact``); a raw return is wrapped; a ``GraphBubbleUp`` (interrupt
    / subgraph bubble) propagates; any other error becomes a ``status="error"``
    ToolMessage (so the seam sees ``success is False``); an unknown tool yields a
    ``status="error"`` ToolMessage. This is the ``handler`` LangGraph hands to
    :meth:`AgentMiddleware.awrap_tool_call`.
    """

    async def _handler(request: ToolCallRequest) -> ToolMessage:
        call = request.tool_call
        tool = tool_map.get(call["name"])
        if tool is None:
            return ToolMessage(
                content=f"tool '{call['name']}' not found",
                tool_call_id=call["id"],
                status="error",
            )
        try:
            invoked = await tool.ainvoke(
                {"type": "tool_call", "id": call["id"], "name": call["name"], "args": call["args"]},
                config,
            )
        except GraphBubbleUp:
            raise
        except Exception as exc:  # noqa: BLE001 - ToolNode-parity: surface as an error ToolMessage
            return ToolMessage(
                content=f"Tool error: {call['name']}: {exc}",
                tool_call_id=call["id"],
                status="error",
            )
        if isinstance(invoked, ToolMessage):
            return invoked
        return ToolMessage(content=invoked, tool_call_id=call["id"])

    return _handler


def _no_stream(chunk: Any) -> None:
    """the stream writer of a run that streams nothing."""
    _ = chunk


async def _run_seam(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    """drive :class:`ToolResultOffloadMiddleware` over the last AI message's tool calls.

    stands in for the removed ``tool_node``: builds the real
    :class:`~langchain.agents.middleware.ToolCallRequest`, hands the middleware a
    ToolNode-parity handler, and returns ``{"messages": [...]}`` so every existing
    assertion (``result["messages"][0].content`` / ``.artifact``) reads unchanged.
    """
    middleware = ToolResultOffloadMiddleware()
    configurable = config["configurable"]
    tool_map = {t.name: t for t in configurable.get("tools", [])}
    last = state["messages"][-1]
    messages: list[Any] = []
    for call in last.tool_calls:
        request = ToolCallRequest(
            tool_call=call,
            tool=tool_map.get(call["name"]),
            state=state,
            runtime=ToolRuntime(
                state=state,
                context=None,
                config=config,
                stream_writer=_no_stream,
                tool_call_id=call["id"],
                store=None,
            ),
        )
        result = await middleware.awrap_tool_call(request, _make_handler(tool_map, config))
        messages.append(result)
    return {"messages": messages}


class TestOffloadResult:
    """the value object + module default."""

    def test_default_threshold_is_8192(self) -> None:
        """the inline ceiling default is 8K chars (~2K tokens)."""
        assert DEFAULT_OFFLOAD_THRESHOLD_CHARS == 8192

    def test_offload_result_carries_summary_and_handle(self) -> None:
        """OffloadResult exposes summary + handle."""
        result = OffloadResult(summary="s", handle="h")
        assert result.summary == "s"
        assert result.handle == "h"

    def test_offload_result_is_frozen(self) -> None:
        """OffloadResult is an immutable value object."""
        result = OffloadResult(summary="s", handle="h")
        with pytest.raises(dataclasses.FrozenInstanceError):
            result.summary = "mutated"  # type: ignore[misc]


class TestOffloadMiddlewareSeam:
    """the :class:`ToolResultOffloadMiddleware` ``wrap_tool_call`` offload seam behavior."""

    @pytest.mark.asyncio
    async def test_offload_fires_above_threshold(self) -> None:
        """large result -> ToolMessage content becomes summary + [ctx:id]."""
        big = "x" * 100
        tool = _StubTool("scan", big)
        offloader = _FakeOffloader(handle="abc123", summary="scan stored")
        conv = uuid4()
        user = uuid4()
        config = _config(
            tool,
            offloader=offloader,
            threshold=10,
            conversation_id=conv,
            user_id=user,
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        result = await _run_seam(state, config)
        message = result["messages"][0]
        assert message.content == "scan stored\n\n[ctx:abc123]"
        # the offloader received the FULL content + verified identity.
        assert offloader.calls == [
            {
                "tool_name": "scan",
                "content": big,
                "conversation_id": conv,
                "user_id": user,
                "tool_summary": None,
            },
        ]

    @pytest.mark.asyncio
    async def test_content_and_artifact_summary_preferred_and_artifact_kept(
        self,
    ) -> None:
        """a real content_and_artifact tool: its summary reaches the offloader and
        the structured artifact survives on the ToolMessage even when offloaded."""
        big = "y" * 100
        tool = _ca_tool("scan", big, {"summary": "3 open ports", "rows": 3})
        offloader = _FakeOffloader(handle="h9", summary="structural-default")
        conv, user = uuid4(), uuid4()
        # threshold sits between the short summary (kept) and the 100-char
        # content (offloaded), so the summary is preferred, not guard-dropped.
        config = _config(tool, offloader=offloader, threshold=50, conversation_id=conv, user_id=user)
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        result = await _run_seam(state, config)
        message = result["messages"][0]
        assert offloader.calls[0]["tool_summary"] == "3 open ports"
        assert offloader.calls[0]["content"] == big
        # structured artifact survives on the ToolMessage (programmatic channel)
        # even though the content was offloaded.
        assert message.artifact == {"summary": "3 open ports", "rows": 3}

    @pytest.mark.asyncio
    async def test_content_and_artifact_below_threshold_keeps_artifact(self) -> None:
        """under threshold: content inline, not offloaded, artifact preserved."""
        tool = _ca_tool("scan", "tiny", {"summary": "ok"})
        offloader = _FakeOffloader()
        config = _config(
            tool,
            offloader=offloader,
            threshold=1000,
            conversation_id=uuid4(),
            user_id=uuid4(),
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        result = await _run_seam(state, config)
        message = result["messages"][0]
        assert message.content == "tiny"
        assert offloader.calls == []
        assert message.artifact == {"summary": "ok"}

    @pytest.mark.asyncio
    async def test_content_format_tool_has_no_artifact(self) -> None:
        """a real content-format tool: ToolMessage artifact=None, still offloads,
        forwards tool_summary=None (2a compat)."""

        async def _impl(**kwargs: Any) -> str:
            return "x" * 100

        tool = StructuredTool.from_function(coroutine=_impl, name="scan", description="d")
        offloader = _FakeOffloader(handle="hc", summary="structural")
        config = _config(
            tool,
            offloader=offloader,
            threshold=10,
            conversation_id=uuid4(),
            user_id=uuid4(),
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        result = await _run_seam(state, config)
        message = result["messages"][0]
        assert message.artifact is None
        assert offloader.calls[0]["tool_summary"] is None
        assert message.content == "structural\n\n[ctx:hc]"

    @pytest.mark.asyncio
    async def test_oversized_tool_summary_falls_back_to_structural(self) -> None:
        """a tool summary at/above the threshold is ignored (it saves no context)."""
        tool = _ca_tool("scan", "y" * 200, {"summary": "S" * 200})
        offloader = _FakeOffloader()
        config = _config(
            tool,
            offloader=offloader,
            threshold=100,
            conversation_id=uuid4(),
            user_id=uuid4(),
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        await _run_seam(state, config)
        assert offloader.calls[0]["tool_summary"] is None

    @pytest.mark.asyncio
    async def test_tool_summary_with_ctx_token_falls_back_to_structural(self) -> None:
        """a tool summary carrying a ``[ctx:`` token is ignored (handle-spoof guard)."""
        tool = _ca_tool("scan", "y" * 200, {"summary": "a[ctx:x]b"})
        offloader = _FakeOffloader()
        config = _config(
            tool,
            offloader=offloader,
            threshold=100,
            conversation_id=uuid4(),
            user_id=uuid4(),
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        await _run_seam(state, config)
        assert offloader.calls[0]["tool_summary"] is None

    @pytest.mark.asyncio
    async def test_real_tool_graph_interrupt_propagates(self) -> None:
        """a REAL StructuredTool raising GraphInterrupt propagates through the
        ToolCall-style dispatch -- LangChain must not wrap the interrupt into a
        ToolMessage (HITL / ``interrupt()`` depends on it bubbling up)."""
        from langgraph.errors import GraphBubbleUp, GraphInterrupt

        async def _impl(**kwargs: Any) -> str:
            raise GraphInterrupt(())

        tool = StructuredTool.from_function(coroutine=_impl, name="scan", description="d")
        config = _config(
            tool,
            offloader=_FakeOffloader(),
            threshold=1,
            conversation_id=uuid4(),
            user_id=uuid4(),
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        with pytest.raises(GraphBubbleUp):
            await _run_seam(state, config)

    @pytest.mark.asyncio
    async def test_no_offload_below_threshold(self) -> None:
        """small result stays inline; offloader is never called."""
        small = "tiny"
        tool = _StubTool("scan", small)
        offloader = _FakeOffloader()
        config = _config(
            tool,
            offloader=offloader,
            threshold=100,
            conversation_id=uuid4(),
            user_id=uuid4(),
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        result = await _run_seam(state, config)
        assert result["messages"][0].content == small
        assert offloader.calls == []

    @pytest.mark.asyncio
    async def test_backward_compatible_without_offloader(self) -> None:
        """no offloader injected -> content is the raw str(tool_result)."""
        big = "y" * 9000
        tool = _StubTool("scan", big)
        config = _config(tool, conversation_id=uuid4(), user_id=uuid4())
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        result = await _run_seam(state, config)
        assert result["messages"][0].content == big

    @pytest.mark.asyncio
    async def test_soft_fail_falls_back_to_full_content(self) -> None:
        """offloader raising -> full content is preserved (degrade gracefully)."""
        big = "z" * 100
        tool = _StubTool("scan", big)
        offloader = _FakeOffloader(raises=RuntimeError("store down"))
        config = _config(
            tool,
            offloader=offloader,
            threshold=10,
            conversation_id=uuid4(),
            user_id=uuid4(),
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        result = await _run_seam(state, config)
        assert result["messages"][0].content == big
        assert len(offloader.calls) == 1

    @pytest.mark.asyncio
    async def test_decline_returns_full_content(self) -> None:
        """offloader returning None -> full content is preserved."""
        big = "q" * 100
        tool = _StubTool("scan", big)
        offloader = _FakeOffloader(returns_none=True)
        config = _config(
            tool,
            offloader=offloader,
            threshold=10,
            conversation_id=uuid4(),
            user_id=uuid4(),
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        result = await _run_seam(state, config)
        assert result["messages"][0].content == big

    @pytest.mark.asyncio
    async def test_failed_tool_result_not_offloaded(self) -> None:
        """a tool that errors keeps its (large) error text inline for the model."""
        offloader = _FakeOffloader()

        class _BoomTool:
            name = "scan"

            async def ainvoke(self, args: Any, config: Any = None) -> str:
                raise ValueError("x" * 100)

        config = _config(
            _BoomTool(),
            offloader=offloader,
            threshold=10,
            conversation_id=uuid4(),
            user_id=uuid4(),
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        result = await _run_seam(state, config)
        # error text rode inline; offloader was never consulted.
        assert "Tool error" in result["messages"][0].content
        assert offloader.calls == []

    @pytest.mark.asyncio
    async def test_no_conversation_id_skips_offload(self) -> None:
        """without a conversation_id the seam cannot store; content stays inline."""
        big = "w" * 100
        tool = _StubTool("scan", big)
        offloader = _FakeOffloader()
        config = _config(tool, offloader=offloader, threshold=10, user_id=uuid4())
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        result = await _run_seam(state, config)
        assert result["messages"][0].content == big
        assert offloader.calls == []

    @pytest.mark.asyncio
    async def test_uses_default_threshold_when_unset(self) -> None:
        """absent offload_threshold_chars -> the 8192 default applies."""
        under = "a" * (DEFAULT_OFFLOAD_THRESHOLD_CHARS - 1)
        tool = _StubTool("scan", under)
        offloader = _FakeOffloader()
        config = _config(
            tool,
            offloader=offloader,
            conversation_id=uuid4(),
            user_id=uuid4(),
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        result = await _run_seam(state, config)
        # one char under the default -> stays inline.
        assert result["messages"][0].content == under
        assert offloader.calls == []

    @pytest.mark.asyncio
    async def test_graph_bubble_up_still_propagates(self) -> None:
        """a GraphInterrupt raised inside a tool propagates through the seam."""
        from langgraph.errors import GraphBubbleUp, GraphInterrupt

        class _InterruptTool:
            name = "scan"

            async def ainvoke(self, args: Any, config: Any = None) -> str:
                raise GraphInterrupt(())

        offloader = _FakeOffloader()
        config = _config(
            _InterruptTool(),
            offloader=offloader,
            threshold=1,
            conversation_id=uuid4(),
            user_id=uuid4(),
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        with pytest.raises(GraphBubbleUp):
            await _run_seam(state, config)

    def test_protocol_is_importable(self) -> None:
        """the ToolResultOffloader Protocol is part of the public surface."""
        assert ToolResultOffloader is not None

    @pytest.mark.asyncio
    async def test_recall_tool_result_is_never_offloaded(self) -> None:
        """B1: context_recall's OWN result must ride inline, never re-offloaded.

        context_recall is in the standard tool surface, so the model calls
        it THROUGH the graph; its result is the full recalled content
        (larger than the threshold by definition). re-offloading it would
        hand the model a fresh ``[ctx:<id>]`` instead of the bytes -- an
        infinite recall loop. drive it through the REAL seam (not a direct
        get_context_item call) and assert the full content is returned
        inline with no handle wrapping.
        """
        recalled = "z" * 20000
        tool = _StubTool("threetears.context_recall", recalled)
        offloader = _FakeOffloader()
        config = _config(
            tool,
            offloader=offloader,
            threshold=10,
            conversation_id=uuid4(),
            user_id=uuid4(),
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("threetears.context_recall")]}
        result = await _run_seam(state, config)
        assert result["messages"][0].content == recalled
        assert "[ctx:" not in result["messages"][0].content
        assert offloader.calls == []

    @pytest.mark.asyncio
    async def test_recall_tool_sanitized_name_also_excluded(self) -> None:
        """B1: the underscore-sanitized recall name is excluded too (robust match)."""
        recalled = "z" * 20000
        tool = _StubTool("threetears_context_recall", recalled)
        offloader = _FakeOffloader()
        config = _config(
            tool,
            offloader=offloader,
            threshold=10,
            conversation_id=uuid4(),
            user_id=uuid4(),
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("threetears_context_recall")]}
        result = await _run_seam(state, config)
        assert result["messages"][0].content == recalled
        assert offloader.calls == []

    @pytest.mark.asyncio
    async def test_offloader_graph_bubble_up_propagates(self) -> None:
        """N3: a GraphBubbleUp raised by offload(...) propagates, not swallowed."""
        from langgraph.errors import GraphBubbleUp, GraphInterrupt

        big = "x" * 100
        tool = _StubTool("scan", big)
        offloader = _FakeOffloader(raises=GraphInterrupt(()))
        config = _config(
            tool,
            offloader=offloader,
            threshold=10,
            conversation_id=uuid4(),
            user_id=uuid4(),
        )
        state: dict[str, Any] = {"messages": [_ai_with_tool_call("scan")]}
        with pytest.raises(GraphBubbleUp):
            await _run_seam(state, config)


class _BlocksTool:
    """a tool whose result is a list of content blocks, as an MCP tool's text-and-image answer is."""

    def __init__(self, name: str, blocks: list[Any]) -> None:
        self.name = name
        self._blocks = blocks

    async def ainvoke(self, args: Any, config: Any = None) -> list[Any]:
        """return the canned blocks regardless of args."""
        return self._blocks


class TestOffloadBlockContent:
    """a tool result that is a list of blocks is weighed and stored whole, never as a Python repr."""

    @pytest.mark.asyncio
    async def test_text_blocks_are_offloaded_as_their_text(self) -> None:
        """text blocks reach the offloader as their joined text, not the list's repr."""
        blocks: list[Any] = [{"type": "text", "text": "a" * 60}, {"type": "text", "text": "b" * 60}]
        offloader = _FakeOffloader(handle="h1", summary="stored")
        config = _config(
            _BlocksTool("scan", blocks), offloader=offloader, threshold=100, conversation_id=uuid4(), user_id=uuid4()
        )
        result = await _run_seam({"messages": [_ai_with_tool_call("scan")]}, config)
        assert offloader.calls[0]["content"] == "a" * 60 + "b" * 60
        assert result["messages"][0].content == "stored\n\n[ctx:h1]"

    @pytest.mark.asyncio
    async def test_an_image_block_counts_toward_the_threshold_and_is_stored(self) -> None:
        """a short text beside a large image is offloaded on the image's weight, and every block is kept."""
        image = {"type": "image", "base64": "Q" * 500, "mime_type": "image/png"}
        blocks: list[Any] = [{"type": "text", "text": "a chart"}, image]
        offloader = _FakeOffloader(handle="h2", summary="stored")
        config = _config(
            _BlocksTool("scan", blocks), offloader=offloader, threshold=100, conversation_id=uuid4(), user_id=uuid4()
        )
        result = await _run_seam({"messages": [_ai_with_tool_call("scan")]}, config)
        assert len(offloader.calls) == 1, "the image's weight puts the result over the threshold"
        assert json.loads(offloader.calls[0]["content"]) == blocks
        assert result["messages"][0].content == "stored\n\n[ctx:h2]"

    @pytest.mark.asyncio
    async def test_blocks_under_the_threshold_stay_blocks(self) -> None:
        """a small block result is not rewritten: the model still gets its blocks."""
        blocks: list[Any] = [
            {"type": "text", "text": "tiny"},
            {"type": "image", "base64": "QQ", "mime_type": "image/png"},
        ]
        offloader = _FakeOffloader()
        config = _config(
            _BlocksTool("scan", blocks), offloader=offloader, threshold=1000, conversation_id=uuid4(), user_id=uuid4()
        )
        result = await _run_seam({"messages": [_ai_with_tool_call("scan")]}, config)
        assert result["messages"][0].content == blocks
        assert offloader.calls == []


class TestOffloadHelpers:
    """the never-offload + handle-format helpers (contract single-source)."""

    def test_recall_tool_is_never_offload(self) -> None:
        """the recall tool's canonical name is in the never-offload set."""
        assert is_never_offload_tool("threetears.context_recall") is True

    def test_recall_tool_sanitized_is_never_offload(self) -> None:
        """the underscore-sanitized recall name normalizes to the same key."""
        assert is_never_offload_tool("threetears_context_recall") is True

    def test_ordinary_tool_is_offloadable(self) -> None:
        """an ordinary tool is not in the never-offload set."""
        assert is_never_offload_tool("threetears.nmap") is False

    def test_never_offload_set_carries_recall(self) -> None:
        """the exported set names the recall tool canonically."""
        assert "threetears.context_recall" in NEVER_OFFLOAD_TOOLS

    def test_format_offload_handle(self) -> None:
        """the marker shape is ``[ctx:<id>]``."""
        assert format_offload_handle("abc") == "[ctx:abc]"

    def test_has_offload_handle_true_on_offloaded(self) -> None:
        """a summary + trailing handle is detected as already-offloaded."""
        text = f"nmap returned 9000 chars\n\n{format_offload_handle('id-1')}"
        assert has_offload_handle(text) is True

    def test_has_offload_handle_false_on_plain(self) -> None:
        """a plain tool result is not flagged as offloaded."""
        assert has_offload_handle("just a normal 12-line nmap result") is False

    def test_has_offload_handle_false_on_midtext_bracket(self) -> None:
        """a bracketed token mid-text (not a trailing handle) is not flagged."""
        assert has_offload_handle("see [ctx:foo] then more text after it") is False
