"""
the turn line: a conversation runs one turn at a time, and what is sent meanwhile waits for the next one.

a person can keep sending while a turn runs. each message is stored (:class:`~threetears.conversations.
turnline.store.TurnLineStore`) and waits; until a turn takes it, it can be taken back. when a turn ends --
finished, failed or stopped -- every message still waiting goes together, in the order sent, as the next
single turn. a stop ends only the running turn: the messages waiting behind it are kept and run next.

other work that must not overlap a turn (another agent's turn, an answer given on a review page) runs under
:meth:`TurnLine.exclusive`, the same per-conversation lock; messages sent while it runs go after it.

what happens is announced to listeners as :class:`TurnLineEvent` (``queued``, ``taken_back``, ``taken``,
``started``, ``stopped``, ``ended``, ``failed``); :meth:`TurnLineEvent.to_frame` is the JSON a page reads.
a listener that raises is contained, so one bad listener never stops the line.

the line holds only locks and tasks; the messages live in the store, so a restart loses none:
:meth:`TurnLine.resume` drains every conversation that still has some, and :meth:`TurnLine.close` puts back
the messages of a turn it cut off.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid7

from threetears.conversations.turnline.store import TurnLineStore, Waiting
from threetears.core.frozen_state import frozen, with_entry, without_entry
from threetears.observe import cancel_and_wait, contain, get_logger, spawn_background

__all__ = [
    "Run",
    "TurnLine",
    "TurnLineEvent",
    "TurnLineEventKind",
    "TurnLineListener",
]

log = get_logger(__name__)

#: what happened on a conversation's line
TurnLineEventKind = Literal["queued", "taken_back", "taken", "started", "stopped", "ended", "failed"]

#: the app's turn: ``(customer_id, conversation_id, messages)``, the messages oldest first
Run = Callable[[UUID, str, list[Waiting]], Awaitable[Any]]


@dataclass(frozen=True)
class TurnLineEvent:
    """
    one thing that happened on a conversation's line.

    :ivar kind: ``queued`` (a message waits), ``taken_back`` (the person took one back), ``taken`` (a turn
        took these messages), ``started`` (their turn began), ``stopped`` (a stop ended it), ``ended`` (it
        finished) or ``failed`` (it raised)
    :ivar customer_id: the tenant
    :ivar conversation_id: the conversation
    :ivar messages: the messages it concerns (the turn's, for ``taken`` through ``failed``)
    :ivar error: what went wrong (``failed`` only)
    """

    kind: TurnLineEventKind
    customer_id: UUID
    conversation_id: str
    messages: tuple[Waiting, ...] = ()
    error: str | None = None

    def to_frame(self) -> dict[str, Any]:
        """
        the event as the JSON frame a page reads.

        :return: ``{"type": "turn_line", "kind", "conversation_id", "messages": [...], "error"}``
        :rtype: dict[str, Any]
        """
        return {
            "type": "turn_line",
            "kind": self.kind,
            "conversation_id": self.conversation_id,
            "messages": [item.to_json() for item in self.messages],
            "error": self.error,
        }


#: what the line announces to: called with each event; a listener that raises is contained
TurnLineListener = Callable[[TurnLineEvent], Awaitable[None]]

#: a conversation's key on the line
_Key = tuple[UUID, str]


@dataclass
class _Turn:
    """a drained turn while it runs: its task (what :meth:`TurnLine.stop` cancels) and whether a stop asked."""

    task: asyncio.Task[Any]
    stopping: bool = False


def _now() -> datetime:
    """
    the time a message is queued at.

    :return: now, in UTC
    :rtype: datetime
    """
    return datetime.now(UTC)


def _described(exc: BaseException) -> str:
    """
    a failure in a line a page can show.

    :param exc: the failure
    :ptype exc: BaseException
    :return: its type, and its message when it has one
    :rtype: str
    """
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


class TurnLine:
    """one turn at a time per conversation; messages sent meanwhile wait and go together as the next turn.

    :param store: where waiting messages are kept
    :ptype store: TurnLineStore
    :param run: the app's turn
    :ptype run: Run
    :param listeners: told every event, in order
    :ptype listeners: Iterable[TurnLineListener]
    :param clock: the time a message is queued at; UTC now by default
    :ptype clock: Callable[[], datetime] | None
    """

    def __init__(
        self,
        store: TurnLineStore,
        run: Run,
        *,
        listeners: Iterable[TurnLineListener] = (),
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """
        keep the store and the turn; nothing runs until a message is submitted or the line resumes.

        :param store: where waiting messages are kept
        :ptype store: TurnLineStore
        :param run: the app's turn
        :ptype run: Run
        :param listeners: told every event
        :ptype listeners: Iterable[TurnLineListener]
        :param clock: the time a message is queued at
        :ptype clock: Callable[[], datetime] | None
        """
        self._store = store
        self._run = run
        # each a snapshot replaced whole: a reader holding one (across an await) never sees it change
        self._listeners: tuple[TurnLineListener, ...] = tuple(listeners)
        self._clock = clock or _now
        self._locks: Mapping[_Key, asyncio.Lock] = frozen()
        self._drains: Mapping[_Key, asyncio.Task[None]] = frozen()
        # a conversation sent a message after its drain last looked: the drain looks once more before it ends
        self._again: frozenset[_Key] = frozenset()
        self._turns: Mapping[_Key, _Turn] = frozen()
        self._closed = False

    def add_listener(self, listener: TurnLineListener) -> None:
        """
        tell one more listener every event from now on.

        :param listener: the listener
        :ptype listener: TurnLineListener
        :return: nothing
        :rtype: None
        """
        self._listeners = (*self._listeners, listener)

    async def submit(
        self,
        customer_id: UUID,
        conversation_id: str,
        text: str,
        *,
        by: str,
        metadata: dict[str, Any] | None = None,
    ) -> Waiting:
        """
        store a message, announce it, and start the conversation's line if it is idle; never waits for a turn.

        after :meth:`close` the message is still stored, and runs when a new line resumes.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :param text: what was sent
        :ptype text: str
        :param by: who sent it
        :ptype by: str
        :param metadata: the app's own fields; JSON-able
        :ptype metadata: dict[str, Any] | None
        :return: the waiting message
        :rtype: Waiting
        """
        waiting = Waiting(
            message_id=uuid7(),
            customer_id=customer_id,
            conversation_id=conversation_id,
            text=text,
            by=by,
            metadata=dict(metadata or {}),
            date_queued=self._clock(),
        )
        await self._store.add(waiting)
        await self._emit(TurnLineEvent("queued", customer_id, conversation_id, (waiting,)))
        self._kick(customer_id, conversation_id)
        return waiting

    async def take_back(self, customer_id: UUID, conversation_id: str, message_id: UUID) -> bool:
        """
        take a waiting message back, unless a turn has taken it already.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :param message_id: the message
        :ptype message_id: UUID
        :return: ``True`` when it was taken back, ``False`` when a turn had it or it was never there
        :rtype: bool
        """
        found = [
            item for item in await self._store.waiting(customer_id, conversation_id) if item.message_id == message_id
        ]
        if not await self._store.remove(customer_id, conversation_id, message_id):
            return False
        await self._emit(TurnLineEvent("taken_back", customer_id, conversation_id, tuple(found)))
        return True

    async def stop(self, customer_id: UUID, conversation_id: str) -> bool:
        """
        stop the conversation's running turn; the messages waiting behind it stay and run next.

        only a turn the line drained is stopped, never an :meth:`exclusive` block. called from outside the
        turn, it returns once the turn has ended; ``stopped`` is announced by the line as the turn ends.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: ``True`` when a turn was running and was told to stop, ``False`` when none was
        :rtype: bool
        """
        turn = self._turns.get((customer_id, conversation_id))
        if turn is None or turn.task.done():
            return False
        turn.stopping = True
        turn.task.cancel()
        if asyncio.current_task() is not turn.task:
            # asyncio.wait never raises the turn's outcome: the drain reports it, not the caller of stop
            await asyncio.wait([turn.task])
        return True

    def busy(self, conversation_id: str) -> bool:
        """
        whether the conversation's line is in use: a turn runs or is about to, or an exclusive block holds it.

        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: whether it is busy
        :rtype: bool
        """
        return any(key[1] == conversation_id and lock.locked() for key, lock in self._locks.items()) or any(
            key[1] == conversation_id and not task.done() for key, task in self._drains.items()
        )

    async def waiting(self, customer_id: UUID, conversation_id: str) -> list[Waiting]:
        """
        the conversation's waiting messages, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: the messages
        :rtype: list[Waiting]
        """
        return await self._store.waiting(customer_id, conversation_id)

    @asynccontextmanager
    async def exclusive(self, customer_id: UUID, conversation_id: str) -> AsyncIterator[None]:
        """
        run a block on the conversation's line: no turn runs while it does, and what waits drains after it.

        the lock is not re-entrant: a turn (or a block) must not enter it again for its own conversation.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: a context holding the line
        :rtype: AsyncIterator[None]
        """
        try:
            async with self._lock_for((customer_id, conversation_id)):
                yield
        finally:
            self._kick(customer_id, conversation_id)

    async def after(self, conversation_id: str) -> None:
        """
        wait until the conversation's line is idle: no turn runs, none waits to, no exclusive block holds it.

        not to be awaited from inside the conversation's own turn or exclusive block, which it would wait on.

        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: nothing, once it is idle
        :rtype: None
        """
        while True:
            drains = [task for key, task in self._drains.items() if key[1] == conversation_id and not task.done()]
            if drains:
                await asyncio.wait(drains)
                continue
            held = [lock for key, lock in self._locks.items() if key[1] == conversation_id and lock.locked()]
            if not held:
                return
            for lock in held:
                async with lock:
                    pass

    async def resume(self) -> None:
        """
        drain every conversation that has waiting messages: what a line does once, on start.

        :return: nothing; the drains run in the background
        :rtype: None
        """
        for customer_id, conversation_id in await self._store.conversations_with_waiting():
            self._kick(customer_id, conversation_id)

    async def close(self) -> None:
        """
        stop every drain on shutdown; a turn cut off here has its messages put back, so :meth:`resume` runs them.

        :return: nothing, once every drain has ended
        :rtype: None
        """
        self._closed = True
        for key, task in list(self._drains.items()):
            try:
                await cancel_and_wait(task)
            except Exception as exc:  # noqa: BLE001 -- one drain's failure never keeps the others running
                contain(
                    exc,
                    log=log,
                    what="a turn line drain failed as it was closed",
                    extra={"customer_id": str(key[0]), "conversation_id": key[1]},
                )

    def _lock_for(self, key: _Key) -> asyncio.Lock:
        """
        the conversation's lock, made on first use.

        :param key: the conversation
        :ptype key: _Key
        :return: its lock
        :rtype: asyncio.Lock
        """
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks = with_entry(self._locks, key, lock)
        return lock

    def _kick(self, customer_id: UUID, conversation_id: str) -> None:
        """
        make sure a drain will look at the conversation's waiting messages: the running one, or a new one.

        synchronous on purpose: a drain ends without awaiting anything after its last look, so "is a drain
        running" and "start one" cannot be split by a drain ending in between.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: nothing
        :rtype: None
        """
        if self._closed:
            return
        key = (customer_id, conversation_id)
        self._again = self._again | {key}
        running = self._drains.get(key)
        if running is not None and not running.done():
            return
        task = spawn_background(
            self._drain(customer_id, conversation_id), name=f"turn line {conversation_id}", logger=log
        )
        self._drains = with_entry(self._drains, key, task)

        def _forget(done: asyncio.Task[None]) -> None:
            if self._drains.get(key) is done:
                self._drains = without_entry(self._drains, key)

        task.add_done_callback(_forget)

    async def _drain(self, customer_id: UUID, conversation_id: str) -> None:
        """
        run turns until nothing waits: each takes every waiting message, under the conversation's lock.

        the lock is held per turn, not across turns, so an exclusive block waiting for it goes between two.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: nothing
        :rtype: None
        """
        key = (customer_id, conversation_id)
        lock = self._lock_for(key)
        while True:
            async with lock:
                self._again = self._again - {key}
                batch = await self._take(customer_id, conversation_id)
                if batch:
                    await self._turn(customer_id, conversation_id, batch)
                    continue
            if key not in self._again:
                return

    async def _take(self, customer_id: UUID, conversation_id: str) -> list[Waiting]:
        """
        take every waiting message; a cancellation that lands while the store takes them puts them back.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: the messages taken, oldest first
        :rtype: list[Waiting]
        """
        taking = asyncio.ensure_future(self._store.take_all(customer_id, conversation_id))
        try:
            return await asyncio.shield(taking)
        except asyncio.CancelledError:
            await asyncio.wait([taking])
            if not taking.cancelled() and taking.exception() is None:
                await self._put_back(taking.result())
            raise

    async def _turn(self, customer_id: UUID, conversation_id: str, batch: list[Waiting]) -> None:
        """
        run one turn on the messages taken, and announce how it went.

        the turn runs as its own task, so :meth:`stop` cancels the turn and never the drain. a cancellation
        of the drain itself (:meth:`close`) cuts the turn off and puts its messages back.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :param batch: the messages, oldest first
        :ptype batch: list[Waiting]
        :return: nothing
        :rtype: None
        """
        key = (customer_id, conversation_id)
        messages = tuple(batch)
        turn: _Turn | None = None
        try:
            await self._emit(TurnLineEvent("taken", customer_id, conversation_id, messages))
            await self._emit(TurnLineEvent("started", customer_id, conversation_id, messages))
            turn = _Turn(
                task=asyncio.create_task(
                    self._call(customer_id, conversation_id, list(batch)), name=f"turn {conversation_id}"
                )
            )
            self._turns = with_entry(self._turns, key, turn)
            await asyncio.wait([turn.task])
        except asyncio.CancelledError:
            if turn is None:
                await self._put_back(batch)
            elif not turn.task.done():
                await self._cut_off(key, turn.task)
                await self._put_back(batch)
            elif not turn.task.cancelled() and (late := turn.task.exception()) is not None:
                # the turn had already failed when the shutdown came: it ran, so nothing goes back
                if not isinstance(late, Exception):
                    raise late from None
                contain(
                    late,
                    log=log,
                    what="a turn failed as the line shut down",
                    extra={"customer_id": str(customer_id), "conversation_id": conversation_id},
                )
            raise
        finally:
            if turn is not None and self._turns.get(key) is turn:
                self._turns = without_entry(self._turns, key)
        task = turn.task
        if task.cancelled():
            await self._emit(TurnLineEvent("stopped", customer_id, conversation_id, messages))
            return
        error = task.exception()
        if error is None:
            kind: TurnLineEventKind = "stopped" if turn.stopping else "ended"
            await self._emit(TurnLineEvent(kind, customer_id, conversation_id, messages))
            return
        if not isinstance(error, Exception):
            raise error
        contain(
            error,
            log=log,
            what="a turn failed",
            extra={"customer_id": str(customer_id), "conversation_id": conversation_id},
        )
        await self._emit(TurnLineEvent("failed", customer_id, conversation_id, messages, _described(error)))

    async def _call(self, customer_id: UUID, conversation_id: str, batch: list[Waiting]) -> Any:
        """
        the app's turn, as the coroutine its task runs.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :param batch: the messages, oldest first
        :ptype batch: list[Waiting]
        :return: whatever the turn returns
        :rtype: Any
        """
        return await self._run(customer_id, conversation_id, batch)

    async def _cut_off(self, key: _Key, task: asyncio.Task[Any]) -> None:
        """
        stop a turn the line is shutting down under.

        :param key: the conversation
        :ptype key: _Key
        :param task: the turn
        :ptype task: asyncio.Task[Any]
        :return: nothing, once it has ended
        :rtype: None
        """
        try:
            await cancel_and_wait(task)
        except Exception as exc:  # noqa: BLE001 -- the shutdown goes on; the turn's messages are put back
            contain(
                exc,
                log=log,
                what="a turn cut off by shutdown failed as it stopped",
                extra={"customer_id": str(key[0]), "conversation_id": key[1]},
            )

    async def _put_back(self, batch: Iterable[Waiting]) -> None:
        """
        return taken messages to the store, as they were, so the next drain runs them.

        :param batch: the messages
        :ptype batch: Iterable[Waiting]
        :return: nothing
        :rtype: None
        """
        for item in batch:
            try:
                await self._store.add(item)
            except Exception as exc:  # noqa: BLE001 -- the others still go back; this one is logged as lost
                contain(
                    exc,
                    log=log,
                    what="a message taken into a cut-off turn could not be put back",
                    extra={
                        "customer_id": str(item.customer_id),
                        "conversation_id": item.conversation_id,
                        "message_id": str(item.message_id),
                    },
                    level="error",
                )

    async def _emit(self, event: TurnLineEvent) -> None:
        """
        tell every listener, in order; one that raises is contained and the rest still hear it.

        :param event: what happened
        :ptype event: TurnLineEvent
        :return: nothing
        :rtype: None
        """
        for listener in list(self._listeners):
            try:
                await listener(event)
            except Exception as exc:  # noqa: BLE001 -- a listener never stops the line
                contain(
                    exc,
                    log=log,
                    what="a turn line listener failed",
                    extra={"kind": event.kind, "conversation_id": event.conversation_id},
                )
