"""the conversations between inboxes: who is in one, whether it goes on, and the run of messages that no person had a hand in.

**The run.** Agents that answer each other can go on for ever, often slowly, so what is counted is the run and not the rate.

- A run is the messages agents sent, each because of the one before. A person's message ends it, and so does a pause. The
  work an agent did on a message is no pause, however long it took.
- A message sent in a turn that another conversation's message opened belongs to that conversation's run.
- A run is held at a number of messages, or at once when the same words come again and again between two inboxes.
- **Held is not dropped.** Each message has its number, and waits while that is higher than what the run is allowed
  (:meth:`~threetears.messaging.rights.MessageRights.holds_back`). Raising that one number lets it all go on, in order.
- Answers are counted and never held.

Nothing here needs a message's words but the digest that tells the same ones apart, which goes when the words do.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from threetears.conversations.requests import Address, RequestRefused
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.keyed import Fragment, Sort, keyset_page

from threetears.messaging.audit import Recording
from threetears.messaging.directory import DirectoryTables
from threetears.messaging.model import Limits
from threetears.messaging.rows import add_row, again, change_row, conversation_row

__all__ = ["Cause", "Conversations", "Counted", "no_such_conversation"]


@dataclass(frozen=True, slots=True)
class Cause:
    """what a message was sent because of.

    :ivar person: whether a person sent it, or opened the turn it was sent in
    :ivar run: the run of the message that opened the turn, when one did: the conversation it is counted in
    """

    person: bool = False
    run: UUID | None = None


@dataclass(frozen=True, slots=True)
class Counted:
    """a message as its run counts it.

    :ivar run: the conversation the run is counted in
    :ivar number: its number there
    :ivar held: why it waits, for a program; ``None`` when it does not
    :ivar first_held: whether it is the first of its run to be held, so that people are told once
    :ivar let_go: whether it let held messages go on, as a person's does
    :ivar both_write: whether the other side wrote in this conversation a moment ago as well
    """

    run: UUID
    number: int
    held: str | None
    first_held: bool
    let_go: bool
    both_write: bool


def no_such_conversation() -> RequestRefused:
    """the one refusal for a conversation somebody is not in, whether it exists or not.

    :return: the refusal
    :rtype: RequestRefused
    """
    return RequestRefused("no_such_conversation", "there is no such conversation, or you are not in it")


class Conversations:
    """one database's conversations. Who may do what with one is for the caller to have checked."""

    def __init__(self, tables: DirectoryTables, limits: Limits, clock: Callable[[], datetime]) -> None:
        """keep conversations.

        :param tables: the collections
        :ptype tables: DirectoryTables
        :param limits: what a run is held to
        :ptype limits: Limits
        :param clock: the time source
        :ptype clock: Callable[[], datetime]
        """
        self._tables = tables
        self._limits = limits
        self._clock = clock

    async def row(self, customer_id: UUID, conversation_id: UUID) -> dict[str, Any] | None:
        """a conversation as it stands in the database.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :return: its row, or ``None``
        :rtype: dict[str, Any] | None
        """
        return await conversation_row(self._tables.conversations, customer_id, conversation_id)

    async def sent(
        self,
        customer_id: UUID,
        conversation_id: UUID,
        *,
        speaker: Address,
        from_inbox: UUID,
        to_inbox: UUID,
        words: str,
        cause: Cause,
    ) -> Counted:
        """count a message about to be sent, and make the conversation when it is the first.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param speaker: who sends it
        :ptype speaker: Address
        :param from_inbox: the inbox it is from
        :ptype from_inbox: UUID
        :param to_inbox: the inbox it goes to
        :ptype to_inbox: UUID
        :param words: its words, which are not kept
        :ptype words: str
        :param cause: what it is sent because of
        :ptype cause: Cause
        :return: how it is counted
        :rtype: Counted
        :raises RequestRefused: ``no_such_conversation`` when the sending inbox is not in it; ``conversation_closed``
        """

        async def once() -> Counted:
            now = self._clock()
            row = await self.row(customer_id, conversation_id)
            if row is not None and f"{from_inbox}" not in row["parties"]:
                raise no_such_conversation()
            if row is not None and row["date_closed"] is not None:
                raise RequestRefused("conversation_closed", "the conversation was closed: start another one")
            parties = {} if row is None else row["parties"]
            others = {who: at for who, at in parties.get(f"{to_inbox}", {}).items() if who != str(speaker)}
            counted, root, change = await self._count(customer_id, conversation_id, row, cause, now)
            if counted.held is None:
                same = _digest(counted.run, from_inbox, to_inbox, words)
                said = change["words"].get(same, 0) + 1
                change["words"] = {**change["words"], same: said}
                change["date_words"] = change["date_words"] or now
                if said >= self._limits.same_words and not cause.person:
                    change["allowed"] = counted.number - 1
                    counted = replace(counted, held="same_words", first_held=True)
            parties = {
                f"{to_inbox}": {},
                **parties,
                f"{from_inbox}": {**parties.get(f"{from_inbox}", {}), str(speaker): now.isoformat()},
            }
            own = {"parties": parties, "counts_in": counted.run, "date_last": now}
            await self._save(customer_id, conversation_id, row, own, root, change)
            recently = (now - self._limits.pause).isoformat()
            return replace(counted, both_write=any(at >= recently for at in others.values()))

        return await again(once)

    async def answered(self, customer_id: UUID, conversation_id: UUID, *, speaker: Address, as_inbox: UUID) -> bool:
        """count an answer. It is never held, and a person's ends the run.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param speaker: who answered
        :ptype speaker: Address
        :param as_inbox: the inbox they answered for
        :ptype as_inbox: UUID
        :return: whether it let held messages go on
        :rtype: bool
        """

        async def once() -> bool:
            now = self._clock()
            row = await self.row(customer_id, conversation_id)
            if row is None:
                return False
            cause = Cause(person=not speaker.is_agent, run=row["counts_in"])
            counted, root, change = await self._count(customer_id, conversation_id, row, cause, now)
            spoke = {**row["parties"].get(f"{as_inbox}", {}), str(speaker): now.isoformat()}
            own = {"parties": {**row["parties"], f"{as_inbox}": spoke}, "counts_in": counted.run, "date_last": now}
            await self._save(customer_id, conversation_id, row, own, root, change)
            return counted.let_go

        return await again(once)

    async def let_go_on(self, customer_id: UUID, conversation_id: UUID, *, recording: Recording | None = None) -> None:
        """let what a conversation's run holds go on, and as many again.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param recording: what records it in the same transaction; ``None`` when nothing does
        :ptype recording: Recording | None
        :return: nothing
        :rtype: None
        """
        row = await self.row(customer_id, conversation_id)
        if row is not None:
            await self.change(
                customer_id,
                row["counts_in"],
                lambda run: {
                    "allowed": run["messages"] + self._limits.run,
                    "words": {},
                    "date_words": None,
                    "date_last": self._clock(),
                },
                recording=recording,
            )

    async def forget_words(self, older_than: timedelta, *, limit: int = 100) -> int:
        """stop counting the same words where that began long ago, so that no digest outlives the words it is of.

        A short message can be guessed from its digest. The next message begins a new count.

        :param older_than: how long words are kept
        :ptype older_than: timedelta
        :param limit: the most conversations to change in one sweep
        :ptype limit: int
        :return: how many it changed
        :rtype: int
        """
        before = self._clock() - older_than
        page = await keyset_page(
            self._tables.conversations.required_l3_pool,
            "message_conversations",
            columns=("customer_id", "conversation_id", "date_words"),
            by={},
            where=[Fragment('t."date_words" IS NOT NULL'), Fragment('t."date_words" < $1', (before,))],
            order=[
                Sort("date_words", cast="timestamptz"),
                Sort("customer_id", cast="uuid"),
                Sort("conversation_id", cast="uuid"),
            ],
            limit=limit,
        )

        def without(row: Mapping[str, Any]) -> Mapping[str, Any] | None:
            old = row["date_words"] is not None and row["date_words"] < before
            return {"words": {}, "date_words": None} if old else None

        for row in page.rows:
            await self.change(row["customer_id"], row["conversation_id"], without)
        return len(page.rows)

    async def change(
        self,
        customer_id: UUID,
        conversation_id: UUID,
        to: Callable[[Mapping[str, Any]], Mapping[str, Any] | None],
        *,
        recording: Recording | None = None,
    ) -> dict[str, Any] | None:
        """change a conversation, decided from it as it stands.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param to: the columns to change, given its row; ``None`` to leave it
        :ptype to: Callable[[Mapping[str, Any]], Mapping[str, Any] | None]
        :param recording: what records it in the same transaction; ``None`` when nothing does
        :ptype recording: Recording | None
        :return: its row as it was, or ``None`` when it was left
        :rtype: dict[str, Any] | None
        """

        async def once() -> dict[str, Any] | None:
            row = await self.row(customer_id, conversation_id)
            changed = None if row is None else to(row)
            if row is None or changed is None:
                return None
            async with self._tables.conversations.required_l3_pool.acquire() as conn, CallerTransaction(conn):
                await change_row(conn, self._tables.conversations, row, **changed)
                if recording is not None:
                    await recording.within(conn)
            return row

        return await again(once)

    async def _count(
        self, customer_id: UUID, conversation_id: UUID, row: dict[str, Any] | None, cause: Cause, now: datetime
    ) -> tuple[Counted, dict[str, Any] | None, dict[str, Any]]:
        """which run a message belongs to and its number there.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param conversation_id: the conversation it is sent in
        :ptype conversation_id: UUID
        :param row: that conversation's row, or ``None`` for a new one
        :ptype row: dict[str, Any] | None
        :param cause: what it is sent because of
        :ptype cause: Cause
        :param now: when
        :ptype now: datetime
        :return: its count, the row of the conversation the run is counted in, and what changes there
        :rtype: tuple[Counted, dict[str, Any] | None, dict[str, Any]]
        """
        root = row
        of = cause.run or (None if row is None else row["counts_in"])
        if of is not None and of != conversation_id:
            root = await self.row(customer_id, of)
        over = cause.person or root is None
        # with nothing to say what it was sent because of, time decides. what is held stays held
        if root is not None and cause.run is None and root["messages"] <= root["allowed"]:
            over = over or root["date_last"] < now - self._limits.pause
        new = {"messages": 0, "allowed": 0, "words": {}, "date_words": None}
        was: Mapping[str, Any] = new if root is None else root
        run = conversation_id if root is None else root["conversation_id"]
        number = was["messages"] + 1
        allowed = was["messages"] + self._limits.run if over else was["allowed"]
        held = "run_limit" if number > allowed else None
        counted = Counted(
            run=run,
            number=number,
            held=held,
            first_held=number == allowed + 1,
            let_go=over and was["messages"] > was["allowed"],
            both_write=False,
        )
        words = {"words": {}, "date_words": None} if over else {name: was[name] for name in ("words", "date_words")}
        change = {"messages": number, "allowed": allowed, **words, "date_last": now}
        return counted, root, change

    async def _save(
        self,
        customer_id: UUID,
        conversation_id: UUID,
        row: dict[str, Any] | None,
        own: Mapping[str, Any],
        root: dict[str, Any] | None,
        change: Mapping[str, Any],
    ) -> None:
        """write a conversation and the run it is counted in, both or neither.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param row: its row as it was read, or ``None`` for a new one
        :ptype row: dict[str, Any] | None
        :param own: what changes in it
        :ptype own: Mapping[str, Any]
        :param root: the row its run is counted in, as it was read; ``None`` when that is the new one
        :ptype root: dict[str, Any] | None
        :param change: what changes there
        :ptype change: Mapping[str, Any]
        :return: nothing
        :rtype: None
        :raises ConcurrentModificationError: when either was changed since
        """
        table = self._tables.conversations
        apart = root is not None and root["conversation_id"] != conversation_id
        mine = dict(own) if apart else {**change, **own}
        async with table.required_l3_pool.acquire() as conn, CallerTransaction(conn):
            if root is not None and apart:
                await change_row(conn, table, root, **change)
            if row is not None:
                await change_row(conn, table, row, **mine)
            else:
                new = {"messages": 0, "allowed": 0, "words": {}, "date_words": None, **mine}
                await add_row(
                    conn,
                    table,
                    customer_id,
                    conversation_id=conversation_id,
                    paused_by=None,
                    closed_by=None,
                    date_closed=None,
                    **new,
                )


def _digest(run: UUID, one: UUID, other: UUID, words: str) -> str:
    """what tells the same words apart between two inboxes in a run, in either direction. Nothing can be read from it.

    :param run: the run
    :ptype run: UUID
    :param one: an inbox
    :ptype one: UUID
    :param other: the other
    :ptype other: UUID
    :param words: the words
    :ptype words: str
    :return: the digest
    :rtype: str
    """
    pair = "".join(sorted((f"{one}", f"{other}")))
    return hashlib.sha256(f"{run}{pair}{' '.join(words.split())}".encode()).hexdigest()
