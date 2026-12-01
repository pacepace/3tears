"""unit tests for :mod:`threetears.langgraph.streaming`.

covers wire-event serialization, the :func:`parse_stream_event`
discriminated-union parser, and the full :class:`StreamingResponse`
lifecycle (idempotent terminals, mutual exclusion, error semantics,
and the :meth:`StreamingResponse.run_graph` consume loop).

test doubles substitute the :class:`StreamTransport` Protocol with
a recording fake so assertions inspect every published event without
any NATS or websocket plumbing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any
from uuid import UUID

import pytest
from langchain_core.messages import AIMessageChunk
from langgraph.types import Command
from uuid_utils import uuid7

from threetears.langgraph.streaming import (
    NO_INTERRUPT,
    NOSTREAM_TAG,
    StreamEndEvent,
    StreamErrorEvent,
    StreamingResponse,
    StreamingResponseError,
    StreamInterruptEvent,
    StreamStartEvent,
    StreamTokenEvent,
    StreamTransport,
    ToolCallEndEvent,
    ToolCallProgressEvent,
    ToolCallStartEvent,
    PendingInterrupt,
    detect_interrupt,
    detect_interrupts,
    parse_stream_event,
    render_interrupt_prompt,
)


def _new_uuid() -> UUID:
    """build a fresh UUID v7 for test wiring.

    :return: time-ordered UUID
    :rtype: UUID
    """
    return UUID(str(uuid7()))


class _RecordingTransport:
    """:class:`StreamTransport` test double recording every publish.

    captures payload bytes and parses each into the discriminated
    union for inspection. tests assert on the parsed event sequence,
    not raw bytes, so changes to envelope shapes that do not break
    the wire compile here.
    """

    def __init__(self) -> None:
        """initialize empty recording lists.

        :return: nothing
        :rtype: None
        """
        self.payloads: list[bytes] = []
        self.publish_failure: Exception | None = None

    async def publish(self, payload: bytes) -> None:
        """record one publish call (or raise the configured failure).

        :param payload: serialized envelope bytes
        :ptype payload: bytes
        :return: nothing
        :rtype: None
        """
        if self.publish_failure is not None:
            raise self.publish_failure
        self.payloads.append(payload)

    @property
    def events(self) -> list[Any]:
        """return parsed events for assertion-friendly inspection.

        :return: parsed envelope list
        :rtype: list[Any]
        """
        return [parse_stream_event(p) for p in self.payloads]


class _MockChunk:
    """LLM streaming chunk stand-in carrying a string ``content``.

    matches the duck-typed shape :func:`_extract_token` consults on
    ``on_chat_model_stream`` events.
    """

    def __init__(self, content: str) -> None:
        """initialize the mock chunk.

        :param content: token text
        :ptype content: str
        :return: nothing
        :rtype: None
        """
        self.content = content


class _StubGraph:
    """compiled-graph test double exposing a programmable event stream.

    matches the duck-typed surface
    :meth:`StreamingResponse.run_graph` consumes
    (``compiled_graph.astream_events(state, config=..., version="v2")``).
    """

    def __init__(self, events: list[Any] | BaseException) -> None:
        """capture either a list of events (with optional exception sentinels) or a bare exception.

        :param events: events to yield, with optional exception sentinels,
            or a bare exception to raise immediately on the first iteration
        :ptype events: list[Any] | BaseException
        :return: nothing
        :rtype: None
        """
        self._events = events

    def astream_events(
        self,
        state: dict[str, Any],
        *,
        config: dict[str, Any],
        version: str,
    ) -> Any:
        """return an async iterator over the configured events.

        :param state: incoming state (unused; required by the contract)
        :ptype state: dict[str, Any]
        :param config: incoming config (unused; required by the contract)
        :ptype config: dict[str, Any]
        :param version: astream_events version literal ("v2")
        :ptype version: str
        :return: async generator of event dicts
        :rtype: Any
        """
        events = self._events

        async def _gen() -> Any:
            """yield each configured event in order, raising on exception sentinel."""
            if isinstance(events, BaseException):
                raise events
            for evt in events:
                if isinstance(evt, BaseException):
                    raise evt
                yield evt

        return _gen()


# ---------------------------------------------------------------------------
# Wire serialization tests
# ---------------------------------------------------------------------------


class TestStreamStartEventSerialization:
    """:class:`StreamStartEvent` serializes with stable shape."""

    def test_type_discriminator(self) -> None:
        """``type`` field renders the literal ``stream_start``."""
        evt = StreamStartEvent(
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        data = json.loads(evt.model_dump_json())
        assert data["type"] == "stream_start"

    def test_correlation_id_renders_as_string(self) -> None:
        """correlation_id renders as the canonical UUID string."""
        cid = _new_uuid()
        evt = StreamStartEvent(correlation_id=cid, conversation_id=_new_uuid())
        data = json.loads(evt.model_dump_json())
        assert data["correlation_id"] == str(cid)


class TestStreamTokenEventSerialization:
    """:class:`StreamTokenEvent` serializes with stable shape."""

    def test_type_and_token(self) -> None:
        """``type`` is ``stream_token`` and ``token`` round-trips verbatim."""
        evt = StreamTokenEvent(correlation_id=_new_uuid(), token="hello")
        data = json.loads(evt.model_dump_json())
        assert data["type"] == "stream_token"
        assert data["token"] == "hello"


class TestStreamEndEventSerialization:
    """:class:`StreamEndEvent` serializes with stable shape."""

    def test_type_and_content(self) -> None:
        """``type`` is ``stream_end`` and ``content`` round-trips verbatim."""
        evt = StreamEndEvent(
            correlation_id=_new_uuid(),
            content="full response",
            duration_ms=42,
        )
        data = json.loads(evt.model_dump_json())
        assert data["type"] == "stream_end"
        assert data["content"] == "full response"
        assert data["duration_ms"] == 42

    def test_metadata_defaults_empty(self) -> None:
        """``metadata`` defaults to an empty dict when no caller supplies it."""
        evt = StreamEndEvent(
            correlation_id=_new_uuid(),
            content="x",
        )
        assert evt.metadata == {}
        assert json.loads(evt.model_dump_json())["metadata"] == {}

    def test_metadata_round_trips_through_parse(self) -> None:
        """``metadata`` survives serialize -> :func:`parse_stream_event`."""
        cid = _new_uuid()
        meta = {"tool_calls": ["lookup"], "status": "completed", "pending_grants": []}
        payload = (
            StreamEndEvent(
                correlation_id=cid,
                content="done",
                metadata=meta,
            )
            .model_dump_json()
            .encode("utf-8")
        )
        evt = parse_stream_event(payload)
        assert isinstance(evt, StreamEndEvent)
        assert evt.metadata == meta


class TestStreamErrorEventSerialization:
    """:class:`StreamErrorEvent` serializes with the new failure shape."""

    def test_type_code_message(self) -> None:
        """``type`` is ``stream_error`` and code/message round-trip."""
        evt = StreamErrorEvent(
            correlation_id=_new_uuid(),
            code="AGENT_FAILED",
            message="upstream gateway error",
            duration_ms=1234,
        )
        data = json.loads(evt.model_dump_json())
        assert data["type"] == "stream_error"
        assert data["code"] == "AGENT_FAILED"
        assert data["message"] == "upstream gateway error"
        assert data["duration_ms"] == 1234


class TestParseStreamEvent:
    """:func:`parse_stream_event` dispatches through the discriminator."""

    def test_parses_stream_start(self) -> None:
        """``type=stream_start`` payload returns :class:`StreamStartEvent`."""
        cid = _new_uuid()
        conv = _new_uuid()
        payload = (
            StreamStartEvent(
                correlation_id=cid,
                conversation_id=conv,
            )
            .model_dump_json()
            .encode("utf-8")
        )
        evt = parse_stream_event(payload)
        assert isinstance(evt, StreamStartEvent)
        assert evt.correlation_id == cid
        assert evt.conversation_id == conv

    def test_parses_stream_token(self) -> None:
        """``type=stream_token`` payload returns :class:`StreamTokenEvent`."""
        cid = _new_uuid()
        payload = (
            StreamTokenEvent(
                correlation_id=cid,
                token="hi",
            )
            .model_dump_json()
            .encode("utf-8")
        )
        evt = parse_stream_event(payload)
        assert isinstance(evt, StreamTokenEvent)
        assert evt.token == "hi"

    def test_parses_stream_end(self) -> None:
        """``type=stream_end`` payload returns :class:`StreamEndEvent`."""
        cid = _new_uuid()
        payload = (
            StreamEndEvent(
                correlation_id=cid,
                content="done",
            )
            .model_dump_json()
            .encode("utf-8")
        )
        evt = parse_stream_event(payload)
        assert isinstance(evt, StreamEndEvent)
        assert evt.content == "done"

    def test_parses_stream_error(self) -> None:
        """``type=stream_error`` payload returns :class:`StreamErrorEvent`."""
        cid = _new_uuid()
        payload = (
            StreamErrorEvent(
                correlation_id=cid,
                code="X",
                message="boom",
            )
            .model_dump_json()
            .encode("utf-8")
        )
        evt = parse_stream_event(payload)
        assert isinstance(evt, StreamErrorEvent)
        assert evt.code == "X"
        assert evt.message == "boom"

    def test_parses_tool_call_start(self) -> None:
        """``type=tool_call_start`` payload returns :class:`ToolCallStartEvent`."""
        payload = (
            ToolCallStartEvent(
                correlation_id=_new_uuid(),
                tool_name="search",
                arguments_summary="q=...",
            )
            .model_dump_json()
            .encode("utf-8")
        )
        evt = parse_stream_event(payload)
        assert isinstance(evt, ToolCallStartEvent)
        assert evt.tool_name == "search"

    def test_parses_tool_call_end(self) -> None:
        """``type=tool_call_end`` payload returns :class:`ToolCallEndEvent`."""
        payload = (
            ToolCallEndEvent(
                correlation_id=_new_uuid(),
                tool_name="search",
                success=True,
                elapsed_ms=12,
            )
            .model_dump_json()
            .encode("utf-8")
        )
        evt = parse_stream_event(payload)
        assert isinstance(evt, ToolCallEndEvent)
        assert evt.success is True
        assert evt.elapsed_ms == 12

    def test_parses_tool_call_progress(self) -> None:
        """``type=tool_call_progress`` payload returns :class:`ToolCallProgressEvent`."""
        payload = (
            ToolCallProgressEvent(
                correlation_id=_new_uuid(),
                tool_name="slow",
                elapsed_ms=2000,
                sequence=2,
            )
            .model_dump_json()
            .encode("utf-8")
        )
        evt = parse_stream_event(payload)
        assert isinstance(evt, ToolCallProgressEvent)
        assert evt.sequence == 2

    def test_rejects_unknown_type(self) -> None:
        """unknown ``type`` raises :class:`pydantic.ValidationError`."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            parse_stream_event(b'{"type": "unknown", "correlation_id": "x"}')


# ---------------------------------------------------------------------------
# StreamingResponse lifecycle tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestStreamingResponseLifecycle:
    """:class:`StreamingResponse` enforces start -> emit* -> terminal order."""

    async def test_start_publishes_stream_start_once(self) -> None:
        """:meth:`start` emits exactly one :class:`StreamStartEvent`."""
        transport = _RecordingTransport()
        cid = _new_uuid()
        conv = _new_uuid()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=cid,
            conversation_id=conv,
        )
        await stream.start()
        await stream.start()  # idempotent
        assert len(transport.events) == 1
        evt = transport.events[0]
        assert isinstance(evt, StreamStartEvent)
        assert evt.correlation_id == cid
        assert evt.conversation_id == conv

    async def test_emit_token_accumulates_and_publishes(self) -> None:
        """tokens emit in order and accumulate on the running buffer."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.emit_token("Hello")
        await stream.emit_token(", world")
        token_events = [e for e in transport.events if isinstance(e, StreamTokenEvent)]
        assert [e.token for e in token_events] == ["Hello", ", world"]
        assert stream.accumulated_content == "Hello, world"

    async def test_emit_token_drops_empty_token(self) -> None:
        """empty-string tokens never reach the wire."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.emit_token("")
        token_events = [e for e in transport.events if isinstance(e, StreamTokenEvent)]
        assert token_events == []

    async def test_emit_keepalive_publishes_turn_level_progress(self) -> None:
        """turn-level keepalive emits progress with EMPTY tool_name + monotonic seq (LRT-02)."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.emit_keepalive(elapsed_ms=10000)
        await stream.emit_keepalive(elapsed_ms=20000)
        keepalives = [e for e in transport.events if isinstance(e, ToolCallProgressEvent)]
        # empty tool_name marks the turn-level keepalive (vs a per-tool progress).
        assert [e.tool_name for e in keepalives] == ["", ""]
        assert [e.sequence for e in keepalives] == [1, 2]
        assert [e.elapsed_ms for e in keepalives] == [10000, 20000]

    async def test_emit_keepalive_after_terminal_is_noop(self) -> None:
        """a keepalive after the stream closes is silently dropped (no late wire write)."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.end()
        await stream.emit_keepalive(elapsed_ms=5000)
        keepalives = [e for e in transport.events if isinstance(e, ToolCallProgressEvent)]
        assert keepalives == []

    async def test_end_publishes_stream_end_with_accumulated_content(self) -> None:
        """:meth:`end` carries the running accumulated content."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.emit_token("part1")
        await stream.emit_token(" part2")
        await stream.end()
        end_events = [e for e in transport.events if isinstance(e, StreamEndEvent)]
        assert len(end_events) == 1
        assert end_events[0].content == "part1 part2"
        assert stream.closed is True

    async def test_end_carries_supplied_metadata(self) -> None:
        """:meth:`end` forwards caller metadata onto the terminal envelope."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.end(metadata={"status": "completed"})
        end_events = [e for e in transport.events if isinstance(e, StreamEndEvent)]
        assert len(end_events) == 1
        assert end_events[0].metadata == {"status": "completed"}

    async def test_end_mirrors_conversation_id_onto_terminal(self) -> None:
        """:meth:`end` carries the conversation_id (redundant with the start)."""
        conv = _new_uuid()
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=conv,
        )
        await stream.start()
        await stream.end()
        end_events = [e for e in transport.events if isinstance(e, StreamEndEvent)]
        assert len(end_events) == 1
        assert end_events[0].conversation_id == conv

    async def test_replace_content_sets_accumulated_buffer(self) -> None:
        """:meth:`replace_content` makes the terminal carry the new text.

        a draft that already streamed can be superseded by a revision or a
        blocked-query re-run; resetting the buffer makes
        :class:`StreamEndEvent.content` authoritative rather than stale.
        """
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.emit_token("stale draft")
        stream.replace_content("revised answer")
        await stream.emit_token(" + footer")
        await stream.end()
        end_events = [e for e in transport.events if isinstance(e, StreamEndEvent)]
        assert end_events[0].content == "revised answer + footer"

    async def test_replace_content_clears_for_rerun(self) -> None:
        """:meth:`replace_content` with ``""`` clears ahead of a re-run."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.emit_token("blocked draft")
        stream.replace_content("")
        await stream.emit_token("corrected answer")
        assert stream.accumulated_content == "corrected answer"

    async def test_replace_content_noop_when_closed(self) -> None:
        """:meth:`replace_content` no-ops after a terminal has fired."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.emit_token("final")
        await stream.end()
        stream.replace_content("too late")
        assert stream.accumulated_content == "final"

    async def test_end_is_idempotent(self) -> None:
        """second :meth:`end` call no-ops without a wire emit."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.end()
        await stream.end()
        end_events = [e for e in transport.events if isinstance(e, StreamEndEvent)]
        assert len(end_events) == 1

    async def test_error_publishes_stream_error(self) -> None:
        """:meth:`error` emits one :class:`StreamErrorEvent`."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.error(code="AGENT_FAILED", message="boom")
        err_events = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert len(err_events) == 1
        assert err_events[0].code == "AGENT_FAILED"
        assert err_events[0].message == "boom"
        assert stream.closed is True

    async def test_error_is_idempotent(self) -> None:
        """second :meth:`error` call no-ops without a wire emit."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.error(code="X", message="m")
        await stream.error(code="X", message="m")
        err_events = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert len(err_events) == 1

    async def test_end_after_error_raises(self) -> None:
        """:meth:`end` after :meth:`error` raises the lifecycle error."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.error(code="X", message="m")
        with pytest.raises(StreamingResponseError):
            await stream.end()

    async def test_error_after_end_raises(self) -> None:
        """:meth:`error` after :meth:`end` raises the lifecycle error."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.end()
        with pytest.raises(StreamingResponseError):
            await stream.error(code="X", message="m")

    async def test_emits_after_terminal_no_op(self) -> None:
        """token/tool emits after a terminal silently no-op."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.end()
        # these should not reach the wire and should not raise.
        await stream.emit_token("late")
        await stream.emit_tool_call_start(tool_name="t", arguments_summary="x")
        await stream.emit_tool_call_progress(tool_name="t", elapsed_ms=1, sequence=1)
        await stream.emit_tool_call_end(tool_name="t", success=True, elapsed_ms=1)
        # still only the start + end on the wire.
        kinds = [type(e).__name__ for e in transport.events]
        assert kinds == ["StreamStartEvent", "StreamEndEvent"]

    async def test_tool_call_start_progress_end_emits(self) -> None:
        """tool-call observation events round-trip in order."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        await stream.emit_tool_call_start(tool_name="search", arguments_summary="q=...")
        await stream.emit_tool_call_progress(tool_name="search", elapsed_ms=1000, sequence=1)
        await stream.emit_tool_call_progress(tool_name="search", elapsed_ms=2000, sequence=2)
        await stream.emit_tool_call_end(tool_name="search", success=True, elapsed_ms=2500)
        await stream.end()

        kinds = [type(e).__name__ for e in transport.events]
        assert kinds == [
            "StreamStartEvent",
            "ToolCallStartEvent",
            "ToolCallProgressEvent",
            "ToolCallProgressEvent",
            "ToolCallEndEvent",
            "StreamEndEvent",
        ]

    async def test_duration_ms_uses_explicit_start_time(self) -> None:
        """``duration_ms`` is computed from the supplied monotonic value."""
        transport = _RecordingTransport()
        backdated = time.monotonic() - 1.5
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            start_time_monotonic=backdated,
        )
        await stream.start()
        await stream.end()
        end_events = [e for e in transport.events if isinstance(e, StreamEndEvent)]
        assert end_events[0].duration_ms >= 1400
        assert end_events[0].duration_ms < 3000

    async def test_publish_failure_does_not_break_lifecycle(self) -> None:
        """a transport error during emit is swallowed; lifecycle continues.

        regression guard: a wire failure mid-stream must not stop the
        terminal from firing on the same instance. callers depend on
        the terminal as the lifecycle exit signal.
        """
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        await stream.start()
        # fail one token publish, then keep going.
        transport.publish_failure = RuntimeError("nats down")
        await stream.emit_token("dropped")
        transport.publish_failure = None
        await stream.emit_token("survived")
        await stream.end()

        token_events = [e for e in transport.events if isinstance(e, StreamTokenEvent)]
        # the failed publish never reached transport.payloads, but the
        # accumulated content includes both tokens.
        assert [e.token for e in token_events] == ["survived"]
        assert stream.accumulated_content == "droppedsurvived"
        end_events = [e for e in transport.events if isinstance(e, StreamEndEvent)]
        assert len(end_events) == 1


# ---------------------------------------------------------------------------
# StreamingResponse.run_graph tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestStreamingResponseRunGraph:
    """:meth:`StreamingResponse.run_graph` consume loop semantics."""

    async def test_emits_start_tokens_end_in_order(self) -> None:
        """on success path: stream_start, tokens, stream_end, return state."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        graph = _StubGraph(
            [
                {"event": "on_chat_model_stream", "data": {"chunk": _MockChunk("Hi")}},
                {"event": "on_chat_model_stream", "data": {"chunk": _MockChunk(" there")}},
                {"event": "on_chain_end", "data": {"output": {"summary": "ok"}}},
            ]
        )
        result = await stream.run_graph(graph, {"messages": []}, {})

        kinds = [type(e).__name__ for e in transport.events]
        assert kinds == [
            "StreamStartEvent",
            "StreamTokenEvent",
            "StreamTokenEvent",
            "StreamEndEvent",
        ]
        end_evt = [e for e in transport.events if isinstance(e, StreamEndEvent)][0]
        assert end_evt.content == "Hi there"
        assert result["summary"] == "ok"

    async def test_streams_the_text_blocks_of_a_tool_bound_model(self) -> None:
        """a chat model with tools bound streams content blocks, not strings; its text still streams.

        regression: langchain-anthropic with tools bound streams ``[{"type": "text", ...}]``
        chunks, and only string content used to pass, so every token of the reply was dropped
        and ``stream_end`` carried nothing. tool_use, input_json_delta and thinking blocks are
        not reply text and stay out.
        """
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )

        def _blocks(*blocks: dict[str, Any]) -> dict[str, Any]:
            return {"event": "on_chat_model_stream", "data": {"chunk": AIMessageChunk(content=list(blocks))}}

        graph = _StubGraph(
            [
                _blocks({"type": "thinking", "thinking": "THINKING LEAK", "index": 0}),
                _blocks({"type": "text", "text": "Saved", "index": 1}),
                _blocks({"type": "tool_use", "id": "t1", "name": "read_note", "input": {}, "index": 2}),
                _blocks({"type": "input_json_delta", "partial_json": '{"JSON LEAK"', "index": 2}),
                _blocks({"type": "text", "text": " the note.", "index": 3}),
                {"event": "on_chat_model_stream", "data": {"chunk": AIMessageChunk(content="")}},
            ]
        )
        await stream.run_graph(graph, {"messages": []}, {})

        token_texts = [e.token for e in transport.events if isinstance(e, StreamTokenEvent)]
        assert token_texts == ["Saved", " the note."]
        end_evt = [e for e in transport.events if isinstance(e, StreamEndEvent)][0]
        assert end_evt.content == "Saved the note."

    async def test_run_graph_accepts_a_command_resume_without_crashing(self) -> None:
        """``run_graph`` drives a resume with a ``Command`` (not a dict) — the streaming twin of
        ``ainvoke(Command(resume=...))`` for a checkpointed graph paused at an ``interrupt``.

        Regression for the HITL-resume crash: ``dict(Command)`` raises
        ``TypeError: 'Command' object is not iterable``, so the old ``final_state = dict(state)``
        crashed on EVERY confirm-mode resume. The guard seeds ``{}`` for a non-mapping state; the
        authoritative result still comes from the merged ``on_chain_end`` output.
        """
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        graph = _StubGraph(
            [
                {"event": "on_chat_model_stream", "data": {"chunk": _MockChunk("done")}},
                {"event": "on_chain_end", "data": {"output": {"applied": True}}},
            ]
        )

        result = await stream.run_graph(graph, Command(resume="approve"), {})

        assert result["applied"] is True, "the resume's on_chain_end output is the authoritative result"
        kinds = [type(e).__name__ for e in transport.events]
        assert kinds == ["StreamStartEvent", "StreamTokenEvent", "StreamEndEvent"]

    async def test_drops_tokens_tagged_nostream(self) -> None:
        """``on_chat_model_stream`` events tagged NOSTREAM_TAG are dropped.

        regression guard: an internal model call inside a node (an
        adversarial reviewer refuting a draft) emits chat-model tokens that
        the run loop would otherwise accumulate verbatim into the
        user-facing answer. tagging the call NOSTREAM_TAG must keep its
        tokens out of the stream while the untagged answer tokens pass.
        """
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        graph = _StubGraph(
            [
                {"event": "on_chat_model_stream", "data": {"chunk": _MockChunk("answer")}},
                {
                    "event": "on_chat_model_stream",
                    "tags": [NOSTREAM_TAG],
                    "data": {"chunk": _MockChunk("REVIEWER LEAK")},
                },
                {"event": "on_chat_model_stream", "data": {"chunk": _MockChunk(" tail")}},
            ]
        )
        await stream.run_graph(graph, {"messages": []}, {})

        end_evt = [e for e in transport.events if isinstance(e, StreamEndEvent)][0]
        assert end_evt.content == "answer tail"
        token_texts = [e.token for e in transport.events if isinstance(e, StreamTokenEvent)]
        assert "REVIEWER LEAK" not in token_texts

    async def test_emits_stream_error_on_graph_exception(self) -> None:
        """graph exception fires :class:`StreamErrorEvent`, not empty end.

        regression guard for the UX bug:
        ``StreamEndEvent(content="")`` looks indistinguishable from a
        successful empty response. the new contract puts the failure
        on a typed error envelope so consumers branch on it.
        """
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        graph = _StubGraph(
            [
                {"event": "on_chat_model_stream", "data": {"chunk": _MockChunk("partial")}},
                RuntimeError("LLM exploded"),
            ]
        )

        with pytest.raises(RuntimeError, match="LLM exploded"):
            await stream.run_graph(graph, {"messages": []}, {})

        # exactly one terminal: stream_error, NOT stream_end.
        end_events = [e for e in transport.events if isinstance(e, StreamEndEvent)]
        err_events = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert end_events == []
        assert len(err_events) == 1
        assert err_events[0].code == "AGENT_FAILED"
        assert "LLM exploded" in err_events[0].message

    async def test_emits_stream_error_on_immediate_failure(self) -> None:
        """graph that raises before yielding still fires error terminal."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        graph = _StubGraph(RuntimeError("dead"))

        with pytest.raises(RuntimeError):
            await stream.run_graph(graph, {}, {})

        kinds = [type(e).__name__ for e in transport.events]
        assert kinds == ["StreamStartEvent", "StreamErrorEvent"]

    async def test_emits_stream_error_on_cancelled(self) -> None:
        """asyncio cancellation fires error terminal then re-raises."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        graph = _StubGraph(
            [
                {"event": "on_chat_model_stream", "data": {"chunk": _MockChunk("partial")}},
                asyncio.CancelledError(),
            ]
        )

        with pytest.raises(asyncio.CancelledError):
            await stream.run_graph(graph, {}, {})

        err_events = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert len(err_events) == 1
        assert err_events[0].code == "AGENT_CANCELLED"

    async def test_handles_v2_chunk_under_data_chunk_key(self) -> None:
        """LangGraph v2 chunk shape ``data["chunk"]`` extracts cleanly."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        graph = _StubGraph(
            [
                {"event": "on_chat_model_stream", "data": {"chunk": _MockChunk("a")}},
                {"event": "on_chat_model_stream", "data": {"chunk": _MockChunk("b")}},
            ]
        )
        await stream.run_graph(graph, {}, {})
        end_evt = [e for e in transport.events if isinstance(e, StreamEndEvent)][0]
        assert end_evt.content == "ab"

    async def test_handles_legacy_bare_chunk_under_data(self) -> None:
        """legacy mock shape with bare chunk under ``data`` still works."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )
        graph = _StubGraph(
            [
                {"event": "on_chat_model_stream", "data": _MockChunk("legacy")},
            ]
        )
        await stream.run_graph(graph, {}, {})
        end_evt = [e for e in transport.events if isinstance(e, StreamEndEvent)][0]
        assert end_evt.content == "legacy"


# ---------------------------------------------------------------------------
# StreamTransport Protocol satisfaction
# ---------------------------------------------------------------------------


def test_recording_transport_satisfies_protocol() -> None:
    """:class:`_RecordingTransport` is a structural :class:`StreamTransport`."""
    t: StreamTransport = _RecordingTransport()
    assert hasattr(t, "publish")


# ---------------------------------------------------------------------------
# Interrupt surfacing (HITL pause terminal) -- v0.13.9 change #1
# ---------------------------------------------------------------------------


class _Interrupt:
    """LangGraph ``Interrupt`` stand-in carrying the value a node passed to ``interrupt(...)``."""

    def __init__(self, value: Any) -> None:
        self.value = value


class _Snapshot:
    """``StateSnapshot`` stand-in exposing pending interrupts (and ``next`` when paused)."""

    def __init__(self, interrupts: list[Any]) -> None:
        self.interrupts = interrupts
        self.next = ("exploit_node",) if interrupts else ()
        self.tasks: tuple[Any, ...] = ()


class _InterruptingGraph(_StubGraph):
    """a checkpointer-backed :class:`_StubGraph` whose ``aget_state`` reports a snapshot (or raises).

    a non-None ``checkpointer`` marks the graph as interruptible; passing a ``BaseException`` as the
    snapshot makes ``aget_state`` raise (the transient-checkpointer-failure path).
    """

    def __init__(self, events: list[Any], snapshot: Any) -> None:
        super().__init__(events)
        self._snapshot = snapshot
        self.checkpointer = object()

    async def aget_state(self, config: dict[str, Any]) -> Any:
        if isinstance(self._snapshot, BaseException):
            raise self._snapshot
        return self._snapshot


def _stream(transport: _RecordingTransport) -> StreamingResponse:
    return StreamingResponse(
        transport=transport,
        correlation_id=_new_uuid(),
        conversation_id=_new_uuid(),
    )


class TestStreamInterruptEventSerialization:
    def test_type_and_payload_round_trip(self) -> None:
        evt = StreamInterruptEvent(
            correlation_id=_new_uuid(),
            payload={"action": "exploit.approve", "target": "10.0.0.1"},
            conversation_id=_new_uuid(),
        )
        data = json.loads(evt.model_dump_json())
        assert data["type"] == "stream_interrupt"
        assert data["payload"] == {"action": "exploit.approve", "target": "10.0.0.1"}
        parsed = parse_stream_event(evt.model_dump_json())
        assert isinstance(parsed, StreamInterruptEvent)
        assert parsed.payload == {"action": "exploit.approve", "target": "10.0.0.1"}


class TestRunGraphInterrupt:
    @pytest.mark.asyncio
    async def test_paused_graph_emits_interrupt_not_end(self) -> None:
        transport = _RecordingTransport()
        prompt = {"action": "exploit.approve", "target": "10.0.0.1"}
        graph = _InterruptingGraph(
            [{"event": "on_chain_end", "data": {"output": {}}}],
            _Snapshot([_Interrupt(prompt)]),
        )
        result = await _stream(transport).run_graph(graph, {"messages": []}, {})

        kinds = {type(e).__name__ for e in transport.events}
        assert "StreamInterruptEvent" in kinds
        assert "StreamEndEvent" not in kinds  # a pause is NOT a (silent empty) end
        evt = next(e for e in transport.events if isinstance(e, StreamInterruptEvent))
        assert evt.payload == prompt
        assert result["__interrupt__"] == prompt  # the synchronous caller sees the stash too

    @pytest.mark.asyncio
    async def test_interrupt_from_task_level_snapshot(self) -> None:
        # older snapshot shape: interrupts live on the pending tasks, not snapshot.interrupts.
        transport = _RecordingTransport()
        snapshot = _Snapshot([])

        class _Task:
            interrupts = (_Interrupt("approve?"),)

        snapshot.tasks = (_Task(),)
        graph = _InterruptingGraph([{"event": "on_chain_end", "data": {"output": {}}}], snapshot)
        await _stream(transport).run_graph(graph, {"messages": []}, {})
        evt = next(e for e in transport.events if isinstance(e, StreamInterruptEvent))
        assert evt.payload == "approve?"

    @pytest.mark.asyncio
    async def test_unpaused_graph_with_aget_state_ends_normally(self) -> None:
        transport = _RecordingTransport()
        graph = _InterruptingGraph([{"event": "on_chain_end", "data": {"output": {}}}], _Snapshot([]))
        await _stream(transport).run_graph(graph, {"messages": []}, {})
        kinds = {type(e).__name__ for e in transport.events}
        assert "StreamEndEvent" in kinds
        assert "StreamInterruptEvent" not in kinds

    @pytest.mark.asyncio
    async def test_graph_without_aget_state_ends_normally(self) -> None:
        # no checkpointer -> no aget_state -> cannot interrupt (back-compat with the stub graph).
        transport = _RecordingTransport()
        graph = _StubGraph([{"event": "on_chain_end", "data": {"output": {}}}])
        await _stream(transport).run_graph(graph, {"messages": []}, {})
        assert any(isinstance(e, StreamEndEvent) for e in transport.events)

    @pytest.mark.asyncio
    async def test_interrupt_terminal_is_mutually_exclusive_with_end(self) -> None:
        stream = _stream(_RecordingTransport())
        await stream.start()
        await stream.interrupt(payload={"q": "approve?"})
        with pytest.raises(StreamingResponseError):
            await stream.end()

    @pytest.mark.asyncio
    async def test_checkpointer_aget_state_failure_fires_error_not_empty_end(self) -> None:
        # Critic W2: a checkpointer-backed graph whose post-run state query fails must surface an
        # error terminal, never be swallowed as "no interrupt" -> empty StreamEndEvent (silent hang).
        transport = _RecordingTransport()
        graph = _InterruptingGraph(
            [{"event": "on_chain_end", "data": {"output": {}}}], RuntimeError("checkpointer blip")
        )
        with pytest.raises(RuntimeError):
            await _stream(transport).run_graph(graph, {"messages": []}, {})
        kinds = {type(e).__name__ for e in transport.events}
        assert "StreamErrorEvent" in kinds
        assert "StreamEndEvent" not in kinds


class TestDetectInterruptPublic:
    """the public :func:`detect_interrupt` is the single source of truth for the NON-streaming path.

    the SDK's ``ainvoke`` consumer reads a pending HITL pause through this wrapper rather than
    re-deriving the snapshot shape; these tests pin the public surface (payload + sentinel) so the
    non-streaming consumer and the streaming :meth:`StreamingResponse.run_graph` stay in lockstep.
    """

    @pytest.mark.asyncio
    async def test_detect_interrupt_public_returns_payload(self) -> None:
        prompt = {"action": "exploit.approve", "target": "10.0.0.1"}
        graph = _InterruptingGraph([], _Snapshot([_Interrupt(prompt)]))
        result = await detect_interrupt(graph, {})
        assert result == prompt
        assert result is not NO_INTERRUPT

    @pytest.mark.asyncio
    async def test_detect_interrupt_public_returns_sentinel_when_unpaused(self) -> None:
        graph = _InterruptingGraph([], _Snapshot([]))
        result = await detect_interrupt(graph, {})
        assert result is NO_INTERRUPT


class _IdentifiedInterrupt:
    """LangGraph ``Interrupt`` stand-in carrying its id too."""

    def __init__(self, interrupt_id: str, value: Any) -> None:
        self.id = interrupt_id
        self.value = value


class TestDetectInterrupts:
    """every pending interrupt comes back with the id that resumes exactly it."""

    @pytest.mark.asyncio
    async def test_returns_each_interrupt_with_its_id(self) -> None:
        graph = _InterruptingGraph(
            [], _Snapshot([_IdentifiedInterrupt("a", {"x": 1}), _IdentifiedInterrupt("b", None)])
        )
        assert await detect_interrupts(graph, {}) == [
            PendingInterrupt(id="a", value={"x": 1}),
            PendingInterrupt(id="b", value=None),
        ]

    @pytest.mark.asyncio
    async def test_empty_when_not_paused_or_without_a_checkpointer(self) -> None:
        assert await detect_interrupts(_InterruptingGraph([], _Snapshot([])), {}) == []
        assert await detect_interrupts(_StubGraph([]), {}) == []

    @pytest.mark.asyncio
    async def test_a_failing_checkpointer_propagates(self) -> None:
        with pytest.raises(RuntimeError):
            await detect_interrupts(_InterruptingGraph([], RuntimeError("blip")), {})


class TestRenderInterruptPrompt:
    """the shared generic renderer: stringify the payload + a continue hint, single source of truth.

    every interrupt surface (the SDK's synchronous reply + channel delivery, the hub's WS terminal)
    renders through this one function so a pause looks identical everywhere.
    """

    def test_includes_payload_and_hint(self) -> None:
        out = render_interrupt_prompt({"action": "exploit.approve"})
        assert "exploit.approve" in out
        assert "approve" in out.lower()
        assert "deny" in out.lower()

    def test_blank_payload_falls_back_to_hint_only(self) -> None:
        assert render_interrupt_prompt("") == "Reply to approve or deny to continue."
        assert render_interrupt_prompt("   ") == "Reply to approve or deny to continue."

    def test_none_payload_renders_hint_not_literal_none(self) -> None:
        # regression: a None payload must not render the literal string "None".
        out = render_interrupt_prompt(None)
        assert out == "Reply to approve or deny to continue."
        assert "None" not in out

    def test_renders_hitl_action_request_not_raw_dict(self) -> None:
        # regression: the LangChain human-in-the-loop middleware interrupt shape
        # (action_requests / review_configs) leaked to Slack as a raw str(dict) blob.
        # it must render as a clean human approval prompt naming the tool + its args.
        payload = {
            "action_requests": [
                {
                    "name": "pentest.metasploit",
                    "args": {
                        "module": "auxiliary/scanner/ssh/ssh_version",
                        "options": {"RHOSTS": "10.23.68.16"},
                    },
                    "description": "Approval required before running pentest.metasploit.",
                }
            ],
            "review_configs": [{"action_name": "pentest.metasploit", "allowed_decisions": ["approve", "reject"]}],
        }
        out = render_interrupt_prompt(payload)
        assert "pentest.metasploit" in out
        assert "auxiliary/scanner/ssh/ssh_version" in out
        assert "10.23.68.16" in out
        assert "approve" in out.lower()
        assert "reject" in out.lower()
        # NOT the raw python-dict dump
        assert "action_requests" not in out
        assert "'name':" not in out

    def test_renders_a_question_block_with_its_choices(self) -> None:
        payload = {
            "action_requests": [],
            "review_configs": [],
            "request": {
                "kind": "question",
                "text": "Which sheet next?",
                "answer_shape": {"type": "choose_one", "choices": ["Sheet A", "Sheet B"]},
            },
        }
        out = render_interrupt_prompt(payload)
        assert out.startswith("Which sheet next?")
        assert "  • Sheet A" in out and "  • Sheet B" in out
        assert "request" not in out and "answer_shape" not in out

    def test_renders_a_yes_no_question_and_a_message(self) -> None:
        question = {"request": {"kind": "question", "text": "Train now?", "answer_shape": {"type": "yes_no"}}}
        assert render_interrupt_prompt(question) == "Train now?\n\nReply *yes* or *no*."
        assert render_interrupt_prompt({"request": {"kind": "message", "text": "Done."}}) == "Done."

    def test_an_approval_with_a_request_block_still_renders_as_an_approval(self) -> None:
        payload = {
            "action_requests": [{"name": "send_mail", "args": {"to": "x"}}],
            "request": {"kind": "approval"},
        }
        assert "Approval required to run `send_mail`" in render_interrupt_prompt(payload)

    def test_renders_multiple_action_requests(self) -> None:
        payload = {
            "action_requests": [
                {"name": "pentest.zap", "args": {"target": "a"}},
                {"name": "pentest.sqlmap", "args": {"url": "b"}},
            ],
        }
        out = render_interrupt_prompt(payload)
        assert "pentest.zap" in out
        assert "pentest.sqlmap" in out
        assert "action_requests" not in out


class TestRunGraphErrorClassification:
    """a failing graph terminates with a code naming WHAT failed.

    ``run_graph`` has always carried the cause in ``message`` (``str(exc)``),
    but every non-cancellation failure terminated as ``AGENT_FAILED`` -- one
    code for a model timeout, a dead dependency, a tool fault, and a bug.
    Consumers that need to tell those apart were left parsing prose, which is
    the failure mode ``NoRespondersError`` was split out of ``RequestError``
    to avoid.

    The classifier is INJECTED rather than implemented here on purpose: the
    typed exceptions worth distinguishing (``RequestTimeoutError``,
    ``NoRespondersError``) live in ``threetears.nats``, which this package
    does not depend on and should not grow a dependency on to name an error.
    The caller that owns those types supplies the mapping.
    """

    async def test_default_classification_is_agent_failed(self) -> None:
        """with no classifier the code is unchanged -- the default is the contract."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
        )

        with pytest.raises(RuntimeError):
            await stream.run_graph(_StubGraph(RuntimeError("boom")), {}, {})

        err = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert len(err) == 1
        assert err[0].code == "AGENT_FAILED"

    async def test_injected_classifier_sets_the_code(self) -> None:
        """the classifier's verdict becomes the terminal code."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            error_classifier=lambda exc: "AGENT_TIMEOUT" if isinstance(exc, TimeoutError) else "AGENT_FAILED",
        )

        with pytest.raises(TimeoutError):
            await stream.run_graph(_StubGraph(TimeoutError("gateway did not answer")), {}, {})

        err = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert len(err) == 1
        assert err[0].code == "AGENT_TIMEOUT"

    async def test_the_cause_still_rides_the_message(self) -> None:
        """classifying the code must not cost the detail the message already carried."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            error_classifier=lambda exc: "AGENT_TIMEOUT",
        )

        with pytest.raises(TimeoutError):
            await stream.run_graph(_StubGraph(TimeoutError("gateway did not answer")), {}, {})

        err = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert "gateway did not answer" in err[0].message

    async def test_classifier_receives_the_original_exception(self) -> None:
        """the classifier is handed the exception itself, not a rendering of it."""
        seen: list[BaseException] = []
        raised = RuntimeError("the original")
        transport = _RecordingTransport()

        def _classify(exc: BaseException) -> str:
            seen.append(exc)
            return "AGENT_FAILED"

        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            error_classifier=_classify,
        )

        with pytest.raises(RuntimeError):
            await stream.run_graph(_StubGraph(raised), {}, {})

        assert seen == [raised]

    async def test_a_broken_classifier_does_not_swallow_the_failure(self) -> None:
        """a classifier that raises must not replace or hide the real failure.

        The classifier is caller-supplied code running on the failure path --
        the one path that must never acquire a second way to fail. A raising
        classifier degrades to the default code; the ORIGINAL exception is
        what propagates, and a terminal still fires.
        """

        def _broken(exc: BaseException) -> str:
            raise ValueError("classifier itself is broken")

        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            error_classifier=_broken,
        )

        with pytest.raises(RuntimeError, match="the real failure"):
            await stream.run_graph(_StubGraph(RuntimeError("the real failure")), {}, {})

        err = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert len(err) == 1, "a broken classifier must not cost the terminal event"
        assert err[0].code == "AGENT_FAILED"
        assert "the real failure" in err[0].message

    async def test_cancellation_is_not_classified(self) -> None:
        """cancellation is not a fault and keeps its own terminal code.

        ``AGENT_CANCELLED`` already names the condition exactly, and shutdown
        is not a failure to attribute. Routing it through the classifier would
        let a caller relabel an orderly stop as an error.
        """
        consulted: list[BaseException] = []

        def _classify(exc: BaseException) -> str:
            consulted.append(exc)
            return "AGENT_TIMEOUT"

        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            error_classifier=_classify,
        )

        with pytest.raises(asyncio.CancelledError):
            await stream.run_graph(_StubGraph(asyncio.CancelledError()), {}, {})

        err = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert err[0].code == "AGENT_CANCELLED"
        assert consulted == []


class _GatewayRefused(Exception):
    """a failure carrying the gateway's own refusal code, the shape a host's gateway client raises."""

    def __init__(self, gateway_code: str) -> None:
        """record the refusal code.

        :param gateway_code: the gateway's own code
        :ptype gateway_code: str
        """
        self.gateway_code = gateway_code
        super().__init__(f"gateway completion failed: {gateway_code}: the model cannot read images")


def _read_gateway_code(exc: BaseException) -> str | None:
    """the gateway code a host reads off its own exception type.

    :param exc: the failing exception
    :ptype exc: BaseException
    :return: the gateway's code, or ``None`` when the failure is not a gateway refusal
    :rtype: str | None
    """
    return exc.gateway_code if isinstance(exc, _GatewayRefused) else None


class TestStreamErrorCarriesTheGatewayCode:
    """a gateway refusal's own code rides the stream terminal as a field, not only in prose.

    the terminal ``code`` names the AGENT-level failure class; a refusal the
    model gateway answered also has the gateway's own code (``MODEL_NO_VISION``),
    which before this field reached a stream or websocket consumer only inside
    ``message``.
    """

    def test_gateway_code_defaults_to_none(self) -> None:
        """an existing producer that never names one is unchanged."""
        evt = StreamErrorEvent(correlation_id=_new_uuid(), code="AGENT_FAILED", message="boom")

        assert evt.gateway_code is None
        assert json.loads(evt.model_dump_json())["gateway_code"] is None

    def test_gateway_code_round_trips_the_wire(self) -> None:
        """serialized and parsed back through the discriminated union, the code survives."""
        cid = _new_uuid()
        payload = (
            StreamErrorEvent(
                correlation_id=cid,
                code="GATEWAY_REFUSED",
                message="the model cannot read images",
                gateway_code="MODEL_NO_VISION",
            )
            .model_dump_json()
            .encode("utf-8")
        )

        evt = parse_stream_event(payload)

        assert isinstance(evt, StreamErrorEvent)
        assert evt.gateway_code == "MODEL_NO_VISION"
        assert evt.code == "GATEWAY_REFUSED"

    def test_a_payload_without_the_field_still_parses(self) -> None:
        """a terminal from a producer that predates the field parses with no gateway code."""
        payload = json.dumps(
            {"type": "stream_error", "correlation_id": str(_new_uuid()), "code": "AGENT_FAILED", "message": "m"}
        )

        evt = parse_stream_event(payload)

        assert isinstance(evt, StreamErrorEvent)
        assert evt.gateway_code is None

    async def test_error_publishes_the_gateway_code(self) -> None:
        """``error(gateway_code=...)`` puts it on the published terminal."""
        transport = _RecordingTransport()
        stream = StreamingResponse(transport=transport, correlation_id=_new_uuid(), conversation_id=_new_uuid())
        await stream.start()

        await stream.error(code="GATEWAY_REFUSED", message="no vision", gateway_code="MODEL_NO_VISION")

        err = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert len(err) == 1
        assert err[0].gateway_code == "MODEL_NO_VISION"

    async def test_error_without_a_gateway_code_publishes_none(self) -> None:
        """the existing ``error(code=, message=)`` call shape publishes no gateway code."""
        transport = _RecordingTransport()
        stream = StreamingResponse(transport=transport, correlation_id=_new_uuid(), conversation_id=_new_uuid())
        await stream.start()

        await stream.error(code="AGENT_FAILED", message="boom")

        err = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert err[0].gateway_code is None

    async def test_run_graph_reads_the_gateway_code_off_the_failure(self) -> None:
        """the dominant failure path -- run_graph's own terminal -- carries the gateway's code."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            gateway_code_reader=_read_gateway_code,
        )

        with pytest.raises(_GatewayRefused):
            await stream.run_graph(_StubGraph(_GatewayRefused("MODEL_NO_VISION")), {}, {})

        err = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert len(err) == 1
        assert err[0].gateway_code == "MODEL_NO_VISION"

    async def test_run_graph_failure_that_is_not_a_refusal_has_no_gateway_code(self) -> None:
        """a reader answering ``None`` leaves the field empty."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            gateway_code_reader=_read_gateway_code,
        )

        with pytest.raises(RuntimeError):
            await stream.run_graph(_StubGraph(RuntimeError("a bug")), {}, {})

        err = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert err[0].gateway_code is None

    async def test_a_broken_reader_does_not_cost_the_terminal_or_the_failure(self) -> None:
        """a reader that raises degrades to no gateway code; the original failure still propagates."""

        def _broken(exc: BaseException) -> str | None:
            raise ValueError("reader itself is broken")

        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            gateway_code_reader=_broken,
        )

        with pytest.raises(_GatewayRefused):
            await stream.run_graph(_StubGraph(_GatewayRefused("MODEL_NO_VISION")), {}, {})

        err = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert len(err) == 1
        assert err[0].gateway_code is None
        assert err[0].code == "AGENT_FAILED"

    async def test_cancellation_reads_no_gateway_code(self) -> None:
        """an orderly stop is not a refusal and never consults the reader."""
        consulted: list[BaseException] = []

        def _reader(exc: BaseException) -> str | None:
            consulted.append(exc)
            return "MODEL_NO_VISION"

        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            gateway_code_reader=_reader,
        )

        with pytest.raises(asyncio.CancelledError):
            await stream.run_graph(_StubGraph(asyncio.CancelledError()), {}, {})

        err = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert err[0].gateway_code is None
        assert consulted == []


_STREAMING_LOGGER = "threetears.langgraph.streaming"


def _run_failure_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """the records ``run_graph`` wrote about the failed run itself, not about a broken hook.

    :param caplog: pytest log capture fixture
    :ptype caplog: pytest.LogCaptureFixture
    :return: the run-failure records, in order
    :rtype: list[logging.LogRecord]
    """
    messages = {"streaming graph execution failed", "interrupt detection failed after graph completion"}
    return [r for r in caplog.records if r.name == _STREAMING_LOGGER and r.getMessage() in messages]


def _is_gateway_refusal(exc: BaseException) -> bool:
    """the predicate a host passes: a refusal the caller caused is expected.

    :param exc: the failing exception
    :ptype exc: BaseException
    :return: ``True`` when the failure is a gateway refusal
    :rtype: bool
    """
    return isinstance(exc, _GatewayRefused)


class TestRunGraphLogsAnExpectedFailureAsAWarning:
    """a failure the caller caused logs one WARNING, not an ERROR with a traceback.

    a user who sends an image to a text-only model gets the gateway's ``MODEL_NO_VISION``
    refusal. that is the caller's doing, answered correctly, and it logged an ERROR with a full
    traceback on every such turn. the host owns the exception types that say which failures are
    expected, so it passes the predicate; this package only decides the level.
    """

    async def test_an_expected_failure_logs_one_warning_without_a_traceback(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """the warning names the class, the codes and the turn; it carries no traceback."""
        cid = _new_uuid()
        conv = _new_uuid()
        stream = StreamingResponse(
            transport=_RecordingTransport(),
            correlation_id=cid,
            conversation_id=conv,
            error_classifier=lambda exc: "GATEWAY_REFUSED",
            gateway_code_reader=_read_gateway_code,
            expected_failure_predicate=_is_gateway_refusal,
        )

        with caplog.at_level(logging.DEBUG, logger=_STREAMING_LOGGER), pytest.raises(_GatewayRefused):
            await stream.run_graph(_StubGraph(_GatewayRefused("MODEL_NO_VISION")), {}, {})

        records = _run_failure_records(caplog)
        assert [r.levelno for r in records] == [logging.WARNING]
        [record] = records
        assert record.exc_info is None
        data = record.__dict__["extra_data"]
        assert data["correlation_id"] == str(cid)
        assert data["conversation_id"] == str(conv)
        assert data["error_type"] == "_GatewayRefused"
        assert data["code"] == "GATEWAY_REFUSED"
        assert data["gateway_code"] == "MODEL_NO_VISION"
        assert "MODEL_NO_VISION" in data["error_message"]
        assert not [r for r in caplog.records if r.name == _STREAMING_LOGGER and r.levelno >= logging.ERROR]

    async def test_the_published_terminal_is_the_same_either_way(self) -> None:
        """the predicate decides the log level and nothing else a consumer can see."""
        cid = _new_uuid()
        published: list[StreamErrorEvent] = []
        for predicate in (_is_gateway_refusal, None):
            transport = _RecordingTransport()
            stream = StreamingResponse(
                transport=transport,
                correlation_id=cid,
                conversation_id=_new_uuid(),
                error_classifier=lambda exc: "GATEWAY_REFUSED",
                gateway_code_reader=_read_gateway_code,
                expected_failure_predicate=predicate,
            )
            with pytest.raises(_GatewayRefused):
                await stream.run_graph(_StubGraph(_GatewayRefused("MODEL_NO_VISION")), {}, {})
            [err] = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
            published.append(err)

        expected, unexpected = (e.model_dump(exclude={"duration_ms"}) for e in published)
        assert expected == unexpected
        assert expected["code"] == "GATEWAY_REFUSED"
        assert expected["gateway_code"] == "MODEL_NO_VISION"

    async def test_an_unexpected_failure_logs_an_error_with_its_traceback(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """a predicate answering ``False`` keeps today's ERROR with ``exc_info``."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            expected_failure_predicate=_is_gateway_refusal,
        )

        with caplog.at_level(logging.DEBUG, logger=_STREAMING_LOGGER), pytest.raises(RuntimeError):
            await stream.run_graph(_StubGraph(RuntimeError("a bug")), {}, {})

        [record] = _run_failure_records(caplog)
        assert record.levelno == logging.ERROR
        assert record.exc_info is not None
        assert isinstance(record.exc_info[1], RuntimeError)
        assert len([e for e in transport.events if isinstance(e, StreamErrorEvent)]) == 1

    async def test_no_predicate_logs_every_failure_as_an_error(self, caplog: pytest.LogCaptureFixture) -> None:
        """without a predicate nothing is expected: the default is unchanged."""
        stream = StreamingResponse(
            transport=_RecordingTransport(), correlation_id=_new_uuid(), conversation_id=_new_uuid()
        )

        with caplog.at_level(logging.DEBUG, logger=_STREAMING_LOGGER), pytest.raises(_GatewayRefused):
            await stream.run_graph(_StubGraph(_GatewayRefused("MODEL_NO_VISION")), {}, {})

        [record] = _run_failure_records(caplog)
        assert record.levelno == logging.ERROR
        assert record.exc_info is not None

    async def test_the_predicate_receives_the_original_exception(self) -> None:
        """the predicate is handed the exception itself, not a rendering of it."""
        seen: list[BaseException] = []
        raised = _GatewayRefused("MODEL_NO_VISION")

        def _predicate(exc: BaseException) -> bool:
            seen.append(exc)
            return True

        stream = StreamingResponse(
            transport=_RecordingTransport(),
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            expected_failure_predicate=_predicate,
        )

        with pytest.raises(_GatewayRefused):
            await stream.run_graph(_StubGraph(raised), {}, {})

        assert seen == [raised]

    async def test_a_broken_predicate_logs_the_error_and_still_publishes(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """a predicate that raises is logged and treated as absent.

        it never costs the terminal event and never replaces the exception that propagates.
        """

        def _broken(exc: BaseException) -> bool:
            raise ValueError("predicate itself is broken")

        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            gateway_code_reader=_read_gateway_code,
            expected_failure_predicate=_broken,
        )

        with (
            caplog.at_level(logging.DEBUG, logger=_STREAMING_LOGGER),
            pytest.raises(_GatewayRefused, match="MODEL_NO_VISION"),
        ):
            await stream.run_graph(_StubGraph(_GatewayRefused("MODEL_NO_VISION")), {}, {})

        [record] = _run_failure_records(caplog)
        assert record.levelno == logging.ERROR
        assert record.exc_info is not None
        assert isinstance(record.exc_info[1], _GatewayRefused)
        broken = [
            r
            for r in caplog.records
            if r.name == _STREAMING_LOGGER and r.getMessage().startswith("stream expected-failure predicate failed")
        ]
        assert len(broken) == 1
        assert broken[0].exc_info is not None
        assert isinstance(broken[0].exc_info[1], ValueError)
        [err] = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert err.gateway_code == "MODEL_NO_VISION"

    async def test_cancellation_never_consults_the_predicate(self) -> None:
        """an orderly stop is not a failure to grade."""
        consulted: list[BaseException] = []

        def _predicate(exc: BaseException) -> bool:
            consulted.append(exc)
            return True

        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            expected_failure_predicate=_predicate,
        )

        with pytest.raises(asyncio.CancelledError):
            await stream.run_graph(_StubGraph(asyncio.CancelledError()), {}, {})

        [err] = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert err.code == "AGENT_CANCELLED"
        assert consulted == []

    async def test_the_interrupt_detection_failure_follows_the_same_rule(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """the other failure ``run_graph`` logs and publishes is graded the same way."""
        transport = _RecordingTransport()
        stream = StreamingResponse(
            transport=transport,
            correlation_id=_new_uuid(),
            conversation_id=_new_uuid(),
            gateway_code_reader=_read_gateway_code,
            expected_failure_predicate=_is_gateway_refusal,
        )
        graph = _InterruptingGraph(
            [{"event": "on_chain_end", "data": {"output": {}}}], _GatewayRefused("MODEL_NO_VISION")
        )

        with caplog.at_level(logging.DEBUG, logger=_STREAMING_LOGGER), pytest.raises(_GatewayRefused):
            await stream.run_graph(graph, {"messages": []}, {})

        [record] = _run_failure_records(caplog)
        assert record.levelno == logging.WARNING
        assert record.exc_info is None
        assert record.__dict__["extra_data"]["gateway_code"] == "MODEL_NO_VISION"
        [err] = [e for e in transport.events if isinstance(e, StreamErrorEvent)]
        assert err.gateway_code == "MODEL_NO_VISION"
