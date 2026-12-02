"""
the turn line: one turn at a time per conversation, with what is sent meanwhile waiting for the next.

a person sends while a turn runs; the messages wait in a :class:`TurnLineStore` (taken back until a turn
takes them), and when the turn ends -- finished, failed or stopped -- every waiting message goes, in the
order sent, as the next single turn. :meth:`TurnLine.exclusive` lets other work share the line. the
messages are stored, so a restart loses none (:meth:`TurnLine.resume`).

- :class:`TurnLine`, its :class:`TurnLineEvent` and the app's :data:`Run`: ``line``.
- :class:`Waiting`, :class:`TurnLineStore` and :class:`MemoryTurnLineStore`: ``store``.
- :class:`CollectionTurnLineStore` over :class:`WaitingMessagesCollection`: ``collections``, with the table
  from :func:`register_turn_line` (``migrations``).
- :func:`turn_line_frames`, the websocket frames a page stops a turn and takes a message back with:
  ``frames``.
"""

from __future__ import annotations

from threetears.conversations.turnline.collections import CollectionTurnLineStore, WaitingMessagesCollection
from threetears.conversations.turnline.frames import TurnLineFrameHandler, turn_line_frames
from threetears.conversations.turnline.line import (
    Run,
    TurnLine,
    TurnLineEvent,
    TurnLineEventKind,
    TurnLineListener,
)
from threetears.conversations.turnline.migrations import register_turn_line
from threetears.conversations.turnline.store import MemoryTurnLineStore, TurnLineStore, Waiting

__all__ = [
    "CollectionTurnLineStore",
    "MemoryTurnLineStore",
    "Run",
    "TurnLine",
    "TurnLineEvent",
    "TurnLineEventKind",
    "TurnLineFrameHandler",
    "TurnLineListener",
    "TurnLineStore",
    "Waiting",
    "WaitingMessagesCollection",
    "register_turn_line",
    "turn_line_frames",
]
