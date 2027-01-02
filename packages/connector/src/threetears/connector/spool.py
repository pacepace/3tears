"""what the agent was given, what landed, what it waits for and what the service has not been told yet. All of it on disk.

An event is written here before the service is told that it arrived. So a connector that is killed shows it again, and one that
is sent twice is shown once.

**One session at a time has it**: the one that is the agent. Another session in the same folder reads it and writes nothing, and reads
it again when it becomes the agent.

- **waiting**: here, and not shown.
- **shown**: a hook printed it, or the waiting hook woke the session with it. That is not proof.
- **landed**: it was seen in the session's own record, or in the prompt that came of it. The service is told it was read.
- **done**: answered, or nothing is left to do about it.
- **dropped**: the agent's no more: it was called off, or another agent has it. It may come again.

**An item moves only by its own methods and this spool's.** They know what goes with each step, and everybody else reads.

**A file that cannot be written is said to be that.** :attr:`Spool.trouble` has the words until a later write works.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from threetears.observe import contain, get_logger

from threetears.connector.places import ConnectorError, read_json, write_private

__all__ = ["Asked", "Item", "NotKept", "Outgoing", "Spool", "State", "moment"]

log = get_logger(__name__)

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
    DROPPED = "dropped"


class NotKept(ConnectorError):
    """an event could not be written to the spool's file, so the service is not told that it is here."""


@dataclass(frozen=True, slots=True)
class Item:
    """one event of the agent's stream. Frozen to everybody else: its own methods are its steps.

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
    def asks(self) -> bool:
        """whether it came as a question, answered by now or not.

        :return: whether
        :rtype: bool
        """
        return not self.is_notice and self.body.get("expects_answer", self.body.get("kind") != "message") is True

    @property
    def handover(self) -> int | None:
        """the number it was handed over with. It has another each time it comes.

        :return: the number, or ``None`` for one of this machine's own
        :rtype: int | None
        """
        return self.body.get("handover")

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

    # ---- its steps

    def _becomes(self, **to: Any) -> None:
        """change it. Only the steps below do.

        :param to: what is changed, by name
        :ptype to: Any
        :return: nothing
        :rtype: None
        """
        for name, value in to.items():
            object.__setattr__(self, name, value)

    def show(self, by: str, now: float) -> None:
        """it is shown.

        :param by: how
        :ptype by: str
        :param now: when
        :ptype now: float
        :return: nothing
        :rtype: None
        """
        self._becomes(state=State.SHOWN, shown=now, shown_by=by, steps=0, first=False)

    def not_seen(self) -> None:
        """the session took a step, and there was no sign of it.

        :return: nothing
        :rtype: None
        """
        self._becomes(steps=self.steps + 1)

    def wait_again(self, why: str | None = None, *, first: bool = False) -> None:
        """it is to be shown again.

        :param why: why, as its label says; ``None`` leaves the one it has
        :ptype why: str | None
        :param first: whether before all others
        :ptype first: bool
        :return: nothing
        :rtype: None
        """
        self._becomes(state=State.WAITING, again=why or self.again, first=first or self.first, pushed=False)

    def land(self) -> None:
        """it is in front of the model.

        :return: nothing
        :rtype: None
        """
        self._becomes(state=State.LANDED if self.open else State.DONE, noted=False)

    def push(self) -> None:
        """a turn is kept from ending for it.

        :return: nothing
        :rtype: None
        """
        self._becomes(pushed=True)

    def note(self) -> None:
        """the agent said how it is going.

        :return: nothing
        :rtype: None
        """
        self._becomes(noted=True)

    def settle(self) -> None:
        """nothing is left to do about it: it was answered, or its conversation is over.

        :return: nothing
        :rtype: None
        """
        self._becomes(state=State.DONE, open=False)

    def drop(self) -> None:
        """it is the agent's no more.

        :return: nothing
        :rtype: None
        """
        self._becomes(state=State.DROPPED, open=False)

    def call_off(self) -> None:
        """no answer is wanted any more. One on its way to the model stays so.

        :return: nothing
        :rtype: None
        """
        if self.state is State.SHOWN:
            self._becomes(open=False)
        else:
            self.drop()

    def open_again(self, why: str | None) -> None:
        """it is to be shown, and answered when it is a question, whatever became of it before.

        :param why: why, as its label says; ``None`` for one that is new
        :ptype why: str | None
        :return: nothing
        :rtype: None
        """
        self.wait_again(why)
        self._becomes(open=self.asks)

    def given_again(self, body: Mapping[str, Any]) -> None:
        """it was handed over again. It is read and answered by the new number.

        :param body: the event as it came now
        :ptype body: Mapping[str, Any]
        :return: nothing
        :rtype: None
        """
        self._becomes(body=dict(body))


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
    :ivar trouble: why its file could not be written when that was last tried, for people; ``""`` when it was
    """

    path: Path | None
    items: Mapping[str, Item] = MappingProxyType({})
    asked: Mapping[str, Asked] = MappingProxyType({})
    talks: Mapping[str, tuple[str, float]] = MappingProxyType({})
    outgoing: tuple[Outgoing, ...] = ()
    held: bool = False
    trouble: str = field(default="", init=False)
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
        try:
            items = [Item(**each | {"state": State(each["state"])}) for each in said.get("items", ())]
            return cls(
                path,
                items=MappingProxyType({item.id: item for item in items}),
                asked=MappingProxyType({name: Asked(**each) for name, each in said.get("asked", {}).items()}),
                talks=MappingProxyType({name: (each[0], each[1]) for name, each in said.get("talks", {}).items()}),
                outgoing=tuple(Outgoing(**each) for each in said.get("outgoing", ())),
            )
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:  # JSON, and none of this version's
            raise ConnectorError(
                f"{path} cannot be understood ({type(exc).__name__}). Move it away and try again"
            ) from exc

    def take_up(self) -> bool:
        """have it from now on, as another session may have left it.

        :return: whether it was not this process's before
        :rtype: bool
        :raises ConnectorError: when it cannot be read
        """
        was = self.held
        if self.path is not None:
            now = Spool.load(self.path)
            if not was or self.trouble:  # what was sent before the connection was there, or could not be written
                now.outgoing += tuple(one for one in self.outgoing if one not in now.outgoing)
                now.asked = MappingProxyType({**self.asked, **now.asked})
            self._written = b""
            self.items, self.asked, self.talks, self.outgoing = now.items, now.asked, now.talks, now.outgoing
        self.held = True  # only now: one that could not be read is not written over
        return not was

    def save(self) -> bool:
        """write it, when it is this process's and something changed. It does not wait for the disk: hooks wait for this.

        It never fails its caller. What could not be written is written with the next call that can.

        :return: whether the file holds all of it, or need not
        :rtype: bool
        """
        if self.path is None or not self.held:
            return True
        done = [one for one in self.items.values() if one.state in (State.DONE, State.DROPPED)]
        if old := {one.id for one in done[:-_REMEMBERED]}:
            self.items = MappingProxyType({name: one for name, one in self.items.items() if name not in old})
        said = {
            "items": [asdict(one) for one in self.items.values()],
            "asked": {name: asdict(one) for name, one in self.asked.items()},
            "talks": dict(self.talks),
            "outgoing": [asdict(one) for one in self.outgoing],
        }
        content = json.dumps(said, ensure_ascii=False).encode()
        if content != self._written or self.trouble:
            try:
                write_private(self.path, content, sync=False)
            except OSError as exc:
                return self._not_written(exc)
            self._written, self.trouble = content, ""
        return True

    def sync(self) -> bool:
        """wait until what was written is on the disk. It may take a second, so it is for a thread.

        :return: whether it is
        :rtype: bool
        """
        if self.path is not None and self.held:
            try:
                with self.path.open("rb") as written:
                    os.fsync(written.fileno())
            except FileNotFoundError:
                return not self.trouble  # NOSILENT: nothing was written yet, or the agent was taken away
            except OSError as exc:
                return self._not_written(exc)
        return not self.trouble

    def _not_written(self, exc: OSError) -> bool:
        """keep why the file could not be written, and record it once.

        :param exc: the failure
        :ptype exc: OSError
        :return: ``False``: it is not written
        :rtype: bool
        """
        why = f"{self.path} cannot be written ({exc.strerror or type(exc).__name__})"
        if why != self.trouble:
            contain(exc, log=log, what="the spool could not be written", extra={"file": f"{self.path}"}, level="error")
        self.trouble = why
        return False

    def add(self, body: Mapping[str, Any], now: float, *, again: str | None = None) -> Item | None:
        """keep an event.

        :param body: the event
        :ptype body: Mapping[str, Any]
        :param now: when it came
        :ptype now: float
        :param again: why one that is new here is no new one, as its label says
        :ptype again: str | None
        :return: the item to be shown, or ``None`` for one that is here already
        :rtype: Item | None
        """
        whole = str(body.get("delivery_id"))
        for had in self.items.values():
            if str(had.body.get("delivery_id")) == whole and had.body.get("to") == body.get("to"):
                return None if had.handover == body.get("handover") else self._given_again(had, body)
        item = Item(self._short(whole), dict(body), now, again=again)
        item.open_again(again)
        self.items = MappingProxyType({**self.items, item.id: item})
        return item

    def _given_again(self, item: Item, body: Mapping[str, Any]) -> Item | None:
        """an item went back and came again, with a new number. What was to be told by the old one would be refused.

        :param item: the item
        :ptype item: Item
        :param body: the event as it came now
        :ptype body: Mapping[str, Any]
        :return: the item when it is to be shown, or ``None``
        :rtype: Item | None
        """
        item.given_again(body)
        answer = next((one for one in self.outgoing if one.item == item.id and one.path.endswith("/answer")), None)
        self.outgoing = tuple(
            replace(one, body=one.body | {"handover": item.handover}) if one is answer else one
            for one in self.outgoing
            if one.item != item.id or one is answer
        )
        if (
            answer is not None or item.state is State.SHOWN
        ):  # answered, or about to land: both tell it by the new number
            return None
        if item.state is State.DONE and not item.asks:  # the agent has it, and nobody was told
            self._read(item)
            return None
        if item.state is not State.WAITING:  # a question that still wants an answer, or one it may never have seen
            item.open_again("started")
        return item

    def forget(self, item: Item) -> None:
        """have an item here no more, as if it had not come.

        :param item: it
        :ptype item: Item
        :return: nothing
        :rtype: None
        """
        self.items = MappingProxyType({name: one for name, one in self.items.items() if one is not item})

    def landed(self, item: Item) -> None:
        """an item is in front of the model: the service is told that it was read.

        :param item: it
        :ptype item: Item
        :return: nothing
        :rtype: None
        """
        item.land()
        self._read(item)

    def finish(self, item: Item) -> None:
        """be done with an item nobody has to show.

        :param item: it
        :ptype item: Item
        :return: nothing
        :rtype: None
        """
        item.settle()
        self._read(item)

    def _read(self, item: Item) -> None:
        """have the service told that an item was read.

        :param item: it
        :ptype item: Item
        :return: nothing
        :rtype: None
        """
        if item.handover is not None:
            woke = {"woke": True} if item.shown_by == "wake" else {}
            self.tells(Outgoing("/v1/read", item.of() | woke, item=item.id))

    def refused(self, item_id: str, handover: int | None) -> None:
        """the service said that a number is old: the item went back, or another agent has it.

        :param item_id: the item
        :ptype item_id: str
        :param handover: the number that was refused. One that came again meanwhile has another, and stays
        :ptype handover: int | None
        :return: nothing
        :rtype: None
        """
        item = self.items.get(item_id)
        # one that is done was seen by the agent, and is not to be shown again for this
        if item is not None and item.handover == handover and item.state is not State.DONE:
            item.drop()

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
