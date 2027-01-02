"""what the agent was given, what landed, what it waits for and what the service has not been told yet. All of it on disk.

An event is written here before the service is told that it arrived. So a connector that is killed shows it again, and one that
is sent twice is shown once.

**One session at a time has it**: the one that is the agent. Another session in the same folder reads it and writes nothing, and reads
it again when it becomes the agent.

- **waiting**: here, and not shown.
- **shown**: a hook printed it, or the waiting hook woke the session with it. That is not proof.
- **landed**: it was seen in the session's own record, or in the prompt that came of it. The service is told it was read.
- **done**: answered, or nothing is left to do about it.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from threetears.connector.places import read_json, write_private

__all__ = ["Asked", "Item", "Outgoing", "Spool", "State", "moment"]

#: how many finished items are remembered, to drop one that is sent again
_REMEMBERED: Final[int] = 300

#: how long a conversation is the one that is going on with an inbox, in seconds: a message to it then carries on with that
_TALKING: Final[float] = 900


class State(StrEnum):
    """how far an item is. See the module."""

    WAITING = "waiting"
    SHOWN = "shown"
    LANDED = "landed"
    DONE = "done"


@dataclass(slots=True)
class Item:
    """one event of the agent's stream.

    :ivar id: what the agent calls it: short, and its own in this spool
    :ivar body: the event as it came
    :ivar got: when it came, in seconds since 1970
    :ivar state: how far it is
    :ivar open: whether an answer is still wanted from the agent
    :ivar shown: when it was last shown
    :ivar shown_by: how: ``wake``, ``step``, ``deliver`` or ``tool``
    :ivar steps: how many steps the session has taken since, with no sign of it
    :ivar again: why it is shown again, where it is: ``session``, ``compact``, ``limit``, ``lost``, ``started``
    :ivar first: whether it goes before all others: its turn did not happen
    :ivar pushed: whether a turn was kept from ending for it
    :ivar noted: whether the agent said how it is going
    """

    id: str
    body: dict[str, Any]
    got: float
    state: State = State.WAITING
    open: bool = False
    shown: float = 0.0
    shown_by: str = ""
    steps: int = 0
    again: str | None = None
    first: bool = False
    pushed: bool = False
    noted: bool = False

    @property
    def message_id(self) -> str:
        """the message it is, or is about.

        :return: its id
        :rtype: str
        """
        return str(self.body.get("message_id") or self.body.get("request_id") or self.body.get("delivery_id"))

    @property
    def is_notice(self) -> bool:
        """whether it says what became of something.

        :return: whether
        :rtype: bool
        """
        return self.body.get("type") == "notice"

    @property
    def wakes(self) -> bool:
        """whether the service says that it wakes an idle agent.

        :return: whether
        :rtype: bool
        """
        return self.body.get("wakes", self.open) is True

    def of(self) -> dict[str, Any]:
        """what tells the service which event is meant.

        :return: the fields
        :rtype: dict[str, Any]
        """
        return {name: self.body.get(name) for name in ("delivery_id", "handover", "to")}


@dataclass(slots=True)
class Asked:
    """a question of the agent's own that has no answer yet.

    :ivar to: the inbox it asked
    :ivar text: what
    :ivar at: when, in seconds since 1970
    :ivar how: what is known of it: ``sent``, ``landed``, ``progress``, ``waiting``, ``stuck`` and the ends of a turn
    """

    to: str
    text: str
    at: float
    how: str = "sent"


@dataclass(slots=True)
class Outgoing:
    """a call the service has not taken yet. It is made again until it is taken or refused.

    :ivar path: where it goes
    :ivar body: what is sent
    :ivar item: the item it is about, or ``""``
    :ivar what: what it is, for the agent, when a refusal of it is to be told; ``""`` when nobody need know
    """

    path: str
    body: dict[str, Any]
    item: str = ""
    what: str = ""


@dataclass
class Spool:
    """an agent's spool, in one file.

    :ivar path: the file; ``None`` keeps nothing
    :ivar items: every item, in the order they came
    :ivar asked: the agent's own open questions, by message id
    :ivar talks: the conversation going on with each inbox, and when it last was
    :ivar outgoing: what the service has to be told, in order
    :ivar held: whether it is this process's to write
    """

    path: Path | None
    items: Mapping[str, Item] = MappingProxyType({})
    asked: Mapping[str, Asked] = MappingProxyType({})
    talks: Mapping[str, tuple[str, float]] = MappingProxyType({})
    outgoing: tuple[Outgoing, ...] = ()
    held: bool = False
    _written: bytes = field(default=b"", init=False, repr=False)

    @classmethod
    def load(cls, path: Path) -> Spool:
        """read a spool, or begin one.

        :param path: its file
        :ptype path: Path
        :return: the spool
        :rtype: Spool
        :raises ConnectorError: when there is one that cannot be read
        """
        said = read_json(path)
        made = cls(path)
        items = [Item(**each | {"state": State(each["state"])}) for each in said.get("items", ())]
        made.items = MappingProxyType({item.id: item for item in items})
        made.asked = MappingProxyType({name: Asked(**each) for name, each in said.get("asked", {}).items()})
        made.talks = MappingProxyType({name: (each[0], each[1]) for name, each in said.get("talks", {}).items()})
        made.outgoing = tuple(Outgoing(**each) for each in said.get("outgoing", ()))
        return made

    def take_up(self) -> bool:
        """have it from now on, as another session may have left it.

        :return: whether it was not this process's before
        :rtype: bool
        :raises ConnectorError: when it cannot be read
        """
        was, self.held = self.held, True
        if self.path is not None:
            now = Spool.load(self.path)
            if not was:  # what was sent before the connection was there
                now.outgoing += tuple(one for one in self.outgoing if one not in now.outgoing)
                now.asked = MappingProxyType({**self.asked, **now.asked})
            self._written = b""
            self.items, self.asked, self.talks, self.outgoing = now.items, now.asked, now.talks, now.outgoing
        return not was

    def save(self) -> None:
        """write it, when it is this process's and something changed. It does not wait for the disk: hooks wait for this.

        :return: nothing
        :rtype: None
        :raises OSError: when it cannot be written
        """
        if self.path is None or not self.held:
            return
        done = [one for one in self.items.values() if one.state is State.DONE]
        if old := {one.id for one in done[:-_REMEMBERED]}:
            self.items = MappingProxyType({name: one for name, one in self.items.items() if name not in old})
        said = {
            "items": [asdict(one) for one in self.items.values()],
            "asked": {name: asdict(one) for name, one in self.asked.items()},
            "talks": dict(self.talks),
            "outgoing": [asdict(one) for one in self.outgoing],
        }
        content = json.dumps(said, ensure_ascii=False).encode()
        if content != self._written:
            write_private(self.path, content, sync=False)
            self._written = content

    def sync(self) -> None:
        """wait until what was written is on the disk. It may take a second, so it is for a thread.

        :return: nothing
        :rtype: None
        """
        if self.path is not None and self.held and self.path.exists():
            with self.path.open("rb") as written:
                os.fsync(written.fileno())

    def add(self, body: Mapping[str, Any], now: float) -> Item | None:
        """keep an event.

        :param body: the event
        :ptype body: Mapping[str, Any]
        :param now: when it came
        :ptype now: float
        :return: the item to be shown, or ``None`` for one that is here already
        :rtype: Item | None
        """
        whole = str(body.get("delivery_id"))
        for had in self.items.values():
            if str(had.body.get("delivery_id")) == whole and had.body.get("to") == body.get("to"):
                if had.body.get("handover") == body.get("handover"):
                    return None
                # it went back and came again: it is read and answered by the new number
                had.body = dict(body)
                if had.state is State.LANDED and had.open:
                    had.state, had.again = State.WAITING, "started"
                return had if had.state is State.WAITING else None
        item = Item(self._short(whole), dict(body), now)
        item.open = not item.is_notice and body.get("expects_answer", body.get("kind") != "message") is True
        self.items = MappingProxyType({**self.items, item.id: item})
        return item

    def _short(self, whole: str) -> str:
        """a short id no other item here has. The end of a version 7 id is random, and its beginning is the time.

        :param whole: the event's own id
        :ptype whole: str
        :return: the id
        :rtype: str
        """
        plain = whole.replace("-", "")
        for length in range(8, len(plain) + 1):
            if (short := plain[-length:]) not in self.items:
                return short
        return f"{plain}-{len(self.items)}"

    def called(self, called: str) -> Item | None:
        """an item by the id the agent calls it, or the service does.

        :param called: either
        :ptype called: str
        :return: the item, or ``None``
        :rtype: Item | None
        """
        name = called.strip().strip("\"'").lower()
        if name in self.items:
            return self.items[name]
        return next((one for one in self.items.values() if name in (one.message_id, one.body.get("delivery_id"))), None)

    def about(self, message_id: str) -> Item | None:
        """the message itself, and not a notice of it.

        :param message_id: its id
        :ptype message_id: str
        :return: the item, or ``None``
        :rtype: Item | None
        """
        found = (one for one in self.items.values() if not one.is_notice and one.message_id == message_id)
        return next(found, None)

    def that(self, *states: State) -> Iterator[Item]:
        """the items that are so far, those first whose turn did not happen.

        :param states: how far
        :ptype states: State
        :return: the items
        :rtype: Iterator[Item]
        """
        found = [one for one in self.items.values() if one.state in states]
        return iter(sorted(found, key=lambda one: not one.first))

    def asks(self, message_id: str, one: Asked) -> None:
        """keep a question of the agent's own.

        :param message_id: its id
        :ptype message_id: str
        :param one: the question
        :ptype one: Asked
        :return: nothing
        :rtype: None
        """
        self.asked = MappingProxyType({**self.asked, message_id: one})

    def asks_no_more(self, message_id: str) -> None:
        """let go of a question of the agent's own, when there is one.

        :param message_id: its id
        :ptype message_id: str
        :return: nothing
        :rtype: None
        """
        self.asked = MappingProxyType({name: one for name, one in self.asked.items() if name != message_id})

    def tells(self, one: Outgoing) -> None:
        """have the service told something, after what it is to be told already.

        :param one: the call
        :ptype one: Outgoing
        :return: nothing
        :rtype: None
        """
        self.outgoing = (*self.outgoing, one)

    def told(self, one: Outgoing) -> None:
        """a call is not to be made any more.

        :param one: the call itself, and not one like it
        :ptype one: Outgoing
        :return: nothing
        :rtype: None
        """
        self.outgoing = tuple(each for each in self.outgoing if each is not one)

    def talked(self, inbox: str, conversation_id: str | None, now: float) -> None:
        """remember the conversation that goes on with an inbox.

        :param inbox: its readable name
        :ptype inbox: str
        :param conversation_id: the conversation, or ``None`` when it is over
        :ptype conversation_id: str | None
        :param now: when
        :ptype now: float
        :return: nothing
        :rtype: None
        """
        talks = {name: each for name, each in self.talks.items() if name != inbox and now - each[1] < _TALKING}
        if conversation_id is not None:
            talks[inbox] = (conversation_id, now)
        self.talks = MappingProxyType(talks)

    def talking(self, inbox: str, now: float) -> str | None:
        """the conversation that goes on with an inbox.

        :param inbox: its readable name
        :ptype inbox: str
        :param now: when
        :ptype now: float
        :return: the conversation, or ``None``
        :rtype: str | None
        """
        found = self.talks.get(inbox)
        return found[0] if found is not None and now - found[1] < _TALKING else None


def moment(said: str | None) -> float | None:
    """a time the service wrote, in seconds since 1970.

    :param said: the time
    :ptype said: str | None
    :return: it, or ``None`` when it is none
    :rtype: float | None
    """
    if said is None:
        return None
    try:
        found = datetime.fromisoformat(said)
    except ValueError:
        return None  # NOSILENT: what the return says: it is no time
    return (found if found.tzinfo is not None else found.replace(tzinfo=UTC)).timestamp()
