"""what may be called, and what each call answers.

**Adding a call is one function and one line.** A function takes a :class:`Call`, whose caller is known and whose body is checked,
and answers what is sent as JSON. Its line in :data:`CALLS` gives the method, the path, who may call it and the body it takes.
_Who the caller is, the claim's number, the length of every text, and turning a refusal into an answer are done once, here, for all.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Final, cast
from uuid import UUID, uuid7

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from threetears.conversations.requests import (
    Address,
    AnswerShape,
    AnswerShapeType,
    DeliveryStatus,
    RequestKind,
    StreamChannel,
)
from threetears.observe import contain, get_context, get_logger, set_context

from threetears.messaging.agent_keys import AgentKeys
from threetears.messaging.claims import AgentClaims, Claim
from threetears.messaging.control import MessageControl
from threetears.messaging.directory import MessageDirectory
from threetears.messaging.messenger import Messenger
from threetears.messaging.model import KeyPurpose, Message, OpenQuestion, Person, Space, Speaker
from threetears.messaging.permissions import MessageAction
from threetears.messaging.person_keys import PersonKey, PersonKeys
from threetears.messaging.service import wire
from threetears.messaging.service.door import AgentCaller, Door
from threetears.messaging.service.names import Names
from threetears.messaging.service.overview import Overview, Show
from threetears.messaging.service.reading import Reading, Which, described_inbox
from threetears.messaging.service.refusals import CallRefused, refusal_of
from threetears.messaging.service.stream import AgentStreams, hidden

__all__ = ["CALLS", "CAPABILITIES", "CODE_LASTS", "Call", "MessagingApi"]

log = get_logger(__name__)

#: what this service can do, for a caller to look at before it relies on it. A word is added when something is, never changed
CAPABILITIES: Final[tuple[str, ...]] = (
    "confirmed-stream",
    "inboxes",
    "questions",
    "approvals",
    "topics",
    "claims",
    "turns",
    "wakes",
    "take-back",
    "pauses",
    "conversations",
    "overview",
)

#: how much larger than its longest text a call may be: names, ids, details and an approval's arguments
_BESIDE_TEXT: Final[int] = 256 * 1024

#: how long a code that registers a key works
CODE_LASTS: Final[timedelta] = timedelta(minutes=15)

#: what a session may say about itself, in characters of JSON
_SESSION: Final[int] = 4000


class _Who(StrEnum):
    """who may make a call.

    :cvar NOBODY_YET: an agent, or a person's machine, that has no token: it brings a proof of its key
    :cvar PERSON: a person
    :cvar SESSION_MAKER: a person, by a key that may be for no more than adding the agents of their sessions
    :cvar AGENT: an agent whose session holds its claim
    :cvar UNCLAIMED_AGENT: an agent, for the one call that makes a claim
    :cvar EITHER: a person or an agent with a claim
    """

    NOBODY_YET = "nobody_yet"
    PERSON = "person"
    SESSION_MAKER = "session_maker"
    AGENT = "agent"
    UNCLAIMED_AGENT = "unclaimed_agent"
    EITHER = "either"


@dataclass(frozen=True, slots=True)
class MessagingApi:
    """what the calls are answered from.

    :ivar directory: people, agents and inboxes
    :ivar people: how people prove themselves by a key
    :ivar keys: how agents prove themselves
    :ivar claims: which session is each agent
    :ivar messenger: messages
    :ivar control: pausing, stopping and handing on
    :ivar reading: what somebody may read
    :ivar overview: what people look over
    :ivar names: readable names
    :ivar streams: agents' streams
    :ivar channel: where deliveries go, told when an agent is ready for more
    :ivar door: who calls
    :ivar max_text: the most characters one text may have
    """

    directory: MessageDirectory
    people: PersonKeys
    keys: AgentKeys
    claims: AgentClaims
    messenger: Messenger
    control: MessageControl
    reading: Reading
    overview: Overview
    names: Names
    streams: AgentStreams
    channel: StreamChannel
    door: Door
    max_text: int


@dataclass(frozen=True, slots=True)
class Call:
    """one call, its caller known and its body checked.

    :ivar api: what it is answered from
    :ivar request: the call as it came
    :ivar caller: who calls, or ``None`` where nobody has to be known
    :ivar body: what was sent, by the endpoint's model
    """

    api: MessagingApi
    request: Request
    caller: Person | AgentCaller | None
    body: Any = field(default=None, repr=False)

    @property
    def person(self) -> Person:
        """the person who calls.

        :return: the person
        :rtype: Person
        """
        assert isinstance(self.caller, Person)
        return self.caller

    @property
    def agent(self) -> AgentCaller:
        """the agent that calls.

        :return: the agent
        :rtype: AgentCaller
        """
        assert isinstance(self.caller, AgentCaller)
        return self.caller

    @property
    def speaker(self) -> Speaker:
        """who calls, as who sends and answers.

        :return: the speaker
        :rtype: Speaker
        """
        if isinstance(self.caller, AgentCaller):
            return self.caller.speaker
        approves = self.person.purpose.covers(KeyPurpose.APPROVE)
        return Speaker(self.person.customer_id, self.person.user_id, approves=approves)

    def id(self, name: str) -> UUID:
        """an id in the path.

        :param name: its name there
        :ptype name: str
        :return: the id
        :rtype: UUID
        """
        return cast(UUID, self.request.path_params[name])


@dataclass(frozen=True, slots=True)
class _Endpoint:
    """one thing that may be called.

    :ivar method: the HTTP method
    :ivar path: the path
    :ivar who: who may
    :ivar answer: what answers it
    :ivar body: the model of its body, or ``None`` when it takes none
    """

    method: str
    path: str
    who: _Who
    answer: Callable[[Call], Awaitable[Any]]
    body: type[BaseModel] | None = None

    def route(self, api: MessagingApi) -> Route:
        """the web framework's route for it.

        :param api: what it is answered from
        :ptype api: MessagingApi
        :return: the route
        :rtype: Route
        """

        async def handle(request: Request) -> Response:
            return await self._handle(api, request)

        return Route(self.path, handle, methods=[self.method])

    async def _handle(self, api: MessagingApi, request: Request) -> Response:
        """answer a call, or say why not.

        :param api: what it is answered from
        :ptype api: MessagingApi
        :param request: the call
        :ptype request: Request
        :return: the answer
        :rtype: Response
        """
        _named_in_log(None)
        try:
            # who it is before what it says: a stranger learns nothing from how a body is refused
            caller = await self._caller(api, request)
            _named_in_log(caller)
            body = None if self.body is None else self.body.model_validate(await _json(request, api.max_text))
            answer = await self.answer(Call(api, request, caller, body))
            return answer if isinstance(answer, Response) else JSONResponse(answer)
        except Exception as exc:  # noqa: BLE001 -- recorded below; every failure is an answer the caller can read
            refused = refusal_of(exc)
            if refused is None:
                contain(hidden(exc), log=log, what="a call failed", extra={"path": self.path}, level="error")
                written = get_context().get("cid")
                refused = CallRefused(
                    "failed",
                    "this service made a mistake, and it is written down: tell whoever runs it the request id",
                    500,
                    request_id=written,
                )
            else:
                about = {"path": self.path, "code": refused.code, "because": type(exc).__name__}
                log.info("a call was refused", extra={"extra_data": about})
            after = {} if refused.retry_after is None else {"retry-after": f"{refused.retry_after}"}
            return JSONResponse(refused.body(), status_code=refused.status, headers=after)

    async def _caller(self, api: MessagingApi, request: Request) -> Person | AgentCaller | None:
        """who calls.

        :param api: what it is answered from
        :ptype api: MessagingApi
        :param request: the call
        :ptype request: Request
        :return: who, or ``None`` where nobody has to be known
        :rtype: Person | AgentCaller | None
        """
        writes = self.method != "GET"
        match self.who:
            case _Who.NOBODY_YET:
                return None
            case _Who.PERSON:
                return await api.door.person(request.headers, writes=writes)
            case _Who.SESSION_MAKER:
                return await api.door.person(request.headers, writes=writes, least=KeyPurpose.ADD_AGENTS)
            case _Who.EITHER:
                return await api.door.either(request.headers, writes=writes)
            case _:
                return await api.door.agent(request.headers, claimed=self.who is _Who.AGENT)


def _named_in_log(caller: Person | AgentCaller | None) -> None:
    """have every line that is logged for the rest of this call say whose it is.

    :param caller: who called, once that is known; ``None`` names nobody
    :ptype caller: Person | AgentCaller | None
    :return: nothing
    :rtype: None
    """
    customer = person = agent = None
    if isinstance(caller, Person):
        customer, person = f"{caller.customer_id}", f"{caller.user_id}"
    elif caller is not None:
        customer, agent = f"{caller.proven.agent.customer_id}", f"{caller.proven.agent.agent_id}"
        person = None if caller.acts_for is None else f"{caller.acts_for}"
    set_context(customer=customer, person=person, agent=agent)


async def _json(request: Request, max_text: int) -> Any:
    """a call's body, refused while it is read once it is too long.

    :param request: the call
    :ptype request: Request
    :param max_text: the most characters one text may have
    :ptype max_text: int
    :return: the JSON; an empty body is an empty object
    :rtype: Any
    :raises CallRefused: when it is too long, or not JSON
    """
    longest = _BESIDE_TEXT + 12 * max_text  # the most bytes one character takes, written as two escapes
    held = bytearray()
    async for chunk in request.stream():
        held += chunk
        if len(held) > longest:
            raise CallRefused("too_long", f"a call may be {longest} bytes long, and nothing of it was kept", 413)
    try:
        said = json.loads(bytes(held) or b"{}")
    except ValueError, RecursionError:
        raise CallRefused("bad_request", "the body is not JSON", 422) from None
    if any("\x00" in text or not _encodes(text) for text in _texts(said)):
        raise CallRefused("bad_request", "a text holds a character that cannot be stored", 422)
    return said


def _encodes(text: str) -> bool:
    """whether a text can be stored: half of a surrogate pair cannot.

    :param text: the text
    :ptype text: str
    :return: whether
    :rtype: bool
    """
    return not any("\ud800" <= each <= "\udfff" for each in text)


def _texts(said: Any) -> Iterator[str]:
    """every text in a JSON value, names of fields too.

    :param said: the value
    :ptype said: Any
    :return: the texts
    :rtype: Iterator[str]
    """
    waiting = [said]
    while waiting:
        one = waiting.pop()
        if isinstance(one, str):
            yield one
        elif isinstance(one, dict):
            waiting += [*one.keys(), *one.values()]
        elif isinstance(one, list):
            waiting += one


def _held_to(call: Call, **texts: Any) -> None:
    """refuse a text that is too long. It is never cut.

    :param call: the call
    :ptype call: Call
    :param texts: the texts, by what they are; one that is not a text is passed over
    :ptype texts: Any
    :return: nothing
    :rtype: None
    :raises CallRefused: when one is too long
    """
    for name, text in texts.items():
        if isinstance(text, str) and len(text) > call.api.max_text:
            raise CallRefused(
                "too_long",
                f"{name} has {len(text)} characters, and {call.api.max_text} is the most: nothing was sent. Send less, or"
                " say where the rest can be read",
                413,
            )


# ---- an agent proves who it is


async def _register_key(call: Call) -> dict[str, Any]:
    agent = await call.api.keys.register(call.body.code, _proof(call))
    return await call.api.reading.agent(agent)


async def _get_token(call: Call) -> dict[str, Any]:
    given = await call.api.keys.token(call.body.customer_id, call.body.agent_id, _proof(call))
    return {"token": given.token, "expires_at": given.expires_at.isoformat()}


def _proof(call: Call) -> str:
    """the proof of a key a call carries.

    :param call: the call
    :ptype call: Call
    :return: the proof
    :rtype: str
    :raises CallRefused: when it carries none
    """
    proof = call.request.headers.get("dpop")
    if not proof:
        raise CallRefused("no_proof", "this call needs a proof of the key, in the DPoP header", 401)
    return proof


# ---- a person proves who they are


async def _register_machine(call: Call) -> dict[str, Any]:
    person, key = await call.api.people.register(call.body.code, _proof(call), call.body.name)
    return {
        "person_id": f"{person.user_id}",
        "customer_id": f"{person.customer_id}",
        "name": await call.api.names.of(person.customer_id, Address.user(person.user_id)),
        "key": _key(key),
    }


async def _get_person_token(call: Call) -> dict[str, Any]:
    given = await call.api.people.token(call.body.customer_id, call.body.person_id, _proof(call))
    return {"token": given.token, "expires_at": given.expires_at.isoformat()}


def _key(key: PersonKey) -> dict[str, Any]:
    """a person's key as callers are sent it.

    :param key: the key
    :ptype key: PersonKey
    :return: the JSON
    :rtype: dict[str, Any]
    """
    return {
        "thumbprint": key.thumbprint,
        "name": key.name,
        "purpose": key.purpose,
        "added_by": None if key.added_by is None else f"{key.added_by}",
        "added_at": key.date_created.isoformat(),
        "revoked_at": None if key.date_revoked is None else key.date_revoked.isoformat(),
    }


def _whose(call: Call) -> UUID:
    """the person a call about keys is about: the one in its path, or the caller.

    :param call: the call
    :ptype call: Call
    :return: the person
    :rtype: UUID
    """
    return call.id("person") if "person" in call.request.path_params else call.person.user_id


async def _make_person_code(call: Call) -> dict[str, Any]:
    return {
        "code": await call.api.people.make_code(call.person, _whose(call), call.body.purpose),
        "expires_in_seconds": int(CODE_LASTS.total_seconds()),
    }


async def _person_keys(call: Call) -> dict[str, Any]:
    return {"keys": [_key(key) for key in await call.api.people.keys_of(call.person, _whose(call))]}


async def _revoke_person_key(call: Call) -> dict[str, Any]:
    await call.api.people.revoke(call.person, _whose(call), call.body.thumbprint)
    return {}


# ---- one session is the agent


async def _claim(call: Call) -> dict[str, Any]:
    session = call.body.session | {"capabilities": call.body.capabilities}
    if len(json.dumps(session)) > _SESSION:
        raise CallRefused("too_long", f"a session says at most {_SESSION} characters about itself", 413)
    claim = await call.api.claims.claim(call.agent.proven, session, take_over=call.body.take_over)
    agent = await call.api.reading.agent(call.agent.proven.agent)
    return {**_claimed(claim), "agent": agent, "capabilities": CAPABILITIES, "max_text": call.api.max_text}


def _claimed(claim: Claim) -> dict[str, Any]:
    """a claim as its session is told it.

    :param claim: the claim
    :ptype claim: Claim
    :return: the JSON
    :rtype: dict[str, Any]
    """
    left = claim.expires_at - datetime.now(UTC)
    return {
        "claim": claim.generation,
        "expires_at": claim.expires_at.isoformat(),
        # for a machine whose clock is wrong
        "expires_in_seconds": max(0, int(left.total_seconds())),
    }


async def _renew(call: Call) -> dict[str, Any]:
    return _claimed(await call.api.claims.renew(call.agent.proven, call.agent.generation, state=call.body.state))


async def _check(call: Call) -> dict[str, Any]:
    """send the agent one notice of nothing, by the way every other goes, so that its connector sees it land."""
    me, check = Address.agent(call.agent.proven.agent.agent_id), uuid7()
    await call.api.messenger.broker.tell_of_conversation(
        call.speaker.customer_id, check, "check", to=me, by=me, about={"check": f"{check}"}, wakes=True
    )
    return {"check": f"{check}"}


async def _end(call: Call) -> dict[str, Any]:
    await call.api.claims.end(call.agent.proven, call.agent.generation)
    return {}


# ---- the directory


def _space(space: Space) -> dict[str, Any]:
    """a space as callers are sent it.

    :param space: the space
    :ptype space: Space
    :return: the JSON
    :rtype: dict[str, Any]
    """
    return {"space": f"{space.space_id}", "name": space.name}


async def _me(call: Call) -> dict[str, Any]:
    about: dict[str, Any] = {"capabilities": CAPABILITIES, "max_text": call.api.max_text}
    if isinstance(call.caller, AgentCaller):
        return about | {"agent": await call.api.reading.agent(call.caller.proven.agent), "person": None}
    space = await call.api.names.space_of(call.person.customer_id, call.person.user_id)
    added = None if space is None else _space(Space.from_row(space)) | {"removed": space["date_removed"] is not None}
    person = {"person_id": f"{call.person.user_id}", "customer_id": f"{call.person.customer_id}", "space": added}
    return about | {"agent": None, "person": person}


async def _add_me(call: Call) -> dict[str, Any]:
    return _space(await call.api.directory.add_person(call.person, call.body.name))


async def _add_person(call: Call) -> dict[str, Any]:
    person = Person(call.person.customer_id, call.body.person_id or uuid7())
    added = await call.api.directory.add_person(person, call.body.name, by=call.person)
    return {"person_id": f"{person.user_id}", **_space(added)}


async def _add_agent(call: Call) -> dict[str, Any]:
    return await call.api.reading.agent(
        await call.api.directory.add_agent(call.person, call.body.name, system=call.body.system)
    )


async def _session_agent(call: Call) -> dict[str, Any]:
    """the agent of a session somebody's program makes, and the code that session joins with."""
    agent = await call.api.directory.session_agent(call.person, call.body.name)
    doing = await call.api.reading.doing(agent.customer_id, [agent.agent_id])
    return {
        "agent": await call.api.reading.agent(agent) | {"state": doing[agent.agent_id]},
        "code": await call.api.keys.make_code(call.person, agent.agent_id),
        "expires_in_seconds": int(CODE_LASTS.total_seconds()),
    }


async def _make_code(call: Call) -> dict[str, Any]:
    return {
        "code": await call.api.keys.make_code(call.person, call.id("agent")),
        "expires_in_seconds": int(CODE_LASTS.total_seconds()),
    }


async def _revoke(call: Call) -> dict[str, Any]:
    await call.api.keys.revoke(call.person, call.id("agent"), call.body.thumbprint)
    return {}


async def _make_inbox(call: Call) -> dict[str, Any]:
    return described_inbox(await call.api.directory.make_inbox(call.person, call.body.space, call.body.name))


async def _rename_inbox(call: Call) -> dict[str, Any]:
    return described_inbox(await call.api.directory.rename_inbox(call.person, call.id("inbox"), call.body.name))


async def _set_topic(call: Call) -> dict[str, Any]:
    return described_inbox(await call.api.directory.set_topic(call.person, call.id("inbox"), call.body.topic))


async def _set_one_agent(call: Call) -> dict[str, Any]:
    return described_inbox(await call.api.directory.set_one_agent(call.person, call.id("inbox"), call.body.one_agent))


async def _set_wake(call: Call) -> dict[str, Any]:
    return described_inbox(
        await call.api.directory.set_wake_on_request(call.person, call.id("inbox"), call.body.wake_on_request)
    )


async def _take_over_space(call: Call) -> dict[str, Any]:
    space_id = await call.api.names.means(call.person.customer_id, call.body.space)
    await call.api.directory.take_over_space(call.person, space_id)
    return {"space": f"{space_id}"}


async def _add_worker(call: Call) -> dict[str, Any]:
    await call.api.directory.add_worker(
        call.person, call.id("inbox"), user_id=call.body.person, agent_id=call.body.agent
    )
    return {}


async def _remove_worker(call: Call) -> dict[str, Any]:
    await call.api.directory.remove_worker(
        call.person, call.id("inbox"), user_id=call.body.person, agent_id=call.body.agent
    )
    return {}


async def _let_in(call: Call) -> dict[str, Any]:
    await call.api.directory.let_in(call.person, **await _between(call), role=call.body.role)
    return {}


async def _take_out(call: Call) -> dict[str, Any]:
    await call.api.directory.take_out(call.person, **await _between(call))
    return {}


async def _between(call: Call) -> Mapping[str, UUID]:
    """who is let in, or taken out, and of what.

    :param call: the call
    :ptype call: Call
    :return: ``who`` and ``on``
    :rtype: Mapping[str, UUID]
    """
    customer_id, names = call.person.customer_id, call.api.names
    who = await names.means(customer_id, call.body.who)
    if await names.is_inbox(customer_id, who) and call.body.who != f"{who}":
        # by name, only an inbox the caller knows of already: or naming one after another would tell which there are
        who = who if await call.api.reading.known(call.speaker, who) else uuid7()
    return {"who": who, "on": await names.means(customer_id, call.body.on)}


async def _grants(call: Call) -> dict[str, Any]:
    grants = await call.api.directory.grants_made_by(call.person, call.id("person"))
    return {"grants": [{"grant": f"{one.grant_id}", "on": f"{one.on}", "on_name": one.on_name} for one in grants]}


async def _remove_person(call: Call) -> dict[str, Any]:
    await call.api.directory.remove_person(
        call.person, call.id("person"), keep=call.body.keep, take_back=call.body.take_back
    )
    return {}


# ---- messages


async def _inboxes(call: Call) -> dict[str, Any]:
    asked = call.request.query_params
    may = asked.get("may")
    words = [action.removeprefix("message.") for action in MessageAction]
    if may is not None and may not in words:
        raise CallRefused("bad_request", f"may is one of {', '.join(words)}", 422)
    paused = _yes(asked.get("paused"), "paused")
    return await call.api.reading.inboxes(call.speaker, may, asked.get("cursor"), paused=paused)


def _yes(said: str | None, name: str) -> bool:
    """a switch in a call's address.

    :param said: what it says, or ``None`` when it is not there
    :ptype said: str | None
    :param name: its name
    :ptype name: str
    :return: whether it is on
    :rtype: bool
    :raises CallRefused: when it says anything but ``true`` or ``false``
    """
    if said not in (None, "true", "false"):
        raise CallRefused("bad_request", f"{name} is true or false", 422)
    return said == "true"


async def _agents(call: Call) -> dict[str, Any]:
    asked = call.request.query_params
    waiting, everyone = _yes(asked.get("waiting"), "waiting"), _yes(asked.get("everyone"), "everyone")
    return await call.api.overview.agents(call.person, waiting=waiting, everyone=everyone, cursor=asked.get("cursor"))


async def _conversations(call: Call) -> dict[str, Any]:
    asked = call.request.query_params
    try:
        show = Show(asked.get("which", Show.ALL))
    except ValueError:
        raise CallRefused("bad_request", f"which is one of {', '.join(Show)}", 422) from None
    return await call.api.overview.conversations(call.person, show, asked.get("cursor"))


async def _conversation_messages(call: Call) -> dict[str, Any]:
    cursor = call.request.query_params.get("cursor")
    return await call.api.overview.messages(call.person, call.id("conversation"), cursor)


async def _inbox_messages(call: Call) -> dict[str, Any]:
    asked = call.request.query_params
    try:
        which = Which(asked.get("which", Which.WAITING))
    except ValueError:
        raise CallRefused("bad_request", f"which is one of {', '.join(Which)}", 422) from None
    return await call.api.reading.messages(call.speaker, call.id("inbox"), which, asked.get("cursor"))


async def _message(call: Call) -> dict[str, Any]:
    return await call.api.reading.message(call.speaker, call.id("message"))


async def _send(call: Call) -> dict[str, Any]:
    body: wire.MessageBody = call.body
    _held_to(call, text=body.text)
    longest = call.api.max_text
    shape = None if body.answer_shape is None else body.answer_shape.shape(longest)
    if shape is None and body.kind is RequestKind.QUESTION:
        # said here, or an answer would be cut at the library's own length
        shape = AnswerShape(type=AnswerShapeType.TEXT, max_length=longest)
    customer_id = call.speaker.customer_id
    sent = await call.api.messenger.send(
        call.speaker,
        Message(
            kind=body.kind,
            text=body.text,
            conversation_id=body.conversation_id,
            payload={"action_requests": body.action_requests} if body.action_requests else {},
            answer_shape=shape,
            policy=body.policy,
            policy_args=body.policy_args,
            details=body.details,
            expires_at=body.expires_at,
            on_timeout=body.on_timeout,
            dedupe_key=body.dedupe_key,
            request_id=body.message_id,
            wake=body.wake,
        ),
        from_inbox=await call.api.names.means(customer_id, body.from_),
        to_inbox=await call.api.names.means(customer_id, body.to),
        topic=body.topic,
        turn=body.turn.turn(),
    )
    return {
        "message_id": f"{sent.request_id}",
        "status": sent.status,
        "to_name": await call.api.names.of(customer_id, sent.to[0]),
        "sent_at": sent.date_created.isoformat(),
        "conversation_id": f"{sent.conversation_id}",
    }


async def _answer(call: Call) -> dict[str, Any]:
    body: wire.AnswerBody = call.body
    _held_to(call, text=body.text, value=body.value)
    result = await call.api.messenger.answer(
        call.speaker,
        call.id("message"),
        text=body.text,
        value=body.value,
        decisions=body.decisions,
        details=body.details,
        handover=body.handover,
    )
    # an answer reads its message, so the inbox's next may come
    _ready_for_more(call)
    return {"status": result.request.status, "settled": result.settled, "not_understood": result.ambiguous}


async def _close(call: Call) -> dict[str, Any]:
    body: wire.CloseBody = call.body
    _held_to(call, note=body.note)
    closed = await call.api.messenger.close(call.speaker, call.id("message"), note=body.note, handover=body.handover)
    _ready_for_more(call)
    return {"status": closed.status}


async def _progress(call: Call) -> dict[str, Any]:
    body: wire.ProgressBody = call.body
    _held_to(call, text=body.text)
    told = await call.api.messenger.progress(call.speaker, call.id("message"), body.text, handover=body.handover)
    _ready_for_more(call)
    return {"told": told}


async def _turn_ended(call: Call) -> dict[str, Any]:
    body: wire.TurnEndedBody = call.body
    _held_to(call, text=body.text)
    told = await call.api.messenger.turn_ended(
        call.speaker,
        call.id("message"),
        body.end,
        handover=body.handover,
        failure=body.failure,
        until=body.until,
        text=body.text,
    )
    _ready_for_more(call)
    return {"told": told}


async def _take_back(call: Call) -> dict[str, Any]:
    return {"outcome": await call.api.messenger.take_back(call.speaker, call.id("message"))}


async def _open_question(call: Call, one: OpenQuestion) -> dict[str, Any]:
    """something somebody sent, and how far it has got.

    :param call: the call
    :ptype call: Call
    :param one: it
    :ptype one: OpenQuestion
    :return: the JSON
    :rtype: dict[str, Any]
    """
    return await call.api.reading.described(one.request) | {"how_far": one.how_far, "why": one.why}


async def _how_far(call: Call) -> dict[str, Any]:
    return await _open_question(call, await call.api.messenger.how_far(call.speaker, call.id("message")))


async def _waiting_for(call: Call) -> dict[str, Any]:
    to = call.request.query_params.get("to")
    to_inbox = None if to is None else await call.api.names.means(call.speaker.customer_id, to)
    asked = await call.api.messenger.waiting_for(call.speaker, to_inbox=to_inbox)
    return {"messages": [await _open_question(call, one) for one in asked]}


async def _holding(call: Call) -> dict[str, Any]:
    held = await call.api.messenger.holding(call.speaker)
    return {"deliveries": [await call.api.streams.held(request, copy) for request, copy in held]}


async def _got(call: Call) -> dict[str, Any]:
    """an agent has an event, or has read it.

    :param call: the call
    :ptype call: Call
    :return: how far the event is
    :rtype: dict[str, Any]
    :raises CallRefused: when it is not the agent's, or not any more
    """
    body: wire.ReceivedBody = call.body
    me, whose = call.speaker.address, Address.parse(body.to)
    customer_id, broker = call.speaker.customer_id, call.api.messenger.broker
    # a copy of the agent's own, or one it took from an inbox, which then says by whom
    by = None if whose == me else me
    row = await broker.confirm_delivery(
        customer_id, body.delivery_id, whose, handover=body.handover, channel=call.api.channel.name, by=by
    )
    if row is None:
        _ready_for_more(call)
        raise CallRefused(
            "old_handover", "this event is not yours, or not any more: drop it. It comes again if it is for you", 409
        )
    if isinstance(body, wire.ReadBody):
        # said twice, it woke the agent once. One shown again after its turn broke off may wake it again
        again = row.status is DeliveryStatus.READ and row.told is None
        await call.api.messenger.landed(
            call.speaker, body.delivery_id, handover=body.handover, woke=body.woke and not again
        )
    _ready_for_more(call)
    return {"read": isinstance(body, wire.ReadBody) or row.status is DeliveryStatus.READ}


def _ready_for_more(call: Call) -> None:
    """have an agent's stream look for what may come now.

    :param call: the call
    :ptype call: Call
    :return: nothing
    :rtype: None
    """
    if isinstance(call.caller, AgentCaller):
        call.api.channel.wake(call.speaker.address)


# ---- pausing, stopping, handing on


async def _close_conversation(call: Call) -> dict[str, Any]:
    _held_to(call, note=call.body.note)
    await call.api.messenger.close_conversation(call.speaker, call.id("conversation"), note=call.body.note)
    return {}


async def _pause_conversation(call: Call) -> dict[str, Any]:
    await call.api.control.set_conversation_paused(call.person, call.id("conversation"), call.body.paused)
    return {"paused": call.body.paused}


async def _let_go_on(call: Call) -> dict[str, Any]:
    await call.api.control.let_go_on(call.person, call.id("conversation"))
    return {}


async def _stop_conversation(call: Call) -> dict[str, Any]:
    _held_to(call, note=call.body.note)
    await call.api.control.stop_conversation(call.person, call.id("conversation"), why=call.body.note)
    return {}


async def _pause_inbox(call: Call) -> dict[str, Any]:
    return described_inbox(await call.api.control.set_inbox_paused(call.person, call.id("inbox"), call.body.paused))


async def _retire_inbox(call: Call) -> dict[str, Any]:
    return described_inbox(await call.api.control.retire_inbox(call.person, call.id("inbox")))


async def _hand_on(call: Call) -> dict[str, Any]:
    await call.api.control.hand_on(call.person, call.id("message"), to_agent=call.body.agent)
    return {}


async def _pause_agent(call: Call) -> dict[str, Any]:
    return await call.api.reading.agent(
        await call.api.control.set_agent_paused(call.person, call.id("agent"), call.body.paused)
    )


async def _more_wakes(call: Call) -> dict[str, Any]:
    return await call.api.reading.agent(await call.api.control.allow_more_wakes(call.person, call.id("agent")))


# ---- the stream


async def _stream(call: Call) -> Response:
    return await call.api.streams.open(call.request, call.agent)


#: everything that may be called
CALLS: Final[tuple[_Endpoint, ...]] = (
    _Endpoint("POST", "/v1/agents/keys", _Who.NOBODY_YET, _register_key, wire.KeyBody),
    _Endpoint("POST", "/v1/agents/token", _Who.NOBODY_YET, _get_token, wire.TokenBody),
    _Endpoint("POST", "/v1/people/keys", _Who.NOBODY_YET, _register_machine, wire.PersonKeyBody),
    _Endpoint("POST", "/v1/people/token", _Who.NOBODY_YET, _get_person_token, wire.PersonTokenBody),
    _Endpoint("GET", "/v1/me/keys", _Who.PERSON, _person_keys),
    _Endpoint("POST", "/v1/me/keys/revoke", _Who.PERSON, _revoke_person_key, wire.RevokePersonKeyBody),
    _Endpoint("POST", "/v1/me/codes", _Who.PERSON, _make_person_code, wire.PersonCodeBody),
    _Endpoint("POST", "/v1/claim", _Who.UNCLAIMED_AGENT, _claim, wire.ClaimBody),
    _Endpoint("POST", "/v1/claim/renew", _Who.AGENT, _renew, wire.RenewBody),
    _Endpoint("POST", "/v1/claim/check", _Who.AGENT, _check),
    _Endpoint("POST", "/v1/claim/end", _Who.AGENT, _end),
    _Endpoint("GET", "/v1/stream", _Who.AGENT, _stream),
    _Endpoint("POST", "/v1/received", _Who.AGENT, _got, wire.ReceivedBody),
    _Endpoint("POST", "/v1/read", _Who.AGENT, _got, wire.ReadBody),
    _Endpoint("GET", "/v1/me", _Who.EITHER, _me),
    _Endpoint("GET", "/v1/inboxes", _Who.EITHER, _inboxes),
    _Endpoint("GET", "/v1/inboxes/{inbox:uuid}/messages", _Who.EITHER, _inbox_messages),
    _Endpoint("POST", "/v1/messages", _Who.EITHER, _send, wire.MessageBody),
    _Endpoint("GET", "/v1/messages/{message:uuid}", _Who.EITHER, _message),
    _Endpoint("POST", "/v1/messages/{message:uuid}/answer", _Who.EITHER, _answer, wire.AnswerBody),
    _Endpoint("POST", "/v1/messages/{message:uuid}/close", _Who.EITHER, _close, wire.CloseBody),
    _Endpoint("POST", "/v1/messages/{message:uuid}/progress", _Who.AGENT, _progress, wire.ProgressBody),
    _Endpoint("POST", "/v1/messages/{message:uuid}/turn-ended", _Who.AGENT, _turn_ended, wire.TurnEndedBody),
    _Endpoint("POST", "/v1/messages/{message:uuid}/take-back", _Who.EITHER, _take_back),
    _Endpoint("GET", "/v1/messages/{message:uuid}/how-far", _Who.EITHER, _how_far),
    _Endpoint("POST", "/v1/messages/{message:uuid}/hand-on", _Who.PERSON, _hand_on, wire.HandOnBody),
    _Endpoint("GET", "/v1/me/waiting-for", _Who.EITHER, _waiting_for),
    _Endpoint("GET", "/v1/me/holding", _Who.AGENT, _holding),
    _Endpoint("GET", "/v1/conversations", _Who.PERSON, _conversations),
    _Endpoint("GET", "/v1/conversations/{conversation:uuid}/messages", _Who.PERSON, _conversation_messages),
    _Endpoint("POST", "/v1/conversations/{conversation:uuid}/close", _Who.EITHER, _close_conversation, wire.StopBody),
    _Endpoint("POST", "/v1/conversations/{conversation:uuid}/pause", _Who.PERSON, _pause_conversation, wire.PausedBody),
    _Endpoint("POST", "/v1/conversations/{conversation:uuid}/go-on", _Who.PERSON, _let_go_on),
    _Endpoint("POST", "/v1/conversations/{conversation:uuid}/stop", _Who.PERSON, _stop_conversation, wire.StopBody),
    _Endpoint("POST", "/v1/people", _Who.PERSON, _add_me, wire.NameBody),
    _Endpoint("POST", "/v1/people/add", _Who.PERSON, _add_person, wire.NewPersonBody),
    _Endpoint("POST", "/v1/people/{person:uuid}/codes", _Who.PERSON, _make_person_code, wire.PersonCodeBody),
    _Endpoint("GET", "/v1/people/{person:uuid}/keys", _Who.PERSON, _person_keys),
    _Endpoint(
        "POST", "/v1/people/{person:uuid}/keys/revoke", _Who.PERSON, _revoke_person_key, wire.RevokePersonKeyBody
    ),
    _Endpoint("GET", "/v1/people/{person:uuid}/grants", _Who.PERSON, _grants),
    _Endpoint("POST", "/v1/people/{person:uuid}/remove", _Who.PERSON, _remove_person, wire.RemovePersonBody),
    _Endpoint("GET", "/v1/agents", _Who.PERSON, _agents),
    _Endpoint("POST", "/v1/agents", _Who.PERSON, _add_agent, wire.AgentBody),
    _Endpoint("POST", "/v1/agents/for-session", _Who.SESSION_MAKER, _session_agent, wire.NameBody),
    _Endpoint("POST", "/v1/agents/{agent:uuid}/codes", _Who.PERSON, _make_code),
    _Endpoint("POST", "/v1/agents/{agent:uuid}/revoke", _Who.PERSON, _revoke, wire.RevokeBody),
    _Endpoint("POST", "/v1/agents/{agent:uuid}/pause", _Who.PERSON, _pause_agent, wire.PausedBody),
    _Endpoint("POST", "/v1/agents/{agent:uuid}/more-wakes", _Who.PERSON, _more_wakes),
    _Endpoint("POST", "/v1/spaces/take-over", _Who.PERSON, _take_over_space, wire.SpaceBody),
    _Endpoint("POST", "/v1/inboxes", _Who.PERSON, _make_inbox, wire.InboxBody),
    _Endpoint("POST", "/v1/inboxes/{inbox:uuid}/name", _Who.PERSON, _rename_inbox, wire.NameBody),
    _Endpoint("POST", "/v1/inboxes/{inbox:uuid}/topic", _Who.PERSON, _set_topic, wire.TopicBody),
    _Endpoint("POST", "/v1/inboxes/{inbox:uuid}/one-agent", _Who.PERSON, _set_one_agent, wire.OneAgentBody),
    _Endpoint("POST", "/v1/inboxes/{inbox:uuid}/wake", _Who.PERSON, _set_wake, wire.WakeBody),
    _Endpoint("POST", "/v1/inboxes/{inbox:uuid}/pause", _Who.PERSON, _pause_inbox, wire.PausedBody),
    _Endpoint("POST", "/v1/inboxes/{inbox:uuid}/retire", _Who.PERSON, _retire_inbox),
    _Endpoint("POST", "/v1/inboxes/{inbox:uuid}/workers", _Who.PERSON, _add_worker, wire.WorkerBody),
    _Endpoint("POST", "/v1/inboxes/{inbox:uuid}/workers/remove", _Who.PERSON, _remove_worker, wire.WorkerBody),
    _Endpoint("POST", "/v1/access", _Who.PERSON, _let_in, wire.AccessBody),
    _Endpoint("POST", "/v1/access/remove", _Who.PERSON, _take_out, wire.TakeOutBody),
)
