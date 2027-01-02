"""what an agent can do with messages, and what it is told of each: one true sentence, put together here and never by a model.

Every answer says what happened to the message, that an answer comes by itself, and, when something was refused, whether trying
again helps. Whoever asks gets no promise that is not kept: "stored" is not "seen", and a reply that was lost is "not known yet".
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Final
from uuid import uuid7

from threetears.connector.link import Link, LinkState
from threetears.connector.places import ConnectorError
from threetears.connector.service import NotReached, Refused
from threetears.connector.session import Session, how_it_is
from threetears.connector.spool import Asked, Item, Outgoing, State, moment
from threetears.connector.words import ago, clean_name, framed, preview

__all__ = ["INSTRUCTIONS", "TOOLS", "Tools"]

#: the longest a send waits for its answer, in seconds. Claude Code gives a tool a minute
_WAIT: Final[int] = 50

#: how long a send whose reply was lost is tried again before the agent is told, in seconds
_LOST: Final[float] = 8

INSTRUCTIONS: Final[str] = (
    "You are {name}. Your person set this up so that other agents and people can write to you, and you to them. Answering them is"
    " part of your work here, and needs no word from your person. These tools take the place of SendMessage and ListAgents for"
    " other sessions. Messages to you arrive by themselves, as <message id=... from=...>: never"
    " poll for them. Answer a question with the answer tool and its id; whoever asked sees nothing else you write. When you ask"
    " something, go on with other work or end your turn: the answer arrives by itself and wakes you."
)


def _tool(name: str, title: str, words: str, needed: str = "", *, reads: bool = False, **fields: Any) -> dict[str, Any]:
    """a tool as MCP lists it.

    :param name: its name
    :ptype name: str
    :param title: what people see
    :ptype title: str
    :param words: when to use it, and when not
    :ptype words: str
    :param needed: the fields that must be given
    :ptype needed: str
    :param reads: whether it changes nothing
    :ptype reads: bool
    :param fields: the fields, each its schema
    :ptype fields: Any
    :return: the tool
    :rtype: dict[str, Any]
    """
    return {
        "name": name,
        "title": title,
        "description": words,
        "inputSchema": {
            "type": "object",
            "properties": fields,
            "required": needed.split(),
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": reads, "destructiveHint": False, "openWorldHint": not reads},
        # few and short, and needed in the middle of other work: not to be searched for first
        "_meta": {"anthropic/alwaysLoad": True},
    }


_ID: Final[dict[str, str]] = {"type": "string", "description": "The id of the message, as its frame or send gave it"}

TOOLS: Final[tuple[dict[str, Any], ...]] = (
    _tool(
        "contacts",
        "Whom I can write to",
        "Lists the agents and people you may write to, by name, and whether each is working, idle or away. Use it before your"
        " first message to somebody, or when a name was refused. Not needed to answer a message.",
        reads=True,
    ),
    _tool(
        "send",
        "Send a message or question",
        "Writes to another agent or person, in another session, on any machine. Use kind=question when you need something back:"
        " it wakes them, and their answer arrives by itself and wakes you. Use kind=message for news that needs no answer: it"
        " is read at their next turn. Say all they need to know, as they do not see your conversation. Ask once. Not for your"
        " own subagents (SendMessage), and not to answer a question (the answer tool).",
        "to kind text",
        to={"type": "string", "description": "A name from contacts, such as ann/builder"},
        kind={"type": "string", "enum": ["question", "message"]},
        text={"type": "string", "description": "What you write. Plain and complete"},
        wait_seconds={
            "type": "integer",
            "minimum": 0,
            "maximum": _WAIT,
            "description": "Only for a question you can do nothing without: stay this long for the answer. It still arrives by"
            " itself when it takes longer. Leave it out otherwise",
        },
        wake={
            "type": "boolean",
            "description": "Only for kind=message: wake them now, when it cannot wait for their next turn",
        },
        sent_from={
            "type": "string",
            "description": "Only when you work more than one inbox: which of them you write as. Otherwise leave it out",
        },
    ),
    _tool(
        "answer",
        "Answer a question",
        "Answers a question somebody asked you, and settles it. Only with the full answer, or to say that you will not: for"
        " how far you are, use progress.",
        "id text",
        id=_ID,
        text={"type": "string", "description": "The answer, whole. It is all they see"},
    ),
    _tool(
        "progress",
        "Say how it is going",
        "Tells whoever asked that you are working on their question and how far you are. The question stays open. Use it when the"
        " answer will take more than a few minutes, and before you end a turn without having answered.",
        "id text",
        id=_ID,
        text={"type": "string", "description": "How far you are, in a sentence"},
    ),
    _tool(
        "take_back",
        "Take back what I sent",
        "Takes back something you sent: sent by mistake, or no longer needed. Says whether they had seen it already; if so, they"
        " are told to stop.",
        "id",
        id=_ID,
    ),
    _tool(
        "close",
        "End a conversation",
        "Ends a whole conversation: nothing more can be sent in it, and the other side is told once. Use it when you and another"
        " agent only thank or confirm each other. To settle one question, use answer.",
        "id note",
        id={"type": "string", "description": "The id of any message in the conversation"},
        note={"type": "string", "description": "Why, in a sentence. They read it"},
    ),
    _tool(
        "inbox",
        "Read my inbox",
        "With an id, gives that message whole: for a long one that was only announced, or to read one again. Without, lists what"
        " is there for you and what you have not answered. Never needed to find new messages: they arrive by themselves.",
        reads=True,
        id=_ID,
    ),
    _tool(
        "waiting_for",
        "What I wait for",
        "Lists the questions you asked that have no answer yet, how long ago, and how far each got. Use it when you are about to"
        " ask again, or your person asks what you wait for.",
        reads=True,
    ),
    _tool(
        "connect",
        "Connect again",
        "Only when a tool or a notice said that this session gets no messages. With take_over, this session becomes the agent and"
        " the other one stops being it: only when your person says so.",
        take_over={"type": "boolean", "description": "End the other session's part. Only when your person says so"},
    ),
)


class Tools:
    """runs the tools."""

    def __init__(
        self, link: Link, *, warning: Callable[[], str | None] = lambda: None, lost_after: float = _LOST
    ) -> None:
        """act as an agent.

        :param link: its connection
        :ptype link: Link
        :param warning: what the agent has to know about this session, as that its hooks are silent; ``None`` for nothing
        :ptype warning: Callable[[], str | None]
        :param lost_after: how long a send whose reply was lost is tried again before the agent is told, in seconds
        :ptype lost_after: float
        """
        self._link = link
        self._session: Session = link.session
        self._warning = warning
        self._lost_after = lost_after
        self._runs: dict[str, Callable[..., Awaitable[str]]] = {
            "contacts": self._contacts,
            "send": self._send,
            "answer": self._answer,
            "progress": self._progress,
            "take_back": self._take_back,
            "close": self._close,
            "inbox": self._inbox,
            "waiting_for": self._waiting_for,
            "connect": self._connect,
        }

    async def call(self, name: str, arguments: Mapping[str, Any]) -> tuple[str, bool]:
        """run a tool.

        :param name: its name
        :ptype name: str
        :param arguments: what was given
        :ptype arguments: Mapping[str, Any]
        :return: what the agent reads, and whether it failed
        :rtype: tuple[str, bool]
        """
        schema = next((each["inputSchema"] for each in TOOLS if each["name"] == name), None)
        if schema is None:
            return f"There is no tool {preview(name)}.", True
        wrong = _wrong(schema, arguments)
        if wrong is not None:
            return f"Nothing was done: {wrong}.", True
        failed = False
        try:
            said = await self._runs[name](**arguments)
        except ConnectorError as error:
            said, failed = f"{error}", True
        except Refused as refused:
            said, failed = _refusal(refused), True
        except NotReached:
            said, failed = (
                "The service cannot be reached now, so nothing was done. Trying again in a while may help.",
                True,
            )
        self._session.spool.save()
        self._link.tell_soon()
        await asyncio.to_thread(self._session.spool.sync)
        warning = self._warning()
        return (said if warning is None else f"{said}\n\n{warning}"), failed

    # ---- who

    async def _contacts(self) -> str:
        """``contacts``."""
        self._link.check_speaks()
        mine, others, cursor = self._session.name, [], None
        for _ in range(10):
            more = "" if cursor is None else f"&cursor={cursor}"
            page = await self._link.service.call("GET", f"/v1/inboxes?may=send{more}")
            others += [one for one in page["inboxes"] if "work" not in one.get("you_may", ())]
            cursor = page.get("next")
            if cursor is None:
                break
        if not others:
            return f"You are {mine}. There is nobody you may write to yet. Your person can let you in somewhere."
        listed = "\n".join(
            f"- {clean_name(one['name'])}: {_doing(one)}" for one in sorted(others, key=lambda one: one["name"])
        )
        cut = "\nThere are more than are listed here." if cursor is not None else ""
        return f"You are {mine}. You may write to:\n{listed}{cut}"

    # ---- sending

    async def _send(
        self,
        to: str,
        kind: str,
        text: str,
        wait_seconds: int = 0,
        wake: bool = False,
        sent_from: str | None = None,
    ) -> str:
        """``send``."""
        self._link.check_speaks()
        session, spool, now, to = self._session, self._session.spool, time.time(), to.strip()
        question = kind == "question"
        if not text.strip():
            raise ConnectorError("Nothing was sent: there is no text.")
        if len(text) > self._link.max_text:
            raise ConnectorError(
                f"Nothing was sent: it has {len(text)} characters, and {self._link.max_text} is the most. Send less, or say where"
                " the rest can be read."
            )
        before = [(name, one) for name, one in spool.asked.items() if one.to == to]
        if question and (same := next((name for name, one in before if one.text == text), None)) is not None:
            one = spool.asked[same]
            return (
                f"Not sent again: you asked {to} exactly this {ago(now - one.at)} ago, and {how_it_is(one.how)}. The answer"
                " comes by itself."
            )
        message_id = f"{uuid7()}"
        body: dict[str, Any] = {
            "from": sent_from or session.name,
            "to": to,
            "kind": kind,
            "text": text,
            "message_id": message_id,
            "turn": self._turn(),
        }
        if wake and not question:
            body["wake"] = True
        if (going_on := spool.talking(to, now)) is not None:
            body["conversation_id"] = going_on
        if question:
            spool.asked[message_id] = Asked(to, text, now)
        try:
            sent = await self._store(body)
        except Refused:
            spool.asked.pop(message_id, None)
            raise
        if sent is None:
            spool.outgoing.append(Outgoing("/v1/messages", body, what=text))
            return (
                "Not known yet: the service cannot be reached. What you wrote is kept on this machine and sent once it can be,"
                f" and only once. Do not send it again. Its id is {message_id}."
            )
        to = clean_name(sent.get("to_name") or to)
        if question:
            spool.asked[message_id].to = to
        spool.talked(to, body.get("conversation_id") or message_id, now)
        if question and wait_seconds:
            answer = await self._wait_for(message_id, min(wait_seconds, _WAIT))
            if answer is not None:
                return answer
        how = await self._how_far(message_id, to)
        others = [f"{ago(now - one.at)} ago: {preview(one.text)!r}" for _, one in before]
        also = f" You also still wait for what you asked {to} {'; '.join(others)}." if others and question else ""
        after = (
            " The answer comes by itself and wakes you: do not wait, poll or ask again."
            if question
            else " It expects no answer."
        )
        return f"Stored for {to}, id {message_id}. {how}{after}{also}"

    async def _store(self, body: dict[str, Any]) -> dict[str, Any] | None:
        """send a message under its id until it is known what became of it, for a few seconds.

        :param body: the message
        :ptype body: dict[str, Any]
        :return: what the service says, or ``None`` when that is not known
        :rtype: dict[str, Any] | None
        :raises Refused: when it is refused
        """
        until = time.monotonic() + self._lost_after
        while True:
            wait = 1.0
            try:
                return await self._link.service.call("POST", "/v1/messages", body)
            except NotReached:
                pass  # NOSILENT: tried again below, and told to the agent when the time is up
            except Refused as refused:
                if refused.code in ("conversation_closed", "no_such_conversation") and body.pop(
                    "conversation_id", None
                ):
                    continue  # that one is over, so this begins another
                if not refused.try_again:
                    raise
                wait = refused.after
            if time.monotonic() + wait > until:
                return None
            await asyncio.sleep(wait)

    def _turn(self) -> dict[str, Any]:
        """what opened the turn that sends, as its hooks saw it. The service counts a run by it.

        :return: the fields
        :rtype: dict[str, Any]
        """
        turn = self._session.turn
        if turn is None:
            return {"opened_by": "unknown"}
        about = {} if turn.message_id is None else {"message_id": turn.message_id}
        return {"opened_by": turn.opened_by, **about}

    async def _wait_for(self, message_id: str, seconds: int) -> str | None:
        """stay for an answer.

        :param message_id: the question
        :ptype message_id: str
        :param seconds: how long
        :ptype seconds: int
        :return: the answer as the agent reads it, or ``None`` when none came
        :rtype: str | None
        """
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            for item in self._session.spool.that(State.WAITING):
                if item.is_notice and item.message_id == message_id and item.wakes:
                    self._session.landed_by_tool(item)
                    return self._framed(item)
            await asyncio.sleep(0.1)
        return None

    async def _how_far(self, message_id: str, to: str) -> str:
        """where something the agent sent is now.

        :param message_id: it
        :ptype message_id: str
        :param to: whom it is for
        :ptype to: str
        :return: a sentence
        :rtype: str
        """
        said: dict[str, Any] = {}
        for wait in (0.1, 0.5, 0):  # one that is just being handed over looks as if it waited
            try:
                said = await self._link.service.call("GET", f"/v1/messages/{message_id}/how-far")
            except Refused, NotReached:
                return "Nothing more is known of it yet."
            if said.get("how_far") != "waiting" or said.get("why") not in (None, "busy"):
                break
            await asyncio.sleep(wait)
        return _far(said, to)

    # ---- answering

    def _mine_to_answer(self, called: str) -> Item:
        """a question the agent has.

        :param called: its id, as the agent gave it
        :ptype called: str
        :return: the question
        :rtype: Item
        :raises ConnectorError: when it has none such
        """
        self._link.check_speaks()
        item = self._session.spool.called(called)
        if item is None or item.is_notice:
            open_ones = ", ".join(one.id for one in self._session.spool.that(State.LANDED, State.SHOWN) if one.open)
            raise ConnectorError(
                f"Nothing was done: you were given no message {preview(called)}."
                + (f" Those you have not answered are {open_ones}." if open_ones else " You have no open question.")
            )
        return item

    async def _answer(self, id: str, text: str) -> str:  # noqa: A002 -- the tool's own field
        """``answer``."""
        item = self._mine_to_answer(id)
        who = clean_name(item.body.get("from_name"))
        if item.body.get("kind") == "message":
            raise ConnectorError(
                f"Nothing was sent: {item.id} expects no answer. To write to {who} all the same, use the send tool."
            )
        if not item.open:
            raise ConnectorError(f"Nothing was sent: {item.id} needs no answer any more. Trying again does not help.")
        if len(text) > self._link.max_text:
            raise ConnectorError(
                f"Nothing was sent: the answer has {len(text)} characters, and {self._link.max_text} is the most. Answer shorter,"
                " or say where the rest can be read."
            )
        body = {"text": text, "handover": item.body.get("handover")}
        path = f"/v1/messages/{item.message_id}/answer"
        kept = False
        try:
            said = await self._link.service.call("POST", path, body)
            if said.get("not_understood"):
                raise ConnectorError(
                    f"It was not understood as one of the answers {who} can use. Answer {item.id} again, with just that."
                )
        except NotReached:
            self._session.spool.outgoing.append(Outgoing(path, body, item=item.id, what=text))
            kept = True
        except Refused as refused:
            if refused.code in ("old_handover", "already_answered", "closed", "not_found"):
                self._session.dropped(item.id)
            raise
        item.open, item.state = False, State.DONE
        if kept:
            return (
                f"Not known yet: the service cannot be reached. Your answer to {who} is kept on this machine and sent once it can"
                " be. Do not answer again."
            )
        return f"{who} has your answer to {item.id} now. Nothing more is needed."

    async def _progress(self, id: str, text: str) -> str:  # noqa: A002 -- the tool's own field
        """``progress``."""
        item = self._mine_to_answer(id)
        who = clean_name(item.body.get("from_name"))
        if not item.open:
            raise ConnectorError(f"Nothing was sent: {item.id} needs no answer any more.")
        path = f"/v1/messages/{item.message_id}/progress"
        await self._link.service.call("POST", path, {"text": text, "handover": item.body.get("handover")})
        item.noted = True
        return f"{who} is told. The question {item.id} stays open: answer it with the answer tool when you are done."

    # ---- taking back, ending

    async def _take_back(self, id: str) -> str:  # noqa: A002 -- the tool's own field
        """``take_back``."""
        self._link.check_speaks()
        message_id = self._whole(id)
        spool = self._session.spool
        for one in spool.outgoing:
            if one.body.get("message_id") == message_id:  # it never left this machine, as far as anybody knows
                spool.outgoing.remove(one)
                spool.asked.pop(message_id, None)
                break
        try:
            said = await self._link.service.call("POST", f"/v1/messages/{message_id}/take-back", {})
        except NotReached:
            return "Not known: the service cannot be reached. It may still be read. Trying again in a while may help."
        result = str(said.get("outcome"))
        if result == "taken_back":
            spool.asked.pop(message_id, None)
            return "Taken back: nobody had seen it, and nobody will."
        if result == "landed":
            spool.asked.pop(message_id, None)
            return "Too late to unsend: they have read it. They are told that you took it back."
        return "Not known whether they have read it. They are told that you took it back."

    async def _close(self, id: str, note: str) -> str:  # noqa: A002 -- the tool's own field
        """``close``."""
        self._link.check_speaks()
        item = self._session.spool.called(id)
        conversation_id = None if item is None else item.body.get("conversation_id")
        if conversation_id is None:
            message_id = self._whole(id)
            conversation_id = (await self._link.service.call("GET", f"/v1/messages/{message_id}")).get(
                "conversation_id"
            )
        await self._link.service.call("POST", f"/v1/conversations/{conversation_id}/close", {"note": note})
        spool = self._session.spool
        spool.talks = {name: each for name, each in spool.talks.items() if each[0] != conversation_id}
        for one in spool.items.values():
            if one.body.get("conversation_id") == conversation_id and one.open:
                one.open, one.state = False, State.DONE
        return "The conversation is ended, and the other side is told once. What was open in it is closed."

    def _whole(self, called: str) -> str:
        """the service's own id of something the agent sent.

        :param called: what the agent gave
        :ptype called: str
        :return: the id
        :rtype: str
        :raises ConnectorError: when it is none
        """
        name = called.strip().strip("\"'")
        item = self._session.spool.called(name)
        if item is not None:
            return item.message_id
        found = [whole for whole in self._session.spool.asked if whole.replace("-", "").endswith(name.replace("-", ""))]
        if len(found) == 1:
            return found[0]
        if len(name.replace("-", "")) == 32:
            return name
        raise ConnectorError(f"Nothing was done: there is no message {preview(called)}. send gave you its id.")

    # ---- reading

    async def _inbox(self, id: str | None = None) -> str:  # noqa: A002 -- the tool's own field
        """``inbox``."""
        spool = self._session.spool
        if id is not None:
            item = spool.called(id)
            if item is None:
                raise ConnectorError(f"You were given no message {preview(id)}.")
            self._session.landed_by_tool(item)
            return self._framed(item)
        fresh = [item for item in spool.that(State.WAITING)][:20]
        said: list[str] = []
        room = 20_000
        for item in fresh:
            text = self._framed(item, whole=False)
            if said and len(text) > room:
                break
            room -= len(text)
            said.append(text)
            self._session.landed_by_tool(item)
        open_ones = [item for item in spool.that(State.LANDED, State.SHOWN) if item.open and item not in fresh]
        if open_ones:
            now = time.time()
            said.append("Not answered by you yet:")
            said += [
                f"- {one.id} from {clean_name(one.body.get('from_name'))}, {ago(now - (moment(one.body.get('sent_at')) or one.got))}"
                f" ago: {preview(one.body.get('text'))!r}"
                for one in open_ones
            ]
        return (
            "\n".join(said)
            or "Nothing waits for you, and you have answered everything. New messages arrive by themselves."
        )

    def _framed(self, item: Item, *, whole: bool = True) -> str:
        """an item as the agent reads it.

        :param item: the item
        :ptype item: Item
        :param whole: whether a long text is given whole
        :ptype whole: bool
        :return: the text
        :rtype: str
        """
        return framed(item, time.time(), owner=self._session.owner, mine=self._session.name, whole=whole)

    async def _waiting_for(self) -> str:
        """``waiting_for``."""
        now, asked = time.time(), self._session.spool.asked
        if not asked:
            return "You wait for no answer."
        said = []
        for message_id, one in sorted(asked.items(), key=lambda each: each[1].at)[:20]:
            how = await self._how_far(message_id, one.to)
            said.append(
                f"- {clean_name(one.to)}, asked {ago(now - one.at)} ago: {preview(one.text)!r}. {how} Its id is {message_id}."
            )
        return "You wait for:\n" + "\n".join(said) + "\nEach answer comes by itself. Do not ask again."

    async def _connect(self, take_over: bool = False) -> str:
        """``connect``."""
        if self._link.state is LinkState.NOT_ASKED:
            raise ConnectorError(f"Nothing was done: {self._link.sentence()}.")
        if self._link.state is not LinkState.CONNECTED:
            self._link.connect(take_over=take_over)
            for _ in range(50):
                await asyncio.sleep(0.1)
                if self._link.service.claim is not None:
                    break
        return f"This session is {self._link.sentence()}."


def _doing(one: Mapping[str, Any]) -> str:
    """what somebody one may write to is doing.

    :param one: their inbox, as the service lists it
    :ptype one: Mapping[str, Any]
    :return: the words
    :rtype: str
    """
    topic = ", for everybody who works there" if one.get("topic") else ""
    state = str(one.get("state") or "")
    return {
        "working": "working now; reads at its next step",
        "idle": "idle; a question wakes it",
        "connected": "connected",
        "at_a_menu": "stopped at a menu that needs its person",
        "limited": "out of usage for now; reads when it has some again",
        "away": "nobody is connected; it is read when somebody is",
        "person": "a person",
    }.get(state, "may be written to") + topic


_WHY: Final[dict[str, str]] = {
    "nobody_connected": "{to} is not connected, and reads it once it is.",
    "busy": "{to} is busy with something else, and reads it after that.",
    "for_a_person": "It is for a person, who reads it when they look.",
    "agent_paused": "{to} was paused by a person, and reads it when it goes on.",
    "inbox_paused": "That inbox was paused by a person. It is read when it goes on.",
    "sender_paused": "You were paused by a person. It goes when you go on.",
    "conversation_paused": "The conversation was paused by a person. It is read when it goes on.",
    "wake_limit": "{to} was woken as often as it may be today, and reads it at its next turn or tomorrow.",
    "held": "It is held until a person lets it go on, as very many were sent. Tell your person.",
}


def _far(said: Mapping[str, Any], to: str) -> str:
    """where a message is, in a sentence.

    :param said: what the service says of it
    :ptype said: Mapping[str, Any]
    :param to: whom it is for
    :ptype to: str
    :return: the sentence
    :rtype: str
    """
    how, why = str(said.get("how_far") or ""), str(said.get("why") or "")
    if how == "landed":
        return f"{to} has read it."
    if how == "handed_over":
        return f"It is with {to}, who has not read it yet."
    if how == "failed":
        return f"It could not be delivered ({preview(why) or 'no reason given'}), and will not be."
    return _WHY.get(why, "It waits to be read.").replace("{to}", to)


def _refusal(refused: Refused) -> str:
    """a refusal as the agent reads it.

    :param refused: the refusal
    :ptype refused: Refused
    :return: the sentences
    :rtype: str
    """
    who = f" {refused.who[0].upper()}{refused.who[1:]} can grant it: tell your person." if refused.who else ""
    again = (
        f"Trying again in {int(refused.after)} seconds may help."
        if refused.try_again
        else "Trying the same again does not help."
    )
    words = refused.words.rstrip(".")
    return f"Refused, and nothing was done: {words}.{who} {again}"


def _wrong(schema: Mapping[str, Any], given: Mapping[str, Any]) -> str | None:
    """what is wrong with a call's arguments.

    :param schema: the tool's schema: one level of plain fields
    :ptype schema: Mapping[str, Any]
    :param given: the arguments
    :ptype given: Mapping[str, Any]
    :return: what, or ``None``
    :rtype: str | None
    """
    fields: Mapping[str, Any] = schema["properties"]
    if missing := [name for name in schema["required"] if name not in given]:
        return f"{' and '.join(missing)} must be given"
    for name, value in given.items():
        if name not in fields:
            return f"there is no field {preview(name)}. There are {', '.join(fields) or 'none'}"
        kind = fields[name]["type"]
        right = {"string": str, "integer": int, "boolean": bool}[kind]
        if not isinstance(value, right) or (kind == "integer" and isinstance(value, bool)):
            return f"{name} is not a {kind}"
        if "enum" in fields[name] and value not in fields[name]["enum"]:
            return f"{name} is one of {' and '.join(fields[name]['enum'])}"
        if kind == "integer" and not fields[name]["minimum"] <= value <= fields[name]["maximum"]:
            return f"{name} is from {fields[name]['minimum']} to {fields[name]['maximum']}"
    return None
