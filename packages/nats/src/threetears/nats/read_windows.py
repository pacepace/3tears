"""how many bytes a client's change log reads may leave unread on the server at once: the read windows gate.

**Why.** Cobalt dev, 2026-12-16 11:35:39Z: "Slow Consumer Detected: MaxPending of 67108864 Exceeded" cut both reports
pods. The server cuts a connection once the bytes it holds for it unread pass its ``max_pending`` (nats-server v2.14.2
``client.go`` ``queueOutbound``: ``c.out.pb > c.out.mp``; ``const.go`` ``MAX_PENDING_SIZE`` 64 MiB, the default, which
cobalt runs). That limit is one per CONNECTION, and every subscription on it counts: each read, each key watch, each
request's reply. A read's consumer is flow controlled (:meth:`~threetears.nats.NatsChangeLog.records_after`), so the
server holds at most its window unread for it -- ``consumer.go`` ``setMaxPendingBytes``: ``JsFlowControlMaxPending``
(32 MiB) / 16 = 2 MiB at first, doubling on each answered flow control request (``processFlowControl``) up to 32 MiB,
fixed by the server: a consumer's config cannot set it. One read stays under the cut; two big reads at once reach
64 MiB, and the connection's other traffic pushes them past it. Every watch on the connection then reconnects (on
dev, that hung moves).

**What the gate does.** The one thing a client controls is when it answers a flow control request: the server sends
no more past the window until it is answered, and each answer doubles the window. So every read holds a NARROW
window (2 MiB, the server's first) from its start to its end, and answers its first flow control request -- which
would grow the window -- only once it holds the WIDE window (the rest, up to 32 MiB). The narrow windows are a pool
of slots, the wide window is one; together they stay under the server's limit less a quarter kept for the
connection's other traffic (key watches, requests, and the one message each consumer may send past its window).
A read waiting for the wide window holds only its narrow one, and the wide window's holder never waits on the gate,
so no read waits on another that waits on it.

**Why a gate, not a second connection** (the owner's ask, 2026-12-16). A read of a key's ~64-record tail -- the
common read on election night since the full's quiet check reads the durable list first -- ends before its first
flow control request (sent past half its 2 MiB window), so it takes a narrow slot for its few milliseconds and never
waits on a big read. Only a read past 1 MiB asks for the wide window, and big reads then run one at a time: the
second waits for the first, ~64 MiB at the read's own pace, with its 2 MiB already read. A dedicated connection for
big reads would let two run at once but needs its own sign-in, credential renewal and reconnect handling, and two big
reads on it would still need this gate to keep it under the same limit.

Owned by :class:`~threetears.nats.NatsClient` (:attr:`~threetears.nats.NatsClient.read_windows`): a coordination
object of asyncio semaphores, never a shared table. Every wait is bounded: one past
:data:`_READ_WINDOW_SAY_SECONDS` is logged, one past :data:`_READ_WINDOW_WAIT_SECONDS` raises
:class:`ReadWindowWaitError`.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Final

from threetears.observe import get_logger

from threetears.nats.errors import ReadWindowWaitError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

__all__ = [
    "SERVER_MAX_PENDING_BYTES",
    "ReadWindow",
    "ReadWindows",
]

log = get_logger(__name__)

_MIB: Final = 1024 * 1024

#: the bytes the server holds unread for one connection before it cuts it as a slow consumer. The server's INFO does
#: not say it (nats-server v2.14.2 ``server.go`` ``Info``: no max_pending), so a client is told it, and this is the
#: server's default (``const.go`` ``MAX_PENDING_SIZE``), the "MaxPending of 67108864" cobalt's cut named
SERVER_MAX_PENDING_BYTES: Final = 64 * _MIB

#: a flow controlled consumer's first window and its largest (nats-server v2.14.2 ``consumer.go``:
#: ``JsFlowControlMaxPending`` 32 MiB, the first window a sixteenth of it, doubled on each answered request)
_FLOW_CONTROL_MAX_WINDOW_BYTES: Final = 32 * _MIB
_FLOW_CONTROL_FIRST_WINDOW_BYTES: Final = _FLOW_CONTROL_MAX_WINDOW_BYTES // 16

#: the share of the server's limit kept for the connection's other traffic: its key watches, its requests' replies,
#: and the one message each consumer may send past its window (the server sends while its unanswered bytes are at most
#: the window, so the last message can cross it)
_OTHER_TRAFFIC_SHARE: Final = 4

#: a wait for a window this long is logged, once per wait, naming what holds the windows
_READ_WINDOW_SAY_SECONDS: Final = 10.0

#: a wait for a window this long raises :class:`ReadWindowWaitError`. A wait is behind reads that each move at least
#: a record a heartbeat or fail (three heartbeats, 15 s, and at most the read's deadline,
#: :meth:`~threetears.nats.NatsChangeLog.records_after`), and the wide window's holder reads ~64 MiB at most at a pod's pace: seconds on dev. Two minutes is a read that is
#: not moving, said loudly rather than waited on
_READ_WINDOW_WAIT_SECONDS: Final = 120.0


class ReadWindows:
    """the read windows of one client's connection: narrow slots for every read, one wide window for a big one.

    :param server_max_pending: the bytes the server holds unread for one connection before it cuts it
        (:data:`SERVER_MAX_PENDING_BYTES` unless the server is configured otherwise)
    :ptype server_max_pending: int
    :param say_after_seconds: a wait for a window this long is logged (:data:`_READ_WINDOW_SAY_SECONDS`)
    :ptype say_after_seconds: float
    :param give_up_after_seconds: a wait for a window this long raises (:data:`_READ_WINDOW_WAIT_SECONDS`)
    :ptype give_up_after_seconds: float
    :raises ValueError: when the limit leaves no room for the wide window and one narrow one beside the connection's
        other traffic: no read could then be bounded under it
    """

    __slots__ = (
        "_give_up_after",
        "_narrow",
        "_narrow_slots",
        "_reads",
        "_say_after",
        "_server_max_pending",
        "_wide",
        "_wide_held_by",
    )

    def __init__(
        self,
        server_max_pending: int = SERVER_MAX_PENDING_BYTES,
        *,
        say_after_seconds: float = _READ_WINDOW_SAY_SECONDS,
        give_up_after_seconds: float = _READ_WINDOW_WAIT_SECONDS,
    ) -> None:
        budget = server_max_pending - server_max_pending // _OTHER_TRAFFIC_SHARE
        slots = (budget - (_FLOW_CONTROL_MAX_WINDOW_BYTES - _FLOW_CONTROL_FIRST_WINDOW_BYTES)) // (
            _FLOW_CONTROL_FIRST_WINDOW_BYTES
        )
        if slots < 1:
            raise ValueError(
                f"a server max_pending of {server_max_pending} bytes leaves no room for one change log read: a read's "
                f"widest flow control window is {_FLOW_CONTROL_MAX_WINDOW_BYTES} bytes, and a quarter of the limit is "
                "kept for the connection's other traffic; the limit must be at least "
                f"{-(-_FLOW_CONTROL_MAX_WINDOW_BYTES * _OTHER_TRAFFIC_SHARE // (_OTHER_TRAFFIC_SHARE - 1))} bytes"
            )
        self._server_max_pending = server_max_pending
        self._say_after = say_after_seconds
        self._give_up_after = give_up_after_seconds
        self._narrow_slots = slots
        self._narrow = asyncio.Semaphore(slots)
        self._wide = asyncio.Semaphore(1)
        # what the log line of a long wait names: the read holding the wide window, and how many reads are open
        self._wide_held_by: str | None = None
        self._reads = 0

    @property
    def narrow_slots(self) -> int:
        """how many reads may hold a narrow window at once.

        :return: the count
        :rtype: int
        """
        return self._narrow_slots

    @property
    def most_unread_bytes(self) -> int:
        """the most bytes the client's reads may leave unread on the server together: every narrow window, and the
        wide one's growth past its holder's narrow window.

        :return: the bytes, under the server's limit by at least a quarter of it
        :rtype: int
        """
        return (
            self._narrow_slots * _FLOW_CONTROL_FIRST_WINDOW_BYTES
            + _FLOW_CONTROL_MAX_WINDOW_BYTES
            - _FLOW_CONTROL_FIRST_WINDOW_BYTES
        )

    @asynccontextmanager
    async def read(self, what: str) -> AsyncIterator[ReadWindow]:
        """hold a narrow window for one read, from before its first consumer to after its last.

        :param what: the read, for the log line and the error of a long wait
        :ptype what: str
        :return: the read's window; the wide window, when it takes it, is handed back with it
        :rtype: AsyncIterator[ReadWindow]
        :raises ReadWindowWaitError: when no narrow window came free within :data:`_READ_WINDOW_WAIT_SECONDS`
        """
        await self._acquire(self._narrow, what=what, window="a narrow read window")
        self._reads += 1
        window = ReadWindow(what, widen=self._widen, narrowed=self._narrowed)
        try:
            yield window
        finally:
            self._reads -= 1
            window.release()
            self._narrow.release()

    async def _widen(self, what: str) -> None:
        """take the wide window for the read ``what``.

        :param what: the read
        :ptype what: str
        :return: nothing
        :rtype: None
        :raises ReadWindowWaitError: when it did not come free within :data:`_READ_WINDOW_WAIT_SECONDS`
        """
        await self._acquire(self._wide, what=what, window="the wide read window")
        self._wide_held_by = what

    def _narrowed(self) -> None:
        """hand the wide window back.

        :return: nothing
        :rtype: None
        """
        self._wide_held_by = None
        self._wide.release()

    async def _acquire(self, semaphore: asyncio.Semaphore, *, what: str, window: str) -> None:
        """take one of ``semaphore``'s windows, saying so past :data:`_READ_WINDOW_SAY_SECONDS` and raising past
        :data:`_READ_WINDOW_WAIT_SECONDS`.

        :param semaphore: the narrow slots, or the wide window
        :ptype semaphore: asyncio.Semaphore
        :param what: the read waiting
        :ptype what: str
        :param window: which window, for the log line and the error
        :ptype window: str
        :return: nothing
        :rtype: None
        :raises ReadWindowWaitError: when none came free in time
        """
        started = time.monotonic()
        try:
            async with asyncio.timeout(self._say_after):
                await semaphore.acquire()
            return
        except TimeoutError:
            # NOSILENT: logged; the wait goes on to its bound, then raises
            log.warning(
                "change log read %s has waited %.0fs for %s on its connection: %d reads open, %d narrow windows, "
                "the wide one held by %s",
                what,
                self._say_after,
                window,
                self._reads,
                self._narrow_slots,
                self._wide_held_by or "no read",
                extra={"extra_data": {"read": what, "window": window, "reads_open": self._reads}},
            )
        try:
            async with asyncio.timeout(self._give_up_after - (time.monotonic() - started)):
                await semaphore.acquire()
        except TimeoutError as exc:
            raise ReadWindowWaitError(
                f"change log read {what} waited {self._give_up_after:.0f}s for {window} on its connection and "
                f"none came free: {self._reads} reads open, {self._narrow_slots} narrow windows, the wide one held by "
                f"{self._wide_held_by or 'no read'}"
            ) from exc


class ReadWindow:
    """one read's hold on its client's read windows: narrow from the start, wide once :meth:`widen` returns.

    Made only by :meth:`ReadWindows.read`, which hands back whatever it holds when the read ends.

    :param what: the read
    :ptype what: str
    :param widen: takes the client's wide window for the read named
    :ptype widen: Callable[[str], Awaitable[None]]
    :param narrowed: hands the wide window back
    :ptype narrowed: Callable[[], None]
    """

    __slots__ = ("_narrowed", "_what", "_wide", "_widen")

    def __init__(self, what: str, *, widen: Callable[[str], Awaitable[None]], narrowed: Callable[[], None]) -> None:
        self._what = what
        self._widen = widen
        self._narrowed = narrowed
        self._wide = False

    @property
    def wide(self) -> bool:
        """whether the read holds the wide window.

        :return: ``True`` once :meth:`widen` has returned, until the read ends
        :rtype: bool
        """
        return self._wide

    async def widen(self) -> bool:
        """hold the wide window, before answering a flow control request: an answer doubles the consumer's window.

        :return: ``True`` when this call took it (perhaps after a wait); ``False`` when the read already held it
        :rtype: bool
        :raises ReadWindowWaitError: when it did not come free within :data:`_READ_WINDOW_WAIT_SECONDS`
        """
        if self._wide:
            return False
        await self._widen(self._what)
        self._wide = True
        return True

    def release(self) -> None:
        """hand the wide window back, if held.

        :return: nothing
        :rtype: None
        """
        if self._wide:
            self._wide = False
            self._narrowed()
