"""
delivery: a request pushed to each recipient, and a notice back to an agent that asked.

the broker announces what happens to a request to its listeners (:class:`RequestEvent`: ``recorded`` with
its delivery rows, ``answered``, ``settled``, ``withdrawn``, ``expired``). a :class:`DeliverySender` is one
such listener: on ``recorded`` it claims each pending delivery (``claim_delivery``, so of any number of
senders one wins), sends it through the channel routed for the recipient, and records the outcome --
``mark_sent(channel=...)``, ``release_delivery`` when nobody is there to take it yet or the send failed, or
``mark_failed`` when the channel refuses it for good. :meth:`DeliverySender.sweep` sends again whatever is
still pending (a failure, a recipient who was away). when a request it asked is answered or settles, an
agent asker gets a :class:`Notice` through its own channel.

a channel is anything with a ``name``, ``send`` and ``notify`` (:class:`DeliveryChannel`); which one a
recipient gets is the sender's routes, by exact address first, then by address kind
(``{"agent:<id>": chat, "agent": stream}``). a new kind of channel (a Slack DM, a webhook) is a class
registered with :func:`register_channel`, as policies are. :class:`StreamChannel` is the built-in one: an
agent follows its own event stream (``requests.stream``) and every delivery and notice for it is pushed
there while it is connected.

nothing here runs a tool or touches a checkpoint: a channel only carries the words; the recipient answers
through the app's own doors.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Protocol

from threetears.conversations.requests.model import (
    Address,
    AddressKind,
    Answer,
    ConversationRequest,
    Delivery,
    DeliveryStatus,
    RequestKind,
    RequestRefused,
    RequestStatus,
)
from threetears.conversations.requests.channels import (
    DeliveryChannel,
    DeliveryRefused,
    EventKind,
    Notice,
    channel_class,
    delivery_body,
    notice_body,
    register_channel,
)
from threetears.core.frozen_state import frozen, with_entry, without_entry
from threetears.observe import contain, get_logger

if TYPE_CHECKING:
    from collections.abc import Iterator

    from threetears.conversations.requests.broker import RequestBroker
    from threetears.conversations.requests.store import RequestStore

__all__ = [
    "DeliverySender",
    "RequestEvent",
    "RequestListener",
    "StreamChannel",
]

log = get_logger(__name__)


@dataclass(frozen=True)
class RequestEvent:
    """
    one thing that happened to a request, as the broker announces it.

    :ivar kind: ``recorded``, ``answered``, ``settled``, ``withdrawn`` or ``expired``
    :ivar request: the request as it stands after it
    :ivar deliveries: the delivery rows written (``recorded`` only)
    :ivar answer: the answer given (``answered``, and ``settled`` when an answer settled it)
    :ivar by: who did it, or ``None`` for the system (a timeout)
    """

    kind: EventKind
    request: ConversationRequest
    deliveries: tuple[Delivery, ...] = ()
    answer: Answer | None = None
    by: Address | None = None


class RequestListener(Protocol):
    """what the broker announces to: anything with ``on_event``. a listener that raises is contained."""

    async def on_event(self, event: RequestEvent) -> None:
        """
        hear one event.

        :param event: what happened
        :ptype event: RequestEvent
        :return: nothing
        :rtype: None
        """
        ...


#: the events an agent that asked hears about
_NOTICE_EVENTS: Final = frozenset({"answered", "settled", "withdrawn", "expired"})


class DeliverySender:
    """claims deliveries, sends each through its recipient's channel, and tells an agent asker what happened.

    :param broker: the broker the rows move through
    :ptype broker: RequestBroker
    :param store: the broker's store (the sweep reads pending rows from it)
    :ptype store: RequestStore
    :param routes: channel by exact address, then by address kind (``"agent"``, ``"user"``)
    :ptype routes: Mapping[str, DeliveryChannel | str]
    :param worker: this sender's id, on every claim it holds
    :ptype worker: str
    """

    def __init__(
        self,
        *,
        broker: RequestBroker,
        store: RequestStore,
        routes: Mapping[str, DeliveryChannel | str],
        worker: str,
    ) -> None:
        """
        keep the collaborators.

        :param broker: the broker
        :ptype broker: RequestBroker
        :param store: the broker's store
        :ptype store: RequestStore
        :param routes: the channels, each an instance or a registered channel's name (made with no arguments)
        :ptype routes: Mapping[str, DeliveryChannel | str]
        :param worker: this sender's id
        :ptype worker: str
        """
        self._broker = broker
        self._store = store
        self._routes: dict[str, DeliveryChannel] = {
            key: channel_class(channel)() if isinstance(channel, str) else channel for key, channel in routes.items()
        }
        self._worker = worker

    def channel_for(self, address: Address) -> DeliveryChannel | None:
        """
        the channel a recipient gets: by exact address, then by kind.

        :param address: the recipient
        :ptype address: Address
        :return: the channel, or ``None`` when none is routed
        :rtype: DeliveryChannel | None
        """
        return self._routes.get(str(address)) or self._routes.get(address.kind.value)

    async def on_event(self, event: RequestEvent) -> None:
        """
        a broker event: send a new request's deliveries; tell an agent asker its request moved.

        :param event: what happened
        :ptype event: RequestEvent
        :return: nothing
        :rtype: None
        """
        if event.kind == "recorded":
            for row in event.deliveries:
                if row.status is DeliveryStatus.PENDING:
                    await self.deliver(event.request, row)
        elif event.kind in _NOTICE_EVENTS and event.request.asker.kind is AddressKind.AGENT:
            if event.by is not None and event.by == event.request.asker:
                return  # an asker withdrawing its own request knows
            await self.notify(
                Notice(
                    to=event.request.asker, event=event.kind, request=event.request, answer=event.answer, by=event.by
                )
            )

    async def notify(self, notice: Notice) -> bool:
        """
        push a notice through the asker's channel.

        :param notice: the notice
        :ptype notice: Notice
        :return: whether it reached anyone
        :rtype: bool
        """
        channel = self.channel_for(notice.to)
        if channel is None:
            return False
        try:
            return await channel.notify(notice)
        except Exception as exc:  # noqa: BLE001 -- a notice is best effort; the request itself stands
            contain(
                exc,
                log=log,
                what="a request notice was not delivered",
                extra={"request_id": str(notice.request.request_id), "channel": channel.name},
            )
            return False

    async def deliver(self, request: ConversationRequest, delivery: Delivery) -> Delivery | None:
        """
        claim one pending delivery, send it, and record what happened.

        :param request: the request
        :ptype request: ConversationRequest
        :param delivery: its row for one recipient
        :ptype delivery: Delivery
        :return: the row as stored after, or ``None`` when another sender holds it or nothing routes it
        :rtype: Delivery | None
        """
        channel = self.channel_for(delivery.recipient)
        if channel is None:
            return None
        claimed = await self._broker.claim_delivery(
            delivery.customer_id, delivery.request_id, delivery.recipient, worker=self._worker
        )
        if claimed is None:
            return None
        if request.kind is not RequestKind.MESSAGE and request.status is not RequestStatus.PENDING:
            return await self._broker.mark_failed(claimed, failure=f"the request was {request.status.value} first")
        try:
            went = await channel.send(request, claimed)
        except DeliveryRefused as exc:
            return await self._broker.mark_failed(claimed, failure=str(exc) or "refused by the channel")
        except Exception as exc:  # noqa: BLE001 -- recorded; released for the next sweep to send again
            contain(
                exc,
                log=log,
                what="a request delivery failed; it is sent again on the next sweep",
                extra={"request_id": str(request.request_id), "channel": channel.name},
            )
            return await self._broker.release_delivery(claimed)
        if went:
            return await self._broker.mark_sent(claimed, channel=channel.name)
        return await self._broker.release_delivery(claimed)

    async def sweep(self, *, recipient: Address | None = None, limit: int = 100) -> list[Delivery]:
        """
        send whatever is still pending: everyone's, or one recipient's (when they connect).

        :param recipient: only this recipient's, or ``None`` for every routed recipient's
        :ptype recipient: Address | None
        :param limit: the most rows to read
        :ptype limit: int
        :return: the rows that moved
        :rtype: list[Delivery]
        """
        moved: list[Delivery] = []
        # only rows some channel here sends: rows nobody sends (a person's, read on a page) stay pending for good,
        # and read oldest first they would fill every sweep's ``limit`` and starve the rows behind them
        routed = None if recipient is not None else frozenset(self._routes)
        for row in await self._store.pending_deliveries(limit=limit, recipient=recipient, routed=routed):
            request = await self._store.get(row.customer_id, row.request_id)
            if request is None:
                continue
            try:
                done = await self.deliver(request, row)
            except RequestRefused as exc:  # the row moved under us: another sender has it
                log.info(
                    "a delivery moved while it was swept",
                    extra={"request_id": str(row.request_id), "code": exc.args[0] if exc.args else None},
                )
                continue
            if done is not None:
                moved.append(done)
        return moved


# --------------------------------------------------------------------- the stream channel


@dataclass(eq=False)  # each subscriber is its own: kept in a set by identity
class _Subscriber:
    queue: asyncio.Queue[dict[str, Any]] = field(default_factory=lambda: asyncio.Queue(maxsize=1000))


class StreamChannel:
    """the built-in channel: an agent follows its own event stream, and every delivery and notice for it is
    pushed there while it is connected (in this process). nobody connected: ``send`` returns ``False`` and the
    delivery waits, pending, until the agent connects (:meth:`follow` sweeps its pending rows first).

    :param heartbeat: seconds between keep-alives on an idle stream
    :ptype heartbeat: float
    """

    name = "stream"

    def __init__(self, *, heartbeat: float = 15.0) -> None:
        """
        start with nobody connected.

        :param heartbeat: seconds between keep-alives on an idle stream
        :ptype heartbeat: float
        """
        self._heartbeat = heartbeat
        # a snapshot replaced whole: a push holding one never sees a reader join or leave under it
        self._subscribers: Mapping[str, frozenset[_Subscriber]] = frozen()

    def connected(self, address: Address) -> bool:
        """
        whether anyone follows this address's stream now.

        :param address: the recipient
        :ptype address: Address
        :return: whether
        :rtype: bool
        """
        return bool(self._subscribers.get(str(address)))

    @contextmanager
    def _subscribed(self, address: Address) -> Iterator[_Subscriber]:
        sub = _Subscriber()
        key = str(address)
        self._subscribers = with_entry(self._subscribers, key, self._subscribers.get(key, frozenset()) | {sub})
        try:
            yield sub
        finally:
            subs = self._subscribers.get(key, frozenset()) - {sub}
            self._subscribers = (
                with_entry(self._subscribers, key, subs) if subs else without_entry(self._subscribers, key)
            )

    def _push(self, address: Address, body: dict[str, Any]) -> bool:
        subs = list(self._subscribers.get(str(address), ()))
        for sub in subs:
            if sub.queue.full():  # a reader this far behind is gone in all but name: drop the oldest
                sub.queue.get_nowait()
            sub.queue.put_nowait(body)
        return bool(subs)

    async def send(self, request: ConversationRequest, delivery: Delivery) -> bool:
        """
        push a delivery to its recipient's open streams.

        :param request: the request
        :ptype request: ConversationRequest
        :param delivery: the claimed row
        :ptype delivery: Delivery
        :return: whether anyone was connected to take it
        :rtype: bool
        """
        return self._push(delivery.recipient, delivery_body(request, delivery))

    async def notify(self, notice: Notice) -> bool:
        """
        push a notice to the asker's open streams.

        :param notice: the notice
        :ptype notice: Notice
        :return: whether anyone was connected
        :rtype: bool
        """
        return self._push(notice.to, notice_body(notice))

    async def follow(
        self, address: Address, *, on_open: Callable[[], Any] | None = None
    ) -> AsyncGenerator[dict[str, Any] | None]:
        """
        follow one recipient's stream: each delivery and notice as it comes, ``None`` as a keep-alive.

        :param address: the recipient following
        :ptype address: Address
        :param on_open: called once the stream is open (a sender's sweep of this recipient's pending rows, so
            opening the stream sends them)
        :ptype on_open: Callable[[], Any] | None
        :return: the events
        :rtype: AsyncGenerator[dict[str, Any] | None]
        """
        with self._subscribed(address) as sub:
            if on_open is not None:
                opened = on_open()
                if asyncio.iscoroutine(opened):
                    await opened
            while True:
                try:
                    yield await asyncio.wait_for(sub.queue.get(), timeout=self._heartbeat)
                except TimeoutError:
                    yield None


register_channel(StreamChannel.name, StreamChannel)
