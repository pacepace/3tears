"""Messages a middleware put in a thread to correct the model, which a person never said or was meant to read.

A corrective round (:class:`~threetears.langgraph.middleware_written_tool_calls.WrittenToolCallMiddleware`'s, when
the model wrote a tool call that cannot run) leaves two messages in the checkpointed thread: the model's rejected
reply, and a ``HumanMessage`` asking it again. The model needs both on later turns, so they stay in the thread. A
host that renders the thread to the person would show the request as the person's own words and the rejected
reply as an answer, so each is marked (:func:`mark_correction`), and :func:`without_corrections` drops them from
what the host renders. A host's own middleware that re-asks the model marks its messages the same way.

The mark is a key in ``additional_kwargs``, which the chat-model integrations do not send for these messages, and
it travels with the message through the checkpointer.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from langchain_core.messages import BaseMessage

__all__ = ["mark_correction", "without_corrections"]

#: the ``additional_kwargs`` key marking a message as part of a corrective round, set to ``True``
_CORRECTION_MARK: Final = "threetears_correction"


def mark_correction[M: BaseMessage](message: M) -> M:
    """a copy of ``message`` marked as part of a corrective round (same id, so the messages reducer swaps it).

    :param message: the message to mark
    :ptype message: BaseMessage
    :return: the marked copy
    :rtype: BaseMessage
    """
    return message.model_copy(update={"additional_kwargs": {**message.additional_kwargs, _CORRECTION_MARK: True}})


def _is_correction(message: BaseMessage) -> bool:
    """whether a middleware put ``message`` in the thread to correct the model.

    :param message: a thread message
    :ptype message: BaseMessage
    :return: whether it carries the mark
    :rtype: bool
    """
    return message.additional_kwargs.get(_CORRECTION_MARK) is True


def without_corrections(messages: Iterable[BaseMessage]) -> list[BaseMessage]:
    """the thread's messages a person should see: every one but a corrective round's, in order.

    :param messages: the thread's messages
    :ptype messages: Iterable[BaseMessage]
    :return: those not marked as a correction
    :rtype: list[BaseMessage]
    """
    return [message for message in messages if not _is_correction(message)]
