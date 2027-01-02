"""an agent's stream: the messages of every inbox it works, and what happens to what it asked, as they come.

The stream is sent as server-sent events:

- ``hello`` once, when it opens: who the agent is, and what this service can do.
- ``delivery`` a message, a question or an approval, and ``notice`` what became of one the agent sent. Both are sent again until
  the agent says that it has them, so **one that does not say it confirms is refused**.
- ``closed`` last, with the refusal that ended it and whether to connect again.
- a comment when there was nothing for a while, so that a dead connection is noticed.

**Who may have it is asked the whole time.** The stream closes when the agent's key is revoked, its token runs out or another
session takes over, and when nobody can tell. It closes when the pod stops, without waiting for the agent to go.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import aclosing
from typing import Any, Final
from uuid import UUID

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from threetears.conversations.requests import (
    Address,
    ConversationRequest,
    Delivery,
    DeliverySender,
    StreamChannel,
    delivery_body,
)
from threetears.observe import cancel_and_wait, contain, get_logger

from threetears.messaging.agent_keys import AgentKeys
from threetears.messaging.claims import AgentClaims
from threetears.messaging.identity import until_refused
from threetears.messaging.service.door import AgentCaller
from threetears.messaging.service.names import Names
from threetears.messaging.service.refusals import CallRefused, refusal_of

__all__ = ["AgentStreams", "hidden"]

log = get_logger(__name__)

#: the header a receiver says in that it confirms what it gets
_CONFIRM_HEADER: Final[str] = "x-confirm-receipt"

#: how long a closing stream tries to say why: a receiver that reads nothing must not hold up a stopping pod
_LAST_WORDS: Final[float] = 1.0

_HEADERS: Final[dict[str, str]] = {
    "content-type": "text/event-stream",
    "cache-control": "no-cache",
    "x-accel-buffering": "no",
}


class AgentStreams:
    """opens agents' streams on one pod, and closes them all when it stops."""

    def __init__(
        self,
        channel: StreamChannel,
        sender: DeliverySender,
        keys: AgentKeys,
        claims: AgentClaims,
        names: Names,
        hello: Callable[[AgentCaller], Awaitable[dict[str, Any]]],
    ) -> None:
        """serve streams from these.

        :param channel: where the pod's deliveries go
        :ptype channel: StreamChannel
        :param sender: what hands them over
        :ptype sender: DeliverySender
        :param keys: whether an agent's key still stands
        :ptype keys: AgentKeys
        :param claims: whether its claim still stands
        :ptype claims: AgentClaims
        :param names: readable names
        :ptype names: Names
        :param hello: what an agent is told first
        :ptype hello: Callable[[AgentCaller], Awaitable[dict[str, Any]]]
        """
        self._channel = channel
        self._sender = sender
        self._keys = keys
        self._claims = claims
        self._names = names
        self._hello = hello
        self._stopping = asyncio.Event()

    def stop(self) -> None:
        """close every stream, and open no other.

        :return: nothing
        :rtype: None
        """
        self._stopping.set()

    @property
    def stopping(self) -> bool:
        """whether the pod is stopping.

        :return: whether
        :rtype: bool
        """
        return self._stopping.is_set()

    async def open(self, request: Request, caller: AgentCaller) -> Response:
        """an agent's stream.

        :param request: the call
        :ptype request: Request
        :param caller: the agent, its token and claim checked
        :ptype caller: AgentCaller
        :return: the stream
        :rtype: Response
        :raises CallRefused: for a receiver that does not say it confirms, and while the pod stops
        """
        if request.headers.get(_CONFIRM_HEADER, "").strip().lower() != "yes":
            raise CallRefused(
                "must_confirm",
                "a stream is only for a receiver that says when it has each event: send X-Confirm-Receipt: yes",
                422,
            )
        if self.stopping:
            raise _stopping()
        return _Stream(self, caller, await self._hello(caller))

    async def serve(self, caller: AgentCaller, hello: dict[str, Any], receive: Receive, send: Send) -> None:
        """send an agent its events until its stream is over.

        :param caller: the agent
        :ptype caller: AgentCaller
        :param hello: what it is told first
        :ptype hello: dict[str, Any]
        :param receive: what comes from its connection
        :ptype receive: Receive
        :param send: what goes to it
        :ptype send: Send
        :return: nothing
        :rtype: None
        """
        address = Address.agent(caller.proven.agent.agent_id)
        about = {"extra_data": {"agent_id": f"{caller.proven.agent.agent_id}", "claim": caller.generation}}
        headers = [(name.encode(), value.encode()) for name, value in _HEADERS.items()]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await _say(send, "hello", hello)
        log.info("an agent's stream opened", extra=about)
        ends: list[Coroutine[Any, Any, CallRefused | None]] = [
            self._pump(caller, address, send),
            _when_refused(lambda: self._keys.still_proven(caller.proven)),
            _when_refused(lambda: self._claims.check(caller.proven, caller.generation)),
            self._when_stopping(),
            _when_gone(receive),
        ]
        running = [asyncio.create_task(end) for end in ends]
        why: CallRefused | None = None
        try:
            done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            why = next((reason for reason in map(_outcome, done) if reason is not None), None)
        finally:
            for task in running:
                await cancel_and_wait(task)
            closed = {**about["extra_data"], "why": None if why is None else why.code}
            log.info("an agent's stream closed", extra={"extra_data": closed})
        if why is not None:
            try:
                async with asyncio.timeout(_LAST_WORDS):
                    await _say(send, "closed", why.body())
                    await send({"type": "http.response.body", "body": b""})
            except TimeoutError, OSError:
                # NOSILENT: the receiver is gone or reads nothing, so nobody is there to be told
                return

    async def _pump(self, caller: AgentCaller, address: Address, send: Send) -> None:
        """send each event as it comes.

        :param caller: the agent
        :ptype caller: AgentCaller
        :param address: its address
        :ptype address: Address
        :param send: what goes to it
        :ptype send: Send
        :return: nothing: it runs until it is cancelled
        :rtype: None
        """
        customer_id = caller.proven.agent.customer_id
        following = self._channel.follow(
            address, look=lambda: self._sender.sweep(recipient=address), confirms=True, customer_id=customer_id
        )
        async with aclosing(following):
            async for body in following:
                if body is None:
                    await send({"type": "http.response.body", "body": b": still here\n\n", "more_body": True})
                else:
                    await _say(send, str(body.get("type", "delivery")), await self._readable(customer_id, body))

    async def held(self, request: ConversationRequest, copy: Delivery) -> dict[str, Any]:
        """something an agent was given before, as its ``delivery`` said it, for an agent that lost it.

        :param request: what was sent
        :ptype request: ConversationRequest
        :param copy: the agent's copy
        :ptype copy: Delivery
        :return: the event's JSON
        :rtype: dict[str, Any]
        """
        given = {"delivery_id": f"{request.request_id}", "handover": copy.handover}
        return await self._readable(request.customer_id, delivery_body(request, copy) | given)

    async def _readable(self, customer_id: UUID, body: dict[str, Any]) -> dict[str, Any]:
        """an event with the name of each address in it.

        An event whose names cannot be read goes without them: it is the message that matters.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param body: the event
        :ptype body: dict[str, Any]
        :return: the event
        :rtype: dict[str, Any]
        """
        # the same word for a message here as in every call
        named: dict[str, Any] = {"message_id": body.get("request_id")}
        try:
            for field in ("from", "to", "by", "inbox", "from_inbox"):
                address = body.get(field)
                if address is not None:
                    named[f"{field}_name"] = await self._names.of(customer_id, Address.parse(address))
        except Exception as exc:  # noqa: BLE001 -- recorded; a message is not held back for a name
            contain(hidden(exc), log=log, what="an event went without its names")
        return {**body, **named}

    async def _when_stopping(self) -> CallRefused:
        """wait until the pod stops.

        :return: what its agents are told
        :rtype: CallRefused
        """
        await self._stopping.wait()
        return _stopping()


class _Stream(Response):
    """one agent's stream, as the web framework sends it."""

    def __init__(self, streams: AgentStreams, caller: AgentCaller, hello: dict[str, Any]) -> None:
        """a stream to be sent.

        :param streams: what sends it
        :ptype streams: AgentStreams
        :param caller: the agent
        :ptype caller: AgentCaller
        :param hello: what it is told first
        :ptype hello: dict[str, Any]
        """
        super().__init__()
        self._streams = streams
        self._caller = caller
        self._hello = hello

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """send it.

        :param scope: the call
        :ptype scope: Scope
        :param receive: what comes from the connection
        :ptype receive: Receive
        :param send: what goes to it
        :ptype send: Send
        :return: nothing
        :rtype: None
        """
        await self._streams.serve(self._caller, self._hello, receive, send)


class _Unexpected(Exception):
    """a failure nobody expected, by its kind alone: its own words may quote a row, and a row holds a message."""


def hidden(exc: Exception) -> Exception:
    """a failure as it may be logged: what kind it was and where, never what it said.

    :param exc: the failure
    :ptype exc: Exception
    :return: what to log
    :rtype: Exception
    """
    return _Unexpected(type(exc).__name__).with_traceback(exc.__traceback__)


def _stopping() -> CallRefused:
    """what an agent is told by a pod that stops.

    :return: the refusal
    :rtype: CallRefused
    """
    return CallRefused("stopping", "this server is stopping: connect again", 503, retry_after=1)


async def _say(send: Send, event: str, body: dict[str, Any]) -> None:
    """send one event.

    :param send: what goes to the connection
    :ptype send: Send
    :param event: its name
    :ptype event: str
    :param body: its JSON, which holds no line break
    :ptype body: dict[str, Any]
    :return: nothing
    :rtype: None
    """
    data = json.dumps(body, ensure_ascii=False, default=str)
    await send({"type": "http.response.body", "body": f"event: {event}\ndata: {data}\n\n".encode(), "more_body": True})


async def _when_refused(check: Callable[[], Awaitable[object]]) -> CallRefused | None:
    """wait until an agent may no longer have its stream.

    :param check: what refuses it
    :ptype check: Callable[[], Awaitable[object]]
    :return: why
    :rtype: CallRefused | None
    """
    return refusal_of(await until_refused(check))


async def _when_gone(receive: Receive) -> None:
    """wait until the receiver goes away.

    :param receive: what comes from its connection
    :ptype receive: Receive
    :return: nothing
    :rtype: None
    """
    while (await receive())["type"] != "http.disconnect":
        pass


def _outcome(task: asyncio.Task[CallRefused | None]) -> CallRefused | None:
    """why a stream ends, when this is what ended it.

    :param task: what ended
    :ptype task: asyncio.Task[CallRefused | None]
    :return: what the receiver is told; ``None`` when it went away itself
    :rtype: CallRefused | None
    """
    exc = task.exception()
    if exc is None:
        return task.result()
    if not isinstance(exc, Exception):
        raise exc
    # nobody can vouch for it any more, so it is over, and the agent connects again
    contain(hidden(exc), log=log, what="an agent's stream ended on a failure; it connects again")
    return CallRefused("try_again", "the stream could not go on: connect again", 503, retry_after=1)
