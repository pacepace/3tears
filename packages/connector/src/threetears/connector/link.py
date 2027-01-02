"""the agent's one connection to its service: the claim, the stream, and telling it what arrived, what was read and how turns ended.

**A refusal that will not change is not tried for ever.** When the key is refused, or another session took over, it stops and says
so to the agent and its person. Anything else is tried again, with longer and longer waits.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Callable, Mapping
from enum import StrEnum
from typing import Any, Final

import httpx

from threetears.interfaces.event_stream import sse_events
from threetears.observe import cancel_and_wait, contain, get_logger

from threetears.connector.places import AgentRecord, ConnectorError
from threetears.connector.service import NotReached, Refused, Service, said_in
from threetears.connector.session import Session

__all__ = ["CAPABILITIES", "Link", "LinkState"]

log = get_logger(__name__)

#: what this connector can do, as it tells the service
CAPABILITIES: Final[tuple[str, ...]] = ("confirms", "reads", "turns", "progress", "holding")

#: how often it looks whether an agent that another session is has become free, in seconds
_ELSEWHERE: Final[float] = 15

#: the longest wait before it connects again, in seconds
_LONGEST: Final[float] = 30

#: until the service says how long its stream may be silent, in seconds
_SILENCE: Final[float] = 45

#: refusals that mean the key is no good any more
_KEY: Final[frozenset[str]] = frozenset({"bad_key", "bad_code"})


class LinkState(StrEnum):
    """how the connection is.

    :cvar CONNECTING: not there yet
    :cvar CONNECTED: this session is the agent
    :cvar OFFLINE: the service cannot be reached; it is tried again
    :cvar ELSEWHERE: another session is the agent; this one follows when that ends
    :cvar LOST: another session took over. It stays so until somebody says otherwise
    :cvar KEY_REFUSED: the key was revoked
    :cvar NOT_ASKED: nobody sits at this session, so it is not the agent
    """

    CONNECTING = "connecting"
    CONNECTED = "connected"
    OFFLINE = "offline"
    ELSEWHERE = "elsewhere"
    LOST = "lost"
    KEY_REFUSED = "key_refused"
    NOT_ASKED = "not_asked"


class Link:
    """the connection. See the module."""

    def __init__(
        self,
        agent: AgentRecord,
        service: Service,
        session: Session,
        *,
        facts: Callable[[], Mapping[str, Any]] = dict,
        keep: Callable[[AgentRecord], None] = lambda _agent: None,
    ) -> None:
        """connect an agent.

        :param agent: the agent
        :ptype agent: AgentRecord
        :param service: its service, called with its key
        :ptype service: Service
        :param session: what gets its messages
        :ptype session: Session
        :param facts: what is said about the session, for people to read
        :ptype facts: Callable[[], Mapping[str, Any]]
        :param keep: keeps what the service says of the agent, as its name may have changed
        :ptype keep: Callable[[AgentRecord], None]
        """
        self.agent = agent
        self.service = service
        self.session = session
        self.state = LinkState.CONNECTING
        self.why = ""
        self.max_text = 32_000
        self.capabilities: frozenset[str] = frozenset()
        self._facts = facts
        self._keep = keep
        self._take_over = False
        self._again = asyncio.Event()
        self._outgoing = asyncio.Event()
        self._claim_ends = 0.0
        self._silence = _SILENCE

    # ---- staying connected

    async def run(self) -> None:
        """be the agent for as long as this session may.

        :return: when it may not, and will not by itself
        :rtype: None
        """
        teller = asyncio.create_task(self._tell_all())
        wait = 1.0
        try:
            while True:
                try:
                    if self.service.claim is None:
                        await self._claim()
                    await self._hold()
                    wait = 1.0
                except Refused as refused:
                    if refused.code in _KEY:
                        self._stop(LinkState.KEY_REFUSED, refused.words)
                        await self._told_to_go_on()
                    elif refused.code == "claimed":
                        self._stop(LinkState.ELSEWHERE, refused.words)
                        await self._told_to_go_on(_ELSEWHERE)
                    elif refused.code in ("claim_lost", "claim_needed"):
                        await self._after_claim()
                    elif refused.code == "bad_token":  # the stream ends with its token. The next begins with another
                        await asyncio.sleep(0.2)
                    else:
                        wait = await self._pause(refused.words, max(wait, refused.after))
                except (NotReached, httpx.HTTPError, OSError) as exc:
                    wait = await self._pause(type(exc).__name__, wait)
        finally:
            await cancel_and_wait(teller)

    async def _pause(self, why: str, wait: float) -> float:
        """wait before the next try.

        :param why: why it is needed
        :ptype why: str
        :param wait: how long, in seconds
        :ptype wait: float
        :return: how long to wait after the next failure
        :rtype: float
        """
        if self.state is not LinkState.OFFLINE and wait > 1:  # a stream that closes as it should is no outage
            self.state, self.why = LinkState.OFFLINE, why
        log.info("the service is not reached; trying again", extra={"extra_data": {"why": why, "seconds": wait}})
        await self._told_to_go_on(wait * random.uniform(0.7, 1.0))  # noqa: S311 -- so that not all come back at once
        return min(wait * 2, _LONGEST)

    async def _told_to_go_on(self, seconds: float | None = None) -> None:
        """wait until somebody asks to connect, or for some time.

        :param seconds: how long; ``None`` for as long as it takes
        :ptype seconds: float | None
        :return: nothing
        :rtype: None
        """
        try:
            async with asyncio.timeout(seconds):
                await self._again.wait()
        except TimeoutError:
            return  # NOSILENT: the time is what was waited for
        finally:
            self._again.clear()

    def _stop(self, state: LinkState, why: str) -> None:
        """this session is not the agent: say so, once.

        :param state: what it is now
        :ptype state: LinkState
        :param why: why
        :ptype why: str
        :return: nothing
        :rtype: None
        """
        self.service.claim = None
        self.session.speaks = self.session.spool.held = False
        if state is self.state:
            return
        self.state, self.why = state, why
        log.warning("this session is not the agent", extra={"extra_data": {"state": state.value}})
        self.session.note(f"Messages: {self.sentence()}")

    async def _after_claim(self) -> None:
        """the claim does not stand any more: it ran out while this machine slept, or another session took over.

        :return: nothing
        :rtype: None
        :raises Refused: as claiming is
        """
        self.service.claim = None
        try:
            await self._claim()
        except Refused as refused:
            if refused.code != "claimed":
                raise
            self._stop(LinkState.LOST, "another session took over")
            await self._told_to_go_on()

    async def _claim(self) -> None:
        """be the agent from now on.

        :return: nothing
        :rtype: None
        :raises Refused: ``claimed`` when another session is
        """
        take_over, self._take_over = self._take_over, False
        said = {"take_over": take_over, "session": dict(self._facts()), "capabilities": CAPABILITIES}
        given = await self.service.call("POST", "/v1/claim", said)
        self.service.claim = int(given["claim"])
        self._claimed(given)
        self.max_text = int(given.get("max_text") or self.max_text)
        self.capabilities = frozenset(given.get("capabilities") or ())
        self.agent = AgentRecord.of(self.agent.url, given["agent"])
        self._keep(self.agent)
        self.session.name, self.session.owner = self.agent.name, self.agent.owner
        if self.state in (LinkState.ELSEWHERE, LinkState.LOST, LinkState.KEY_REFUSED):
            self.session.note(f"Messages: this session is {self.agent.name} now")
        self.state, self.why = LinkState.CONNECTED, ""
        self.session.takes_up()
        await self._agree()
        self.session.speaks = True
        self.session.changed()
        self._outgoing.set()

    async def _agree(self) -> None:
        """learn what is open. What cannot be learned now is learned with the next claim, and the stream brings what is new.

        :return: nothing
        :rtype: None
        """
        try:
            holding = await self.service.call("GET", "/v1/me/holding")
            waiting = await self.service.call("GET", "/v1/me/waiting-for")
        except (Refused, NotReached) as exc:
            log.warning("what is open could not be read", extra={"extra_data": {"why": f"{exc}"}})
            return
        self.session.agrees(holding["deliveries"], waiting["messages"])

    def _claimed(self, given: Mapping[str, Any]) -> None:
        """note how long the claim stands. By this machine's clock, as it may be set otherwise than the service's.

        :param given: what the service said
        :ptype given: Mapping[str, Any]
        :return: nothing
        :rtype: None
        """
        self._claim_ends = time.monotonic() + float(given.get("expires_in_seconds") or 90)

    async def _hold(self) -> None:
        """stay connected until the stream or the claim ends.

        :return: nothing: it ends with what ended it
        :rtype: None
        :raises Refused: when the service ended it
        :raises NotReached: when the connection broke
        """
        tasks = [asyncio.create_task(self._follow()), asyncio.create_task(self._renew())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                await cancel_and_wait(task)

    async def _renew(self) -> None:
        """renew the claim three times in each of its periods.

        :return: nothing: it runs until the claim is lost
        :rtype: None
        :raises Refused: ``claim_lost``
        """
        while True:
            left = self._claim_ends - time.monotonic()
            await asyncio.sleep(max(1.0, min(25.0, left / 3)))
            try:
                self._claimed(await self.service.call("POST", "/v1/claim/renew", {"state": self.session.state}))
            except NotReached:
                if time.monotonic() > self._claim_ends:
                    # somebody else may be the agent by now, so nothing more is shown until this is known
                    self.session.speaks = False
                    self.service.claim = None
                    raise
            except Refused as refused:
                if not refused.try_again:
                    raise

    async def _follow(self) -> None:
        """take what the stream brings.

        :return: nothing: it runs until the stream ends
        :rtype: None
        :raises Refused: when the service closed it and said why
        :raises NotReached: when it just ended
        """
        headers = await self.service.headers(fresh=True)
        async with self.service.stream(headers, self._silence) as answer:
            if answer.status_code != 200:
                said_in(answer.status_code, await answer.aread())
            async for event, data in sse_events(answer.aiter_lines()):
                if not event:
                    continue
                try:
                    body = json.loads(data)
                except ValueError:
                    log.warning("an event was not JSON", extra={"extra_data": {"event": event}})
                    continue
                if event == "closed":
                    raise Refused.of(body)
                if event == "hello":
                    self._hello(body)
                elif event in ("delivery", "notice"):
                    await self._take(body)
        raise NotReached("the stream ended")

    def _hello(self, body: Mapping[str, Any]) -> None:
        """note how long a stream may be silent. It is for the next one: this one's is set.

        :param body: the stream's first event
        :ptype body: Mapping[str, Any]
        :return: nothing
        :rtype: None
        """
        if most := body.get("silent_for_at_most_seconds"):
            self._silence = max(10.0, 3.0 * float(most))

    async def _take(self, body: Mapping[str, Any]) -> None:
        """keep an event, and then say that it is here.

        :param body: the event
        :ptype body: Mapping[str, Any]
        :return: nothing
        :rtype: None
        """
        self.session.arrived(body)
        await asyncio.to_thread(self.session.spool.sync)  # before it is said that it is here
        self._outgoing.set()  # one that nobody has to be shown was read at once
        if body.get("handover") is None:
            return
        about = {name: body.get(name) for name in ("delivery_id", "handover", "to")}
        try:
            await self.service.call("POST", "/v1/received", about)
        except Refused as refused:
            if refused.code == "old_handover":
                for item in list(self.session.spool.items.values()):
                    if item.of() == about:
                        self.session.dropped(item.id)
            else:
                log.info("an event could not be confirmed", extra={"extra_data": {"code": refused.code}})

    # ---- telling the service

    def tell_soon(self) -> None:
        """there is something to tell the service.

        :return: nothing
        :rtype: None
        """
        if self.session.spool.outgoing:
            self._outgoing.set()

    async def _tell_all(self) -> None:
        """make the calls that wait, in order, each until it is taken or refused.

        :return: nothing: it runs until it is cancelled
        :rtype: None
        """
        spool = self.session.spool
        while True:
            await self._outgoing.wait()
            self._outgoing.clear()
            while spool.outgoing and self.state is LinkState.CONNECTED:
                one = spool.outgoing[0]
                try:
                    await self.service.call("POST", one.path, one.body)
                except NotReached:
                    await asyncio.sleep(2)
                    continue
                except Refused as refused:
                    if refused.try_again:
                        await asyncio.sleep(min(refused.after, _LONGEST))
                        continue
                    if refused.code in ("claim_lost", "claim_needed", "bad_key"):
                        break  # the connection finds this out too, and says so
                    if refused.code == "old_handover" and one.path == "/v1/read":
                        self.session.dropped(one.item)
                    elif one.what:
                        self.session.tell("not_sent", text=one.what, why=refused.words)
                    log.info("the service did not take a call", extra={"extra_data": {"code": refused.code}})
                except Exception as exc:  # noqa: BLE001 -- recorded; one call must not keep the rest from going
                    contain(exc, log=log, what="a call to the service failed and is not made again")
                spool.told(one)
                spool.save()

    # ---- what people ask of it

    def connect(self, *, take_over: bool) -> None:
        """try now.

        :param take_over: whether to end another session's claim
        :ptype take_over: bool
        :return: nothing
        :rtype: None
        """
        self._take_over = take_over
        self._again.set()

    async def end(self) -> None:
        """this session is over: let another be the agent at once.

        :return: nothing
        :rtype: None
        """
        if self.service.claim is not None:
            try:
                async with asyncio.timeout(3):
                    await self.service.call("POST", "/v1/claim/end", {})
            except Refused, NotReached, TimeoutError:
                log.info("the claim could not be ended; it runs out by itself")

    def sentence(self) -> str:
        """how the connection is, for the agent and for people.

        :return: one sentence
        :rtype: str
        """
        name = self.agent.name
        return {
            LinkState.CONNECTING: f"connecting as {name}",
            LinkState.CONNECTED: f"connected as {name}",
            LinkState.OFFLINE: f"the service cannot be reached ({self.why}). It is tried again by itself",
            LinkState.ELSEWHERE: f"another session is {name} now, so this one gets no messages. It follows when that one ends",
            LinkState.LOST: f"another session took over as {name}, so this one gets no messages any more. The connect tool"
            " takes it back",
            LinkState.KEY_REFUSED: f"the key of {name} is refused, so there are no messages. Its person has to make a new code"
            " and run `3tears-connector join` again",
            LinkState.NOT_ASKED: f"nobody sits at this session, so it is not {name} and gets no messages",
        }[self.state]

    def check_speaks(self) -> None:
        """refuse an act of a session that is not the agent.

        :return: nothing
        :rtype: None
        :raises ConnectorError: when it is not
        """
        if self.state not in (LinkState.CONNECTED, LinkState.OFFLINE, LinkState.CONNECTING):
            raise ConnectorError(f"Nothing was done: {self.sentence()}.")
