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

the built-in stream delivers from any number of processes. only the one holding a recipient's stream claims its
rows, in the order they were recorded and one at a time within a conversation. a receiver that confirms keeps its
copy claimed until it says it has it (:meth:`RequestBroker.confirm_delivery`); a claim it never confirms lapses and
the copy is handed over again. a stream looks for rows when it opens, when a row of its recipient changes
(:meth:`DeliverySender.follow_rows`: the collection already tells every process) and every so often besides, so a
change nobody heard costs time and never a message. any other channel is sent to as its routes say, and its rows
are marked sent when it says they went.

nothing here runs a tool or touches a checkpoint: a channel only carries the words; the recipient answers
through the app's own doors.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final, Protocol
from uuid import UUID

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
from threetears.conversations.requests.collections import DELIVERIES_TABLE
from threetears.core.frozen_state import frozen, with_entry, without_entry
from threetears.observe import contain, get_logger

if TYPE_CHECKING:
    from collections.abc import Iterator

    from threetears.conversations.requests.broker import RequestBroker
    from threetears.conversations.requests.store import RequestStore, StoredNotice
    from threetears.core.collections.registry import CacheInvalidationMessage, CollectionRegistry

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
    :ivar notice: what was stored for the asker with it; its message is delivered in place of a live notice
    """

    kind: EventKind
    request: ConversationRequest
    deliveries: tuple[Delivery, ...] = ()
    answer: Answer | None = None
    by: Address | None = None
    notice: StoredNotice | None = None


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


#: how long a receiver that confirms has to say it holds a copy before the copy may be handed over again
CONFIRM_WITHIN: Final = timedelta(seconds=30)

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
    :param confirm_within: how long a receiver that confirms has before its copy may be handed over again
    :ptype confirm_within: timedelta
    """

    def __init__(
        self,
        *,
        broker: RequestBroker,
        store: RequestStore,
        routes: Mapping[str, DeliveryChannel | str],
        worker: str,
        confirm_within: timedelta = CONFIRM_WITHIN,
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
        :param confirm_within: how long a receiver that confirms has
        :ptype confirm_within: timedelta
        """
        self._broker = broker
        self._store = store
        self._routes: dict[str, DeliveryChannel] = {
            key: channel_class(channel)() if isinstance(channel, str) else channel for key, channel in routes.items()
        }
        self._worker = worker
        self._confirm_within = confirm_within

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
        if event.notice is not None:
            await self._send_new(event.notice.request, event.notice.deliveries)
        elif event.kind == "recorded":
            await self._send_new(event.request, event.deliveries)
        elif event.kind in _NOTICE_EVENTS and event.request.asker.kind is AddressKind.AGENT:
            if event.by is not None and event.by == event.request.asker:
                return  # an asker withdrawing its own request knows
            await self.notify(
                Notice(
                    to=event.request.asker, event=event.kind, request=event.request, answer=event.answer, by=event.by
                )
            )

    async def _send_new(self, request: ConversationRequest, deliveries: Sequence[Delivery]) -> None:
        """
        send a request just recorded to each recipient.

        :param request: the request
        :ptype request: ConversationRequest
        :param deliveries: its rows
        :ptype deliveries: Sequence[Delivery]
        :return: nothing
        :rtype: None
        """
        for row in deliveries:
            channel = self.channel_for(row.recipient)
            if isinstance(channel, StreamChannel):
                await self._hand_over(channel, row.recipient)
            elif row.status is DeliveryStatus.PENDING:
                await self.deliver(request, row)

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

        on the built-in stream a copy whose receiver confirms is returned still claimed, and nothing is claimed for
        a recipient with no stream in this process: the process holding it claims.

        :param request: the request
        :ptype request: ConversationRequest
        :param delivery: its row for one recipient
        :ptype delivery: Delivery
        :return: the row as stored after, or ``None`` when another sender holds it or nothing routes it
        :rtype: Delivery | None
        """
        channel = self.channel_for(delivery.recipient)
        stream = channel if isinstance(channel, StreamChannel) else None
        if channel is None or (stream is not None and not stream.connected(delivery.recipient, delivery.customer_id)):
            return None
        claimed = await self._broker.claim_delivery(
            delivery.customer_id,
            delivery.request_id,
            delivery.recipient,
            worker=self._worker,
            confirm_within=self._confirm_within if stream is not None else None,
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
        if went and stream is not None and stream.confirms(delivery.recipient, delivery.customer_id):
            return claimed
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
        if recipient is not None:
            channel = self.channel_for(recipient)
            if isinstance(channel, StreamChannel):
                return await self._hand_over(channel, recipient, limit=limit)
            return await self._send_all(await self._store.pending_deliveries(limit=limit, recipient=recipient))
        # only rows some channel here sends: rows nobody sends (a person's, read on a page; an agent's whose stream
        # is not open here) stay pending, and read oldest first they would fill every sweep's ``limit`` and starve
        # the rows behind them
        streams = {key: channel for key, channel in self._routes.items() if isinstance(channel, StreamChannel)}
        moved: list[Delivery] = []
        if routed := self._routes.keys() - streams.keys():
            moved += await self._send_all(
                await self._store.pending_deliveries(limit=limit, routed=routed, besides=streams.keys())
            )
        for stream in {id(channel): channel for channel in streams.values()}.values():
            for address in stream.addresses():
                if self.channel_for(address) is stream:
                    moved += await self._hand_over(stream, address, limit=limit)
        return moved

    def follow_rows(self, registry: CollectionRegistry) -> Callable[[], None]:
        """
        hear every delivery row that changes, in this process or another, and have its recipient's stream look.

        the collections already tell every process which row changed (``start_invalidation_listener`` on the same
        registry hears the others), and a delivery's key names its recipient, so nothing else is published.

        :param registry: the registry holding the deliveries collection
        :ptype registry: CollectionRegistry
        :return: a call that stops hearing them
        :rtype: Callable[[], None]
        """

        def look(message: CacheInvalidationMessage) -> None:
            # a claim gives its recipient's stream nothing to do; every other change may
            if message.ids and (message.columns or {}).get("status") != DeliveryStatus.CLAIMED.value:
                address = Address.parse(message.ids[-1])
                channel = self.channel_for(address)
                if isinstance(channel, StreamChannel):
                    channel.wake(address)

        def look_everywhere(_reach: Mapping[str, str] | None = None) -> None:
            for channel in self._routes.values():
                if isinstance(channel, StreamChannel):
                    for address in channel.addresses():
                        channel.wake(address)

        return registry.register_derived_cache(
            DELIVERIES_TABLE, on_row=look, on_table_dropped=look_everywhere, on_partition=look_everywhere
        )

    async def _hand_over(self, stream: StreamChannel, recipient: Address, *, limit: int = 100) -> list[Delivery]:
        """
        push a recipient's rows to its stream here, in order, until none may go or the stream is full.

        :param stream: the channel its address routes to
        :ptype stream: StreamChannel
        :param recipient: whose rows
        :ptype recipient: Address
        :param limit: the most rows read at a time
        :ptype limit: int
        :return: the rows that moved
        :rtype: list[Delivery]
        """
        moved: list[Delivery] = []
        for customer_id in stream.tenants(recipient):
            going = True
            while going and stream.has_room(recipient, customer_id):
                going = False
                for request, row in await self._broker.ready(recipient, limit=limit, customer_id=customer_id):
                    if not stream.has_room(recipient, customer_id):
                        break
                    done = await self._try(request, row)
                    if done is not None:
                        moved.append(done)
                        # a row given back is tried at the next look, never again now
                        going = going or done.status is not DeliveryStatus.PENDING
        return moved

    async def _send_all(self, rows: Sequence[Delivery]) -> list[Delivery]:
        """
        send each of these pending rows once.

        :param rows: the rows
        :ptype rows: Sequence[Delivery]
        :return: the rows that moved
        :rtype: list[Delivery]
        """
        moved: list[Delivery] = []
        for row in rows:
            request = await self._store.get(row.customer_id, row.request_id)
            done = await self._try(request, row) if request is not None else None
            if done is not None:
                moved.append(done)
        return moved

    async def _try(self, request: ConversationRequest, row: Delivery) -> Delivery | None:
        """
        deliver one row another sender may move first.

        :param request: the request
        :ptype request: ConversationRequest
        :param row: its row for one recipient
        :ptype row: Delivery
        :return: the row as stored after, or ``None`` when another sender has it
        :rtype: Delivery | None
        """
        try:
            return await self.deliver(request, row)
        except RequestRefused as exc:
            log.info(
                "a delivery moved while it was swept",
                extra={"request_id": str(row.request_id), "code": exc.args[0] if exc.args else None},
            )
            return None


# --------------------------------------------------------------------- the stream channel


#: the events one open stream holds for a reader that has not taken them yet
_STREAM_HOLDS: Final = 1000


@dataclass(eq=False)  # each subscriber is its own: kept in a set by identity
class _Subscriber:
    """one open stream.

    :ivar confirms: whether its reader says when it has a copy
    :ivar customer_id: the tenant its reader proved, whose events alone it takes; ``None`` for every tenant's
    :ivar held: the events it has not taken; a push to a full one drops the oldest
    :ivar stirred: set when there is an event to take or a reason to look for rows
    :ivar look: whether to look for rows
    """

    confirms: bool
    customer_id: UUID | None = None
    held: tuple[dict[str, Any], ...] = ()
    stirred: asyncio.Event = field(default_factory=asyncio.Event)
    look: bool = True


class StreamChannel:
    """the built-in channel: an agent follows its own event stream, and every delivery and notice for it is
    pushed there while it is connected (in this process). nobody connected: the delivery waits, pending, until a
    process the agent connects to hands it over (:meth:`follow` looks for its rows as it opens).

    :param heartbeat: seconds between keep-alives on an idle stream
    :ptype heartbeat: float
    :param look_every: seconds between an open stream's looks for rows when nothing told it to look
    :ptype look_every: float
    """

    name = "stream"

    def __init__(self, *, heartbeat: float = 15.0, look_every: float = 30.0) -> None:
        """
        start with nobody connected.

        :param heartbeat: seconds between keep-alives on an idle stream
        :ptype heartbeat: float
        :param look_every: seconds between an open stream's looks for rows when nothing told it to look
        :ptype look_every: float
        """
        self._heartbeat = heartbeat
        self._look_every = look_every
        # a snapshot replaced whole: a push holding one never sees a reader join or leave under it
        self._subscribers: Mapping[str, frozenset[_Subscriber]] = frozen()

    def _readers(self, address: Address, customer_id: UUID | None) -> list[_Subscriber]:
        subs = self._subscribers.get(str(address), frozenset())
        return [sub for sub in subs if customer_id is None or sub.customer_id in (None, customer_id)]

    def tenants(self, address: Address) -> list[UUID | None]:
        """
        the tenants this address's open streams take events of.

        :param address: the recipient
        :ptype address: Address
        :return: the tenants; ``None`` alone when a stream takes every tenant's
        :rtype: list[UUID | None]
        """
        found = {sub.customer_id for sub in self._readers(address, None)}
        return [None] if None in found else list(found)

    def connected(self, address: Address, customer_id: UUID | None = None) -> bool:
        """
        whether anyone follows this address's stream now, in this process.

        :param address: the recipient
        :ptype address: Address
        :param customer_id: counting only streams that take this tenant's events, or ``None`` for any
        :ptype customer_id: UUID | None
        :return: whether
        :rtype: bool
        """
        return bool(self._readers(address, customer_id))

    def addresses(self) -> list[Address]:
        """
        everyone whose stream is open in this process.

        :return: the addresses
        :rtype: list[Address]
        """
        return [Address.parse(key) for key in self._subscribers]

    def confirms(self, address: Address, customer_id: UUID | None = None) -> bool:
        """
        whether any of this address's open streams says when it has a copy.

        :param address: the recipient
        :ptype address: Address
        :param customer_id: counting only streams that take this tenant's events, or ``None`` for any
        :ptype customer_id: UUID | None
        :return: whether
        :rtype: bool
        """
        return any(sub.confirms for sub in self._readers(address, customer_id))

    def has_room(self, address: Address, customer_id: UUID | None = None) -> bool:
        """
        whether an open stream of this address can hold another event without dropping one.

        :param address: the recipient
        :ptype address: Address
        :param customer_id: counting only streams that take this tenant's events, or ``None`` for any
        :ptype customer_id: UUID | None
        :return: whether; ``False`` when nobody is connected
        :rtype: bool
        """
        return any(len(sub.held) < _STREAM_HOLDS for sub in self._readers(address, customer_id))

    def wake(self, address: Address) -> None:
        """
        have this address's open streams look for rows now.

        :param address: the recipient
        :ptype address: Address
        :return: nothing
        :rtype: None
        """
        for sub in self._subscribers.get(str(address), ()):
            sub.look = True
            sub.stirred.set()

    @contextmanager
    def _subscribed(self, address: Address, *, confirms: bool, customer_id: UUID | None) -> Iterator[_Subscriber]:
        sub = _Subscriber(confirms=confirms, customer_id=customer_id)
        key = str(address)
        self._subscribers = with_entry(self._subscribers, key, self._subscribers.get(key, frozenset()) | {sub})
        try:
            yield sub
        finally:
            subs = self._subscribers.get(key, frozenset()) - {sub}
            self._subscribers = (
                with_entry(self._subscribers, key, subs) if subs else without_entry(self._subscribers, key)
            )

    def _push(self, address: Address, body: dict[str, Any], customer_id: UUID) -> bool:
        subs = self._readers(address, customer_id)
        for sub in subs:
            sub.held = (*sub.held, body)[-_STREAM_HOLDS:]
            sub.stirred.set()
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
        return self._push(delivery.recipient, delivery_body(request, delivery), delivery.customer_id)

    async def notify(self, notice: Notice) -> bool:
        """
        push a notice to the asker's open streams.

        :param notice: the notice
        :ptype notice: Notice
        :return: whether anyone was connected
        :rtype: bool
        """
        return self._push(notice.to, notice_body(notice), notice.request.customer_id)

    async def follow(
        self,
        address: Address,
        *,
        on_open: Callable[[], Any] | None = None,
        look: Callable[[], Awaitable[object]] | None = None,
        confirms: bool = False,
        customer_id: UUID | None = None,
    ) -> AsyncGenerator[dict[str, Any] | None]:
        """
        follow one recipient's stream: each delivery and notice as it comes, ``None`` as a keep-alive.

        :param address: the recipient following
        :ptype address: Address
        :param on_open: called once the stream is open
        :ptype on_open: Callable[[], Any] | None
        :param look: pushes the recipient's waiting rows here (a sender's sweep of it). called as the stream opens,
            at each :meth:`wake`, and every ``look_every`` seconds; one that fails is tried again at the next
        :ptype look: Callable[[], Awaitable[object]] | None
        :param confirms: whether the reader says when it has a copy; its copies are marked sent only then
        :ptype confirms: bool
        :param customer_id: the tenant the reader proved, whose events alone it is given; ``None`` for every tenant's
        :ptype customer_id: UUID | None
        :return: the events
        :rtype: AsyncGenerator[dict[str, Any] | None]
        """
        clock = asyncio.get_running_loop().time
        with self._subscribed(address, confirms=confirms, customer_id=customer_id) as sub:
            if on_open is not None:
                opened = on_open()
                if asyncio.iscoroutine(opened):
                    await opened
            next_look = next_beat = clock() + self._heartbeat
            while True:
                if look is not None and (sub.look or clock() >= next_look):
                    sub.look = False
                    try:
                        await look()
                    except Exception as exc:  # noqa: BLE001 -- the stream stays open and looks again
                        contain(
                            exc,
                            log=log,
                            what="a stream could not look for its deliveries; it looks again",
                            extra={"address": str(address)},
                        )
                    next_look = clock() + self._look_every
                if sub.held:
                    first, sub.held = sub.held[0], sub.held[1:]
                    yield first
                    next_beat = clock() + self._heartbeat
                    continue
                if clock() >= next_beat:
                    yield None
                    next_beat = clock() + self._heartbeat
                    continue
                sub.stirred.clear()
                if sub.look and look is not None:  # asked while it looked
                    continue
                until = next_beat if look is None else min(next_beat, next_look)
                try:
                    async with asyncio.timeout_at(until):
                        await sub.stirred.wait()
                except TimeoutError:
                    pass  # NOSILENT: a beat or a look fell due, which the loop's next turn sees to


register_channel(StreamChannel.name, StreamChannel)
