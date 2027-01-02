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

from threetears.connector.lasting import Lasting
from threetears.connector.places import AgentRecord, ConnectorError
from threetears.connector.service import NotReached, Refused, Service, said_in
from threetears.connector.session import Session
from threetears.connector.spool import NotKept, Outgoing

__all__ = ["CAPABILITIES", "Link", "LinkState"]

log = get_logger(__name__)

#: what this connector can do, as it tells the service
CAPABILITIES: Final[tuple[str, ...]] = ("confirms", "reads", "turns", "progress", "holding")

#: how often it looks whether an agent that another session is has become free, in seconds
_ELSEWHERE: Final[float] = 15

#: the task that tells the service, for people
_TELLS: Final[str] = "telling the service what was read and answered"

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
    :cvar NOT_KEPT: this machine cannot write or read the agent's file, so messages are not taken; it is tried again
    :cvar FAILED: a part of the connector failed by its own fault; it is started again
    :cvar ELSEWHERE: another session is the agent; this one follows when that ends
    :cvar LOST: another session took over. It stays so until somebody says otherwise
    :cvar KEY_REFUSED: the key was revoked
    :cvar NOT_ASKED: nobody sits at this session, so it is not the agent
    """

    CONNECTING = "connecting"
    CONNECTED = "connected"
    OFFLINE = "offline"
    NOT_KEPT = "not_kept"
    FAILED = "failed"
    ELSEWHERE = "elsewhere"
    LOST = "lost"
    KEY_REFUSED = "key_refused"
    NOT_ASKED = "not_asked"


#: how it is while it is tried again, and the service may still take this session's calls
_TRIED_AGAIN: Final[frozenset[LinkState]] = frozenset({LinkState.OFFLINE, LinkState.NOT_KEPT, LinkState.FAILED})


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
        tasks: Lasting | None = None,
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
        :param tasks: what keeps the connector's tasks running
        :ptype tasks: Lasting | None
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
        self._tasks = tasks or Lasting()
        self._take_over = False
        self._again = asyncio.Event()
        self._outgoing = asyncio.Event()
        self._claim_ends = 0.0
        self._silence = _SILENCE
        self._wait = 1.0
        self._had_it = False

    # ---- staying connected

    async def run(self) -> None:
        """be the agent for as long as this session may.

        :return: when it may not, and will not by itself
        :rtype: None
        """
        self._tasks.start(_TELLS, self._tell_all)
        self._wait = 1.0
        try:
            while True:
                try:
                    self._keeps()
                    if self.service.claim is None:
                        await self._claim()
                    await self._hold()
                except Refused as refused:
                    if refused.code in _KEY:
                        self._stop(LinkState.KEY_REFUSED, refused.words)
                        await self._told_to_go_on()
                    elif refused.code == "claimed":
                        await self._another_is()
                    elif refused.code in ("claim_lost", "claim_needed"):
                        # it ran out while this machine slept, or another session took over: claiming again tells which
                        self.service.claim, self._had_it = None, True
                    elif refused.code == "bad_token":  # the stream ends with its token. The next begins with another
                        await asyncio.sleep(0.2)
                    else:
                        await self._pause(refused.words, max(self._wait, refused.after))
                except ConnectorError as error:  # its own words name the file
                    await self._pause(f"{error}", self._wait, LinkState.NOT_KEPT)
                except (NotReached, httpx.HTTPError, OSError) as exc:
                    await self._pause(type(exc).__name__, self._wait)
        except Exception as exc:  # recorded by what started this, which runs it again
            self.state, self.why = LinkState.FAILED, type(exc).__name__
            raise
        finally:
            await self._tasks.end(_TELLS)

    def _keeps(self) -> None:
        """write what could not be written before, while this session is still the agent.

        :return: nothing
        :rtype: None
        :raises NotKept: when it still cannot be. What comes would not be kept then
        """
        spool = self.session.spool
        if self.service.claim is not None and spool.trouble and not spool.save():
            raise NotKept(spool.trouble)

    async def _pause(self, why: str, wait: float, state: LinkState = LinkState.OFFLINE) -> None:
        """wait before the next try. The wait after the next failure is longer.

        :param why: why it is needed
        :ptype why: str
        :param wait: how long, in seconds
        :ptype wait: float
        :param state: how it is meanwhile
        :ptype state: LinkState
        :return: nothing
        :rtype: None
        """
        if state is not LinkState.OFFLINE or wait > 1:  # a stream that closes as it should is no outage
            self.state, self.why = state, why
        log.info("no messages are taken; trying again", extra={"extra_data": {"why": why, "seconds": wait}})
        await self._told_to_go_on(wait * random.uniform(0.7, 1.0))  # noqa: S311 -- so that not all come back at once
        self._wait = min(wait * 2, _LONGEST)
        if self.service.claim is not None and time.monotonic() > self._claim_ends:
            self._claim_ran_out()

    def _claim_ran_out(self) -> None:
        """somebody else may be the agent by now, so nothing more is shown until this is known.

        :return: nothing
        :rtype: None
        """
        self.session.speaks = False
        self.service.claim = None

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

    async def _another_is(self) -> None:
        """another session is the agent: follow when it ends, or leave it at that when it took over from this one.

        :return: nothing, when it is time to claim again
        :rtype: None
        """
        if self._had_it:
            self._had_it = False
            self._stop(LinkState.LOST, "another session took over")
            await self._told_to_go_on()
        else:
            self._stop(LinkState.ELSEWHERE, "another session is the agent")
            await self._told_to_go_on(_ELSEWHERE)

    async def _claim(self) -> None:
        """be the agent from now on.

        :return: nothing
        :rtype: None
        :raises Refused: ``claimed`` when another session is
        :raises NotKept: when what it was given cannot be read, or the agent cannot be kept
        """
        take_over, self._take_over = self._take_over, False
        said = {"take_over": take_over, "session": dict(self._facts()), "capabilities": CAPABILITIES}
        given = await self.service.call("POST", "/v1/claim", said)
        self.service.claim, self._had_it = int(given["claim"]), False
        self._claimed(given)
        self.max_text = int(given.get("max_text") or self.max_text)
        self.capabilities = frozenset(given.get("capabilities") or ())
        self.agent = AgentRecord.of(self.agent.url, given["agent"])
        self.session.name, self.session.owner = self.agent.name, self.agent.owner
        try:
            self._keep(self.agent)
            self.session.takes_up()
        except (ConnectorError, OSError) as exc:  # without its file it can be the agent no more than without a claim
            await self.end()
            self._claim_ran_out()
            raise NotKept(f"{exc}") from exc
        if self.state in (LinkState.ELSEWHERE, LinkState.LOST, LinkState.KEY_REFUSED):
            self.session.note(f"Messages: this session is {self.agent.name} now")
        self.state, self.why = LinkState.CONNECTED, ""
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
        began = time.monotonic()
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            if time.monotonic() - began > _LONGEST:  # it worked, so what ended it now is a new failure
                self._wait = 1.0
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
                    self._claim_ran_out()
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
            self._reached()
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

    def _reached(self) -> None:
        """the stream is there. After an outage the claim may still stand, and nothing else says that it is over.

        :return: nothing
        :rtype: None
        """
        if self.state in _TRIED_AGAIN:
            self.state, self.why = LinkState.CONNECTED, ""
            self._outgoing.set()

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
        :raises NotKept: when it cannot be written. The service is not told of it then, and sends it again
        """
        spool = self.session.spool
        self.session.arrived(body)
        if not await asyncio.to_thread(spool.sync):  # before it is said that it is here
            raise NotKept(spool.trouble)
        self._outgoing.set()  # one that nobody has to be shown was read at once
        if body.get("handover") is None:
            return
        about = {name: body.get(name) for name in ("delivery_id", "handover", "to")}
        try:
            await self.service.call("POST", "/v1/received", about)
        except Refused as refused:
            if refused.code == "old_handover":
                for item in list(spool.items.values()):
                    if item.of() == about:
                        spool.refused(item.id, item.handover)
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
                    self._not_taken(one, refused)
                except Exception as exc:  # noqa: BLE001 -- recorded; one call must not keep the rest from going
                    contain(exc, log=log, what="a call to the service failed and is not made again")
                spool.told(one)
                spool.save()

    def _not_taken(self, one: Outgoing, refused: Refused) -> None:
        """the service refused a call for good.

        :param one: the call
        :ptype one: Outgoing
        :param refused: why
        :ptype refused: Refused
        :return: nothing
        :rtype: None
        """
        log.info("the service did not take a call", extra={"extra_data": {"code": refused.code}})
        spool = self.session.spool
        if all(each is not one for each in spool.outgoing):
            return  # what it was about came again meanwhile, or was taken back: it is not wanted any more
        if one.what:
            self.session.tell("not_sent", text=one.what, why=refused.words)
        elif refused.code == "old_handover":
            spool.refused(one.item, one.body.get("handover"))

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

    @property
    def seen(self) -> tuple[LinkState, str]:
        """how it is for people: connected only when everything that belongs to it works.

        :return: the state, and why it is that
        :rtype: tuple[LinkState, str]
        """
        if self.state is LinkState.CONNECTED and (why := self.session.spool.trouble):
            return LinkState.NOT_KEPT, why
        if self.state is LinkState.CONNECTED and (why := self._tasks.trouble):
            return LinkState.FAILED, why
        return self.state, self.why

    def sentence(self) -> str:
        """how the connection is, for the agent and for people.

        :return: one sentence
        :rtype: str
        """
        name, (state, why) = self.agent.name, self.seen
        return {
            LinkState.CONNECTING: f"connecting as {name}",
            LinkState.CONNECTED: f"connected as {name}",
            LinkState.OFFLINE: f"the service cannot be reached ({why}). It is tried again by itself",
            LinkState.NOT_KEPT: f"messages for {name} cannot be kept on this machine: {why}. It is tried again by itself",
            LinkState.FAILED: f"the connector of {name} does not work as it should: {why}",
            LinkState.ELSEWHERE: f"another session is {name} now, so this one gets no messages. It follows when that one ends",
            LinkState.LOST: f"another session took over as {name}, so this one gets no messages any more. The connect tool"
            " takes it back",
            LinkState.KEY_REFUSED: f"the key of {name} is refused, so there are no messages. Its person has to make a new code"
            " and run `3tears-connector join` again",
            LinkState.NOT_ASKED: f"nobody sits at this session, so it is not {name} and gets no messages",
        }[state]

    def check_speaks(self) -> None:
        """refuse an act of a session that is not the agent.

        :return: nothing
        :rtype: None
        :raises ConnectorError: when it is not
        """
        if self.state not in (LinkState.CONNECTED, LinkState.CONNECTING, *_TRIED_AGAIN):
            raise ConnectorError(f"Nothing was done: {self.sentence()}.")
