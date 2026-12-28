"""The text of a chat message, whatever shape its content takes.

A model that thinks before it answers (a Claude model with thinking on, a reasoning model through a
provider that keeps the blocks) replies with ``content`` as a list of blocks: a ``thinking`` or
``reasoning`` block, then one or more ``text`` blocks. ``str()`` of that list is the list's repr, which
no JSON parse or prose reader can use, and the thinking is not the answer. :func:`message_text` reads
only the text, the same way ``BaseMessage.text`` does, and also reads a stand-in that is not a
``BaseMessage`` but carries ``content``.

It reads no LangChain type, only ``content``, so it lives here, where every package that reads a reply's text
(``3tears-models`` finding the tool calls a reply wrote, ``3tears-langgraph`` summarising, the agent packages
parsing an answer) reads it the one way.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

__all__ = ["message_text"]


def message_text(message: Any) -> str:  # noqa: ANN401 -- any LangChain message, or a stand-in with content
    """the text a message says: its ``text`` blocks joined, every other block dropped.

    ``content`` that is a string is the text. ``content`` that is a list contributes its bare strings
    and the ``text`` of each ``{"type": "text"}`` block, joined with nothing between them, as
    ``BaseMessage.text`` joins them (a provider splits one answer into several text blocks around a
    citation, so a separator would break a sentence). A ``thinking``, ``reasoning``, ``tool_use`` or
    image block contributes nothing. A bare string passed as the message is its own text.

    A reply whose content holds no text block reads as ``""``: a caller that needs an answer treats
    that as a failed call, never as an answer that said nothing.

    :param message: a chat message, or anything with a ``content`` attribute, or a string
    :ptype message: Any
    :return: the message's text; ``""`` when it holds none
    :rtype: str
    :raises TypeError: when ``message`` is neither a string nor has string or list ``content``
    """
    content = message if isinstance(message, str) else getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(_block_text(block) for block in content)
    raise TypeError(f"a {type(message).__name__} has no text content to read: its content is {type(content).__name__}")


def _block_text(block: object) -> str:
    """the text one content block contributes.

    :param block: one item of a message's content list
    :ptype block: object
    :return: the block's text, or ``""`` for a block that is not text
    :rtype: str
    """
    if isinstance(block, str):
        return block
    if isinstance(block, Mapping) and block.get("type") == "text":
        text = block.get("text")
        return text if isinstance(text, str) else ""
    return ""
