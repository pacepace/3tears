"""Keeps a tool call the model is writing out as text off the stream until the reply is decided.

The finished-message half is :func:`threetears.models.written_tool_calls.promote_written_tool_calls`.
On a stream the text reaches the person chunk by chunk, so markup has to be held back the moment it
starts, before anyone can tell whether it will parse into calls:

- Text before the first opening tag of a written call (:data:`WRITTEN_CALL_OPENERS`) streams as it
  arrives. A trailing ``<`` that could still become one (``<inv`` at the end of a chunk) waits for
  the next chunk, and goes out as soon as it cannot. So does trailing whitespace: it goes out with
  the text after it, or, when markup comes next, is decided with the markup.
- From the opening tag on, the reply's text is held. Everything else on a chunk -- usage, metadata,
  the model's own tool-call fragments, non-text content blocks -- goes out at once.
- The reply is decided on its last chunk (``chunk_position="last"``) or when the source ends. When
  the model made no tool call of its own and every written call names a bound tool, the calls go
  out as ``tool_call_chunks`` (after any fragment indices the stream used) on that chunk, and of
  the held text only the prose around the markup. Otherwise the held text goes out as it was, so
  the summed reply is exactly what the model wrote and a caller can see the markup -- unless the
  filter drops what it cannot promote (``drop_unpromoted``, a model's
  ``drop_unpromoted_written_calls``): then only the prose around the markup goes out, and unless
  the model made a call of its own the reply carries :data:`WRITTEN_CALLS_DROPPED` in its
  ``response_metadata``, naming the cut calls.
- Whenever markup is cut, the summed reply's text is what
  :func:`~threetears.models.written_tool_calls.strip_written_tool_calls` makes of the whole reply,
  paragraph breaks included: the cut runs over the held text as the tail of what already went out.
  The one difference: whitespace at the very start of the reply, a run of three or more newlines,
  or a stray closing tag in the prose before the markup has already gone out as written.

The trade-off: a reply that shows a tag in passing (``<invoke`` in a sentence about XML) is held
from there to its end and then released whole, so the person sees the rest of that reply at once
rather than streamed. Nothing is lost or reordered. That is why the filter runs only on a model
with ``recover_written_tool_calls`` on and tools bound.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from langchain_core.messages import AIMessageChunk, ToolCallChunk
from langchain_core.messages.tool import tool_call_chunk
from langchain_core.outputs import ChatGenerationChunk

from threetears.models.written_tool_calls import (
    WRITTEN_CALL_OPENERS,
    WRITTEN_CALL_START_RE,
    WRITTEN_CALLS_DROPPED,
    log_dropped,
    log_promoted,
    parse_written_tool_calls,
    resolved_written_calls,
    strip_written_tool_calls,
)

__all__ = ["WrittenToolCallStreamFilter"]

_OPENER_RE = WRITTEN_CALL_START_RE

#: the bracketed form's opener as literal text, for holding back a ``[`` that may still become it
_BRACKET_STEM = "[toolcalls:"

#: each opener as the literal text it starts with, whitespace and word boundaries taken out
_OPENER_STEMS = tuple(re.sub(r"\\s\*|\\b", "", opener).lower() for opener in WRITTEN_CALL_OPENERS)

#: the longest trailing ``<...`` held back while it might still become an opening tag
_LONGEST_PARTIAL_OPENER = 64

#: stands in, before held markup, for the prose that already went out: the released prose never ends in
#: whitespace (that is held back), and no rule of the stripper reads a letter before an opener, so the
#: stripper's own ``.strip()`` stops at it and leaves the whitespace between the prose and what follows
_PROSE_STAND_IN = "x"


def _could_open(tail: str) -> bool:
    """whether ``tail`` (from a ``<`` to the end of the text so far) may still become an opening tag.

    :param tail: the text from the last ``<``
    :ptype tail: str
    :return: ``True`` while more text could make it an opener
    :rtype: bool
    """
    if len(tail) > _LONGEST_PARTIAL_OPENER or ">" in tail:
        return False
    word = re.sub(r"\s+", "", tail[1:]).lower()
    return any(stem.startswith(word) or word.startswith(stem) for stem in _OPENER_STEMS)


class WrittenToolCallStreamFilter:
    """per-stream filter that holds a written tool call back and makes it a call when it is one.

    Feed it each chunk in order with :meth:`feed` and emit what it returns; call :meth:`finish` once
    the source ends and emit that too. One instance per stream. The module docstring has the rules.

    :param bound_names: the names of the tools the call was made with, as the stream names calls
    :ptype bound_names: Sequence[str]
    :param drop_unpromoted: release only the prose of held markup that is not promoted, never the markup
    :ptype drop_unpromoted: bool
    """

    def __init__(self, bound_names: Sequence[str], *, drop_unpromoted: bool = False) -> None:
        """start with nothing seen."""
        self._bound = list(bound_names)
        self._drop_unpromoted = drop_unpromoted
        self._pending = ""
        self._held = ""
        self._holding = False
        self._called = False
        self._next_index = 0
        self._text_block: dict[str, Any] | None = None
        self._settled = False
        self._spoke = False
        self._dropped: list[str] | None = None
        self._message_id: str | None = None

    def feed(self, chunk: ChatGenerationChunk) -> list[ChatGenerationChunk]:
        """take one chunk from the source; return the chunks to emit now, in order.

        A chunk with nothing held back is returned as the same object.

        :param chunk: the next chunk from the provider's stream
        :ptype chunk: ChatGenerationChunk
        :return: the chunks to emit, possibly none
        :rtype: list[ChatGenerationChunk]
        """
        if self._settled:
            return [chunk]
        message = chunk.message
        self._message_id = self._message_id or message.id
        for fragment in getattr(message, "tool_call_chunks", None) or []:
            self._called = True
            index = fragment.get("index")
            if isinstance(index, int):
                self._next_index = max(self._next_index, index + 1)
        text, others = self._split(message.content)
        released = self._take(text)
        calls: list[ToolCallChunk] = []
        last = getattr(message, "chunk_position", None) == "last"
        if last:
            tail, calls = self._settle()
            released += tail
        if released == text and not calls and self._dropped is None:
            return [chunk]
        rebuilt = self._rebuilt(chunk, self._content(message.content, released, others), calls, self._flag())
        return [rebuilt] if rebuilt is not None else []

    def finish(self) -> list[ChatGenerationChunk]:
        """decide the reply once the source has ended, if its last chunk did not.

        :return: a chunk with what was held, or the promoted calls; none when nothing was held
        :rtype: list[ChatGenerationChunk]
        """
        if self._settled:
            return []
        tail, calls = self._settle()
        if not tail and not calls and self._dropped is None:
            return []
        content: Any = tail
        if self._text_block is not None:
            content = [{**self._text_block, "text": tail}] if tail else []
        message = AIMessageChunk(
            content=content, tool_call_chunks=calls, id=self._message_id, response_metadata=self._flag()
        )
        return [ChatGenerationChunk(message=message)]

    def _flag(self) -> dict[str, Any]:
        """the ``response_metadata`` the deciding chunk adds: the cut calls that cannot run, if any.

        :return: ``{WRITTEN_CALLS_DROPPED: names}``, or nothing
        :rtype: dict[str, Any]
        """
        return {} if self._dropped is None else {WRITTEN_CALLS_DROPPED: self._dropped}

    def _split(self, content: Any) -> tuple[str, list[Any]]:
        """a chunk's text, and its content blocks that are not text.

        :param content: the chunk's content
        :ptype content: Any
        :return: ``(text, other blocks)``
        :rtype: tuple[str, list[Any]]
        """
        if isinstance(content, str):
            return content, []
        text: list[str] = []
        others: list[Any] = []
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "text":
                self._text_block = {key: value for key, value in block.items() if key != "text"}
                text.append(str(block.get("text", "")))
            else:
                others.append(block)
        return "".join(text), others

    def _content(self, original: Any, text: str, others: list[Any]) -> Any:
        """the content to emit: ``text`` in the shape the chunk's content had.

        :param original: the chunk's content as it arrived
        :ptype original: Any
        :param text: the text that may go out
        :ptype text: str
        :param others: the chunk's non-text blocks
        :ptype others: list[Any]
        :return: the content
        :rtype: Any
        """
        if isinstance(original, str):
            return text
        if self._text_block is None or not text:
            return others
        return [{**self._text_block, "text": text}, *others]

    def _take(self, text: str) -> str:
        """add the chunk's text to what has been seen; return the part that may go out now.

        :param text: the chunk's text
        :ptype text: str
        :return: the text to release
        :rtype: str
        """
        if self._holding:
            self._held += text
            return ""
        seen = self._pending + text
        opened = _OPENER_RE.search(seen)
        if opened is not None:
            self._holding = True
            released = seen[: opened.start()].rstrip()
            self._held = seen[len(released) :]
            self._pending = ""
        else:
            cut = len(seen)
            last_lt = seen.rfind("<")
            last_br = seen.rfind("[")
            if last_lt >= 0 and _could_open(seen[last_lt:]):
                cut = last_lt
            elif last_br >= 0 and _BRACKET_STEM.startswith(re.sub(r"\s+", "", seen[last_br:]).lower()):
                cut = last_br
            released = seen[:cut].rstrip()
            self._pending = seen[len(released) :]
        self._spoke = self._spoke or bool(released)
        return released

    def _settle(self) -> tuple[str, list[ToolCallChunk]]:
        """decide the reply: the held text to release, and the calls it makes, if any.

        :return: ``(text to release, promoted call fragments)``
        :rtype: tuple[str, list[ToolCallChunk]]
        """
        self._settled = True
        if not self._holding:
            return self._pending, []
        calls = None if self._called else resolved_written_calls(self._held, self._bound)
        if calls is None:
            if not self._drop_unpromoted:
                return self._held, []
            names = [call["name"] for call in parse_written_tool_calls(self._held)]
            if not self._called:
                self._dropped = names
            log_dropped(names, beside_a_made_call=self._called)
            return self._cut(), []
        log_promoted(calls)
        fragments = [
            tool_call_chunk(name=call["name"], args=json.dumps(call["args"]), id=call["id"], index=self._next_index + i)
            for i, call in enumerate(calls)
        ]
        return self._cut(), fragments

    def _cut(self) -> str:
        """the held text with its markup cut, as the stripper cuts the whole reply, past the prose already out.

        :return: the text to release
        :rtype: str
        """
        if not self._spoke:
            return strip_written_tool_calls(self._held)
        return strip_written_tool_calls(_PROSE_STAND_IN + self._held)[len(_PROSE_STAND_IN) :]

    @staticmethod
    def _rebuilt(
        source: ChatGenerationChunk, content: Any, calls: list[ToolCallChunk], metadata: dict[str, Any]
    ) -> ChatGenerationChunk | None:
        """``source`` with ``content``, the promoted call fragments and ``metadata``, or ``None`` if it carries nothing.

        Rebuilt rather than copied, so the message derives ``tool_calls`` afresh from its fragments.

        :param source: the chunk as the provider produced it
        :ptype source: ChatGenerationChunk
        :param content: the content to carry
        :ptype content: Any
        :param calls: promoted call fragments to add
        :ptype calls: list[ToolCallChunk]
        :param metadata: ``response_metadata`` entries to add
        :ptype metadata: dict[str, Any]
        :return: the rebuilt chunk, or ``None``
        :rtype: ChatGenerationChunk | None
        """
        message = source.message
        fields = {
            name: getattr(message, name)
            for name in type(message).model_fields
            if name not in ("tool_calls", "invalid_tool_calls")
        }
        fields["content"] = content
        fields["tool_call_chunks"] = [*(getattr(message, "tool_call_chunks", None) or []), *calls]
        fields["response_metadata"] = {**message.response_metadata, **metadata}
        rebuilt = type(message)(**fields)
        carries = (
            bool(content)
            or bool(fields["tool_call_chunks"])
            or bool(rebuilt.additional_kwargs)
            or bool(rebuilt.response_metadata)
            or getattr(rebuilt, "usage_metadata", None) is not None
            or getattr(rebuilt, "chunk_position", None) is not None
            or bool(source.generation_info)
        )
        return ChatGenerationChunk(message=rebuilt, generation_info=source.generation_info) if carries else None
