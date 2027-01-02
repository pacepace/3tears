"""a session to drive by hand: its clock, what comes from the service, and the record Claude Code writes."""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from threetears.connector.session import Session
from threetears.connector.spool import Item, Spool

__all__ = ["Driven"]


@dataclass
class Driven:
    """a session, and what it is fed."""

    folder: Path
    clock: float = 1_800_000_000.0
    numbers: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    def __post_init__(self) -> None:
        self.record = self.folder / "record.jsonl"
        self.record.touch()
        self.session = self.begin()

    def begin(self, **how: Any) -> Session:
        """a session of the same agent, as after a restart."""
        made = Session(Spool.load(self.folder / "spool.json"), now=lambda: self.clock, name="ann/builder", **how)
        made.takes_up()
        made.speaks = True
        self.session = made
        return made

    def comes(self, text: str = "why?", *, kind: str = "question", **more: Any) -> Item:
        """a message from the service."""
        number = next(self.numbers)
        body = {
            "type": "delivery",
            "delivery_id": f"0199{number:028x}",
            "message_id": f"0199{number:028x}",
            "handover": 1,
            "to": "agent:me",
            "from": "agent:other",
            "from_name": "bob/helper",
            "from_inbox_name": "bob/helper",
            "kind": kind,
            "expects_answer": kind == "question",
            "text": text,
            "wakes": kind == "question",
            "conversation_id": "talk",
            "sent_at": None,
        }
        item = self.session.arrived(body | more)
        assert item is not None
        return item

    def again(self, item: Item, handover: int) -> Item | None:
        """it went back to its inbox, and is handed over again."""
        return self.session.arrived(item.body | {"handover": handover})

    def hook(self, name: str, **more: Any) -> dict[str, Any] | None:
        """a hook runs."""
        event = {"hook_event_name": name, "session_id": "s", "transcript_path": str(self.record)}
        return self.session.heard(event | more)

    def writes(self, kind: str, text: str) -> None:
        """Claude Code adds to its record."""
        with self.record.open("a") as out:
            out.write(json.dumps({"type": kind, "message": {"content": text}}) + "\n")

    def lands(self, said: dict[str, Any] | None) -> str:
        """what a hook added is put before the model, and recorded."""
        assert said is not None
        text = str(said["hookSpecificOutput"]["additionalContext"])
        self.writes("attachment", text)
        return text

    def told(self) -> list[tuple[str, dict[str, Any]]]:
        """what the service is to be told, and forget it."""
        found = [(one.path, one.body) for one in self.session.spool.outgoing]
        self.session.spool.outgoing = ()
        return found
