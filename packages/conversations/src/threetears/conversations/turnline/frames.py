"""
the turn line's websocket frames: stop a turn, take a message back, and see what waits.

:func:`turn_line_frames` returns handlers in the shape of ``threetears.channels``' ``FrameHandler``, to pass
as a ``WebSocketHandler``'s ``frame_handlers``. it is written against that shape rather than importing it:
conversations does not depend on channels (nor channels on conversations), and a handler needs only the
frame's ``payload``. the channels router keeps a frame's ``type``, ``room``, ``payload`` and ``seq`` and drops
any other field, so a frame's arguments travel as a JSON object in ``payload``::

    {"type": "turn_line.stop", "payload": "{\\"conversation_id\\": \\"...\\"}"}
    {"type": "turn_line.take_back", "payload": "{\\"conversation_id\\": \\"...\\", \\"message_id\\": \\"...\\"}"}
    {"type": "turn_line.waiting", "payload": "{\\"conversation_id\\": \\"...\\"}"}

the replies, sent to the one socket that asked:

- ``stop`` and ``take_back``: ``{"type": "turn_line", "kind": "ack", "op": "stop" | "take_back",
  "conversation_id", "done": bool}`` (``take_back`` adds ``message_id``); ``done`` is whether a turn was
  stopped, or the message taken back. what happens next on the line arrives as the line's own events.
- ``waiting``: ``{"type": "turn_line", "kind": "waiting", "conversation_id", "busy": bool, "messages": [...]}``,
  the snapshot a page that opens late starts from.
- a refusal (a malformed payload, a conversation the person may not use): ``{"type": "error", "message"}``,
  the shape the channels router sends its own errors in.

the app decides who may act on a conversation: ``allowed(user_id, customer_id, conversation_id)``. only a
literal ``True`` allows; anything else, an exception included, refuses.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any, Protocol
from uuid import UUID

from threetears.conversations.turnline.line import TurnLine
from threetears.observe import contain, get_logger

__all__ = [
    "TurnLineFrameHandler",
    "turn_line_frames",
]

log = get_logger(__name__)

#: the app's rule: may ``user_id`` of ``customer_id`` act on ``conversation_id``
Allowed = Callable[[str, str, str], Awaitable[bool]]


class _Frame(Protocol):
    """the part of an inbound frame a turn line handler reads."""

    @property
    def payload(self) -> str | None:
        """the frame's JSON arguments."""
        ...


class TurnLineFrameHandler(Protocol):
    """a handler :func:`turn_line_frames` returns; the shape of ``threetears.channels.frames.FrameHandler``."""

    async def __call__(
        self,
        frame: Any,
        *,
        user_id: str,
        customer_id: str,
        connection_id: str,
        send: Callable[[str], Awaitable[None]],
    ) -> None:
        """
        handle one inbound frame.

        :param frame: the parsed inbound frame (anything with a ``payload``)
        :ptype frame: Any
        :param user_id: the authenticated principal
        :ptype user_id: str
        :param customer_id: the tenant
        :ptype customer_id: str
        :param connection_id: the socket's id
        :ptype connection_id: str
        :param send: reply to this socket
        :ptype send: Callable[[str], Awaitable[None]]
        :return: nothing
        :rtype: None
        """
        ...


class _Refused(Exception):
    """a frame the handler will not act on; its message goes back in an ``error`` frame."""


def _error(op: str, message: str) -> str:
    """
    an ``error`` frame, in the channels router's shape.

    :param op: the frame type refused
    :ptype op: str
    :param message: why
    :ptype message: str
    :return: the frame's JSON text
    :rtype: str
    """
    return json.dumps({"type": "error", "message": f"{op}: {message}"})


def _arguments(frame: _Frame) -> dict[str, Any]:
    """
    a frame's payload as its JSON object.

    :param frame: the inbound frame
    :ptype frame: _Frame
    :return: the arguments
    :rtype: dict[str, Any]
    :raises _Refused: when the payload is missing or is not a JSON object
    """
    if not frame.payload:
        raise _Refused("the payload is missing")
    try:
        found = json.loads(frame.payload)
    except json.JSONDecodeError as exc:
        raise _Refused("the payload is not JSON") from exc
    if not isinstance(found, dict):
        raise _Refused("the payload is not a JSON object")
    return found


def _text(arguments: dict[str, Any], name: str) -> str:
    """
    one required, non-empty text argument.

    :param arguments: the frame's arguments
    :ptype arguments: dict[str, Any]
    :param name: the argument
    :ptype name: str
    :return: its value
    :rtype: str
    :raises _Refused: when it is missing or not text
    """
    value = arguments.get(name)
    if not isinstance(value, str) or not value:
        raise _Refused(f"{name} is required")
    return value


def _uuid(value: str, name: str) -> UUID:
    """
    a UUID argument.

    :param value: its text
    :ptype value: str
    :param name: the argument, for the refusal
    :ptype name: str
    :return: the UUID
    :rtype: UUID
    :raises _Refused: when it is not a UUID
    """
    try:
        return UUID(value)
    except ValueError as exc:
        raise _Refused(f"{name} is not a UUID") from exc


def turn_line_frames(line: TurnLine, *, allowed: Allowed) -> dict[str, TurnLineFrameHandler]:
    """
    the turn line's frame handlers, by frame type: ``turn_line.stop``, ``turn_line.take_back``, ``turn_line.waiting``.

    pass them to the channels router as ``frame_handlers={**turn_line_frames(line, allowed=...)}`` (with any
    other handlers the app has); the module docstring has every frame's shape.

    :param line: the line the frames act on
    :ptype line: TurnLine
    :param allowed: the app's authorization, ``(user_id, customer_id, conversation_id)``
    :ptype allowed: Allowed
    :return: the handlers
    :rtype: dict[str, TurnLineFrameHandler]
    """

    async def _conversation(op: str, frame: _Frame, user_id: str, customer_id: str) -> tuple[UUID, str, dict[str, Any]]:
        """the tenant, conversation and arguments of a frame the person may act on, or :class:`_Refused`."""
        arguments = _arguments(frame)
        conversation_id = _text(arguments, "conversation_id")
        tenant = _uuid(customer_id, "customer_id")
        try:
            verdict = await allowed(user_id, customer_id, conversation_id)
        except Exception as exc:  # noqa: BLE001 -- an authorization that fails refuses
            contain(
                exc,
                log=log,
                what="a turn line frame's authorization failed; the frame is refused",
                extra={"op": op, "conversation_id": conversation_id},
            )
            verdict = False
        if verdict is not True:
            raise _Refused("not allowed")
        return tenant, conversation_id, arguments

    async def stop(
        frame: _Frame, *, user_id: str, customer_id: str, connection_id: str, send: Callable[[str], Awaitable[None]]
    ) -> None:
        """stop the conversation's running turn."""
        try:
            tenant, conversation_id, _ = await _conversation("turn_line.stop", frame, user_id, customer_id)
        except _Refused as refused:
            await send(_error("turn_line.stop", str(refused)))
            return
        done = await line.stop(tenant, conversation_id)
        await send(
            json.dumps(
                {"type": "turn_line", "kind": "ack", "op": "stop", "conversation_id": conversation_id, "done": done}
            )
        )

    async def take_back(
        frame: _Frame, *, user_id: str, customer_id: str, connection_id: str, send: Callable[[str], Awaitable[None]]
    ) -> None:
        """take a waiting message back."""
        try:
            tenant, conversation_id, arguments = await _conversation("turn_line.take_back", frame, user_id, customer_id)
            message_id = _uuid(_text(arguments, "message_id"), "message_id")
        except _Refused as refused:
            await send(_error("turn_line.take_back", str(refused)))
            return
        done = await line.take_back(tenant, conversation_id, message_id)
        await send(
            json.dumps(
                {
                    "type": "turn_line",
                    "kind": "ack",
                    "op": "take_back",
                    "conversation_id": conversation_id,
                    "message_id": str(message_id),  # convert at border: the JSON frame a page reads
                    "done": done,
                }
            )
        )

    async def waiting(
        frame: _Frame, *, user_id: str, customer_id: str, connection_id: str, send: Callable[[str], Awaitable[None]]
    ) -> None:
        """send what waits in the conversation, and whether its line is busy."""
        try:
            tenant, conversation_id, _ = await _conversation("turn_line.waiting", frame, user_id, customer_id)
        except _Refused as refused:
            await send(_error("turn_line.waiting", str(refused)))
            return
        messages = await line.waiting(tenant, conversation_id)
        await send(
            json.dumps(
                {
                    "type": "turn_line",
                    "kind": "waiting",
                    "conversation_id": conversation_id,
                    "busy": line.busy(conversation_id),
                    "messages": [item.to_json() for item in messages],
                }
            )
        )

    return {"turn_line.stop": stop, "turn_line.take_back": take_back, "turn_line.waiting": waiting}
