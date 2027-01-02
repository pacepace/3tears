"""what people look over: conversations, and which conversations and agents wait, and why.

An administrator sees everything of their customer. Anybody else sees a conversation when they work one of its inboxes or may read
it, each message of it that they may read, and the agents they own.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Final
from uuid import UUID

from threetears.conversations.requests import Address
from threetears.core.keyed import Fragment, KeyPage, Sort, keyset_page, read_by

from threetears.messaging.conversations import no_such_conversation
from threetears.messaging.directory import DirectoryTables, MessageDirectory
from threetears.messaging.messenger import Messenger
from threetears.messaging.model import Agent, Person, Speaker
from threetears.messaging.permissions import MessageAction
from threetears.messaging.rights import MessageRights, wakes_left
from threetears.messaging.service.names import Names
from threetears.messaging.service.reading import Reading

__all__ = ["Overview", "Show"]

#: how many rows one statement reads, and how many statements one page may take: somebody who may see few of very many
#: conversations is given an empty page with another after it, and not one that takes long
_ROWS: Final[int] = 50
_LOOKS: Final[int] = 10

#: the last to be written in first
_LAST_FIRST: Final[tuple[Sort, ...]] = (
    Sort("date_last", descending=True, cast="timestamptz"),
    Sort("conversation_id", descending=True, cast="uuid"),
)


class Show(StrEnum):
    """which conversations.

    :cvar ALL: every one, closed ones too
    :cvar OPEN: those that were not closed
    :cvar HELD: those whose run waits for a person, and those counted in such a run
    :cvar PAUSED: those somebody paused
    """

    ALL = "all"
    OPEN = "open"
    HELD = "held"
    PAUSED = "paused"


class Overview:
    """what one service's people look over."""

    def __init__(
        self,
        tables: DirectoryTables,
        rights: MessageRights,
        messenger: Messenger,
        directory: MessageDirectory,
        reading: Reading,
        names: Names,
    ) -> None:
        """look over one service.

        :param tables: the directory's collections
        :ptype tables: DirectoryTables
        :param rights: who may do what
        :ptype rights: MessageRights
        :param messenger: the messages and conversations
        :ptype messenger: Messenger
        :param directory: who administers
        :ptype directory: MessageDirectory
        :param reading: what somebody may read
        :ptype reading: Reading
        :param names: readable names
        :ptype names: Names
        """
        self._tables = tables
        self._rights = rights
        self._messenger = messenger
        self._directory = directory
        self._reading = reading
        self._names = names

    # ---- conversations

    async def conversations(self, who: Person, show: Show, cursor: str | None) -> dict[str, Any]:
        """a page of the conversations somebody may see, the last to be written in first.

        :param who: who
        :ptype who: Person
        :param show: which
        :ptype show: Show
        :param cursor: where the last page ended
        :ptype cursor: str | None
        :return: the page. One with few in it may have another after it
        :rtype: dict[str, Any]
        """
        administers = await self._directory.administers(who)
        found: dict[UUID, dict[str, Any]] = {}
        for _ in range(_LOOKS):
            page = await self._page(who.customer_id, show, cursor)
            rows = self._tables.conversations.coerced(page.rows)
            if show is Show.HELD:
                rows += [one for row in rows for one in await self._held_with(who.customer_id, row["conversation_id"])]
            for row in rows:
                may = await self._may(who, row, administers)
                if may and row["conversation_id"] not in found:
                    found[row["conversation_id"]] = await self._conversation(row, may_change="change" in may)
            cursor = page.next_cursor
            if cursor is None or len(found) >= _ROWS:
                break
        return {"conversations": list(found.values()), "next": cursor}

    async def _page(self, customer_id: UUID, show: Show, cursor: str | None) -> KeyPage:
        """a page of one list. Each is read by an index of its own, so few that wait are found among many.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param show: which list
        :ptype show: Show
        :param cursor: where the page before ended
        :ptype cursor: str | None
        :return: the page
        :rtype: KeyPage
        """
        pages = {Show.ALL: self._all, Show.OPEN: self._open, Show.HELD: self._held, Show.PAUSED: self._paused}
        return await pages[show](customer_id, cursor)

    async def _all(self, customer_id: UUID, cursor: str | None) -> KeyPage:
        """a page of every conversation.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param cursor: where the page before ended
        :ptype cursor: str | None
        :return: the page
        :rtype: KeyPage
        """
        return await keyset_page(
            self._tables.conversations.required_l3_pool,
            "message_conversations",
            columns=None,
            by={"customer_id": customer_id},
            order=_LAST_FIRST,
            limit=_ROWS,
            cursor=cursor,
        )

    async def _open(self, customer_id: UUID, cursor: str | None) -> KeyPage:
        """a page of those that were not closed.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param cursor: where the page before ended
        :ptype cursor: str | None
        :return: the page
        :rtype: KeyPage
        """
        return await keyset_page(
            self._tables.conversations.required_l3_pool,
            "message_conversations",
            columns=None,
            by={"customer_id": customer_id},
            where=[Fragment('t."date_closed" IS NULL')],
            order=_LAST_FIRST,
            limit=_ROWS,
            cursor=cursor,
        )

    async def _held(self, customer_id: UUID, cursor: str | None) -> KeyPage:
        """a page of those whose own run waits.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param cursor: where the page before ended
        :ptype cursor: str | None
        :return: the page
        :rtype: KeyPage
        """
        return await keyset_page(
            self._tables.conversations.required_l3_pool,
            "message_conversations",
            columns=None,
            by={"customer_id": customer_id},
            where=[Fragment('t."messages" > t."allowed"'), Fragment('t."date_closed" IS NULL')],
            order=_LAST_FIRST,
            limit=_ROWS,
            cursor=cursor,
        )

    async def _paused(self, customer_id: UUID, cursor: str | None) -> KeyPage:
        """a page of those somebody paused.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param cursor: where the page before ended
        :ptype cursor: str | None
        :return: the page
        :rtype: KeyPage
        """
        return await keyset_page(
            self._tables.conversations.required_l3_pool,
            "message_conversations",
            columns=None,
            by={"customer_id": customer_id},
            where=[Fragment('t."paused_by" IS NOT NULL'), Fragment('t."date_closed" IS NULL')],
            order=_LAST_FIRST,
            limit=_ROWS,
            cursor=cursor,
        )

    async def _held_with(self, customer_id: UUID, run: UUID) -> list[dict[str, Any]]:
        """the other open conversations counted in a run, which wait with it.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param run: the conversation the run is counted in
        :ptype run: UUID
        :return: their rows
        :rtype: list[dict[str, Any]]
        """
        table = self._tables.conversations
        found = await read_by(
            table.required_l3_pool, "message_conversations", by={"customer_id": customer_id, "counts_in": run}
        )
        return [row for row in table.coerced(found) if row["conversation_id"] != run and row["date_closed"] is None]

    async def _may(self, who: Person, row: Mapping[str, Any], administers: bool) -> frozenset[str]:
        """what somebody may do about a conversation.

        :param who: who
        :ptype who: Person
        :param row: the conversation's row
        :ptype row: Mapping[str, Any]
        :param administers: whether they are an administrator
        :ptype administers: bool
        :return: ``see``, and ``change`` when they may pause it, let it go on and stop it
        :rtype: frozenset[str]
        """
        if administers:
            return frozenset({"see", "change"})
        me, may = Speaker(who.customer_id, who.user_id), set[str]()
        for inbox_id in row["parties"]:
            inbox = await self._rights.inbox(who.customer_id, UUID(inbox_id))
            if inbox is None:
                continue
            if await self._rights.holds(me, MessageAction.WORK, inbox):
                return frozenset({"see", "change"})
            if await self._rights.holds(me, MessageAction.READ, inbox):
                may.add("see")
        return frozenset(may)

    async def _conversation(self, row: Mapping[str, Any], *, may_change: bool) -> dict[str, Any]:
        """a conversation as people are sent it.

        :param row: its row
        :ptype row: Mapping[str, Any]
        :param may_change: whether whoever asks may pause it, let it go on and stop it
        :ptype may_change: bool
        :return: the JSON
        :rtype: dict[str, Any]
        """
        customer_id, run = row["customer_id"], row
        if row["counts_in"] != row["conversation_id"]:
            run = await self._messenger.conversations.row(customer_id, row["counts_in"]) or row
        held = row["date_closed"] is None and run["messages"] > run["allowed"]
        same = any(said >= self._rights.limits.same_words for said in run["words"].values())
        between = []
        for inbox_id, spoke in sorted(row["parties"].items()):
            inbox = await self._rights.inbox(customer_id, UUID(inbox_id))
            between.append(
                {
                    "inbox": inbox_id,
                    "inbox_name": None if inbox is None else inbox.name,
                    "spoke": [
                        {"who": one, "who_name": await self._named(customer_id, one), "last_at": at}
                        for one, at in sorted(spoke.items(), key=lambda pair: str(pair[1]))
                    ],
                }
            )
        paused_by = None if row["paused_by"] is None else f"{Address.user(row['paused_by'])}"
        return {
            "conversation_id": f"{row['conversation_id']}",
            "between": between,
            "started_at": row["date_created"].isoformat(),
            "last_at": row["date_last"].isoformat(),
            "paused": paused_by is not None,
            "paused_by": paused_by,
            "paused_by_name": await self._named(customer_id, paused_by),
            "held": held,
            "held_why": ("same_words" if same else "run_limit") if held else None,
            "held_in": f"{row['counts_in']}" if held else None,
            "closed_at": None if row["date_closed"] is None else row["date_closed"].isoformat(),
            "closed_by": row["closed_by"],
            "closed_by_name": await self._named(customer_id, row["closed_by"]),
            "you_may_change": may_change and row["date_closed"] is None,
        }

    async def _named(self, customer_id: UUID, who: str | None) -> str | None:
        """somebody's name.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param who: their address, or ``None`` for nobody
        :ptype who: str | None
        :return: the name, or ``None``
        :rtype: str | None
        """
        return None if who is None else await self._names.of(customer_id, Address.parse(who))

    async def messages(self, who: Person, conversation_id: UUID, cursor: str | None) -> dict[str, Any]:
        """a page of a conversation's messages in the order they were sent, each with how far it has got.

        :param who: who
        :ptype who: Person
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param cursor: where the last page ended
        :ptype cursor: str | None
        :return: the conversation and the page. A message they may not read is left out
        :rtype: dict[str, Any]
        :raises RequestRefused: ``no_such_conversation``: also for one they may not see
        """
        row = await self._messenger.conversations.row(who.customer_id, conversation_id)
        administers = await self._directory.administers(who)
        may = frozenset[str]() if row is None else await self._may(who, row, administers)
        if row is None or not may:
            raise no_such_conversation()
        page = await keyset_page(
            self._tables.conversations.required_l3_pool,
            "conversation_requests",
            columns=("request_id", "date_created"),
            by={"customer_id": who.customer_id, "conversation_id": conversation_id},
            order=[Sort("date_created", cast="timestamptz"), Sort("request_id", cast="uuid")],
            limit=_ROWS,
            cursor=cursor,
        )
        me, found = Speaker(who.customer_id, who.user_id), []
        for one in page.rows:
            request = await self._messenger.broker.get(who.customer_id, one["request_id"])
            if request is None or request.notice is not None:
                continue
            if administers or await self._reading.may_see(me, request):
                reached = await self._messenger.reached(request)
                found.append(await self._reading.described(request) | {"how_far": reached.how_far, "why": reached.why})
        return {
            "conversation": await self._conversation(row, may_change="change" in may),
            "messages": found,
            "next": page.next_cursor,
        }

    # ---- agents

    async def agents(self, who: Person, *, waiting: bool, everyone: bool, cursor: str | None) -> dict[str, Any]:
        """a page of somebody's agents, each with what it is doing and why it is given nothing now.

        :param who: who
        :ptype who: Person
        :param waiting: only those that are paused, or were woken as often as they may be today
        :ptype waiting: bool
        :param everyone: an administrator's page of every agent of the customer. For anybody else it is their own all the same
        :ptype everyone: bool
        :param cursor: where the last page ended
        :ptype cursor: str | None
        :return: the page. One with few in it may have another after it
        :rtype: dict[str, Any]
        """
        agents, following = self._tables.agents, None
        if everyone and await self._directory.administers(who):
            page = await keyset_page(
                agents.required_l3_pool,
                "message_agents",
                columns=None,
                by={"customer_id": who.customer_id},
                order=[Sort("agent_id", cast="uuid")],
                limit=_ROWS,
                cursor=cursor,
            )
            rows, following = agents.coerced(page.rows), page.next_cursor
        else:
            own = [
                await agents.get((who.customer_id, agent.agent_id)) for agent in await self._directory.agents_of(who)
            ]
            rows = [agent.to_dict() for agent in own if agent is not None]
        found = []
        doing = await self._reading.doing(who.customer_id, [row["agent_id"] for row in rows])
        for row in rows:
            left = wakes_left(row, self._rights.limits, self._rights.clock())
            why = "agent_paused" if row["paused_by"] is not None else "wake_limit" if left <= 0 else None
            if row["date_removed"] is not None or (waiting and why is None):
                continue
            paused_by = None if row["paused_by"] is None else f"{Address.user(row['paused_by'])}"
            found.append(
                await self._reading.agent(Agent.from_row(row))
                | {
                    "state": doing[row["agent_id"]],
                    "why": why,
                    "paused_by": paused_by,
                    "paused_by_name": await self._named(who.customer_id, paused_by),
                    "wakes_left_today": max(left, 0),
                }
            )
        return {"agents": found, "next": following}
