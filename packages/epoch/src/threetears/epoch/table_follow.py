"""follow tables' write generations, one supervised key watch per table, for as long as a process runs.

A registry that follows a table keeps a mark of the generations it has heard every row of, and
applies the change record of each advance the epoch bucket shows it did not hear -- evicting exactly
those rows from its L1, its scans and every cache derived from the table (epoch-task-06). :func:`~threetears.epoch.generation_tick.follow_generation_key`
is one such watch; it ends when its connection closes and fails when the bucket cannot be reached,
and a table left followed with no watch has nothing to judge its mark.

:class:`TableFollower` runs one watch per table as a task, and starts a watch again when one ends
or fails, after a delay that doubles with each consecutive failure up to a cap and resets when a
watch is pushed a value. A restarted watch is first pushed the key's latest value, so an advance
missed while it was down is judged then. The delay is about the watch's liveness, not an age on any
cached value: nothing cached here expires. Each table's :class:`WatchHealth` is readable, so a
caller can report a follower whose watches keep failing, and the follower tells the registry
whether each table's watch is running (``CollectionRegistry.watched_by``), which is what a cache
derived from the table reads before it serves what it holds.

**One call for a consumer: :func:`follow_tables`.** It follows any tables on a registry and returns
the follower, started. A cache that must also be bound to the tables' row broadcasts has its own
call that does both (``threetears.agent.acl.generation_follow`` for the access tables).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from types import MappingProxyType
from typing import Any, Final, Protocol, runtime_checkable

from threetears.core.collections.epoch_change import (
    EpochChange,
    EpochChangeReader,
    EpochLogExtent,
    EpochQuiet,
    EpochWalk,
    LogRestoring,
    read_changes,
    walk_by_count,
)
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.collections.registry import OWED_FILE_WAIT, CollectionRegistry
from threetears.observe import contain, get_logger

from threetears.epoch.generation_tick import (
    DEFAULT_BROADCAST_GRACE,
    GenerationWatcher,
    QuietReader,
    follow_generation_key,
    quiet_marks_tick,
    quiet_pass_interval,
)

__all__ = [
    "DEFAULT_STOP_TIMEOUT",
    "DEFAULT_WATCH_RESTART_DELAY",
    "MAX_WATCH_RESTART_DELAY",
    "TableFollower",
    "WatchHealth",
    "follow_l2_kept_tables",
    "follow_tables",
]

log = get_logger(__name__)

#: how long a watch that ended or failed for the first time in a row waits before it starts again
DEFAULT_WATCH_RESTART_DELAY: Final = timedelta(seconds=1)

#: the longest a failing watch waits between attempts, however many times in a row it has failed
MAX_WATCH_RESTART_DELAY: Final = timedelta(seconds=60)

#: the longest :meth:`TableFollower.stop` waits for its cancelled watches to end; a shutdown
#: never waits on a watch that will not stop
DEFAULT_STOP_TIMEOUT: Final = timedelta(seconds=5)


def _reader_closed(reader: object) -> bool:
    """whether the watcher says its connection is closed, so no watch can ever deliver again.

    :param reader: the watcher; one without a ``closed`` attribute is never closed
    :ptype reader: object
    :return: ``True`` once the watcher's connection is closed
    :rtype: bool
    """
    return getattr(reader, "closed", False) is True


#: why a table can be behind and be brought up to date with no restart, whether or not a keeper restores a lost log: the
#: next pass reads the record again, or the table's owner or writer puts the file there
_ENDS_BY_ITSELF: Final[frozenset[str]] = frozenset({"record_unreadable", OWED_FILE_WAIT, "restored"})


@runtime_checkable
class _TellsOpen(Protocol):
    """a watcher that says whether a table's watch could be pushed a value now: a quiet table's is pushed none."""

    def watch_open(self, table_name: str) -> bool:
        """whether NATS took the consumer of the table's running watch."""
        ...


@runtime_checkable
class _TellsConsumerChange(Protocol):
    """a watcher that says when a watch of it lost its consumer or has one again: the log may be gone, or another one."""

    def tell_consumer_change(self, tell: Callable[[], None]) -> Callable[[], None]:
        """call ``tell`` each time, until what this returns is called."""
        ...


@dataclass
class WatchHealth:
    """one table's watch, as its follower last saw it.

    :ivar consecutive_failures: watches that ended or failed in a row since the last push, or since the last pass that
        judged the table while its watch ran; ``0`` while the watch is pushed values
    :ivar pushes: values the watch has been pushed since the follower started
    :ivar last_error: the last failure's description, or ``None``
    :ivar judged: whether a pass read where the log stands for the table while its watch was open. A watch is pushed
        nothing of a table the log holds no epoch of, so a push alone cannot say that such a table is followed
    """

    consecutive_failures: int = 0
    pushes: int = 0
    last_error: str | None = None
    judged: bool = False

    @property
    def healthy(self) -> bool:
        """whether the watch has been pushed a value, or its table was judged by a pass, since it last failed.

        :return: ``True`` when it has, ``False`` while it is failing or neither happened yet
        :rtype: bool
        """
        return self.consecutive_failures == 0 and (self.pushes > 0 or self.judged)


class _ObservedWatcher:
    """a generation watcher that records each push on the table's health."""

    def __init__(self, inner: GenerationWatcher, health: dict[str, WatchHealth]) -> None:
        self._inner = inner
        self._health = health

    async def watch(self, table_name: str) -> AsyncGenerator[str | None]:
        """pass the inner watch's values on, recording each one.

        :param table_name: the table
        :ptype table_name: str
        :return: the generations
        :rtype: AsyncGenerator[str | None]
        """
        health = self._health[table_name]
        generations = self._inner.watch(table_name)
        try:
            async for token in generations:
                health.pushes += 1
                health.consecutive_failures = 0
                yield token
        finally:
            await generations.aclose()

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        """the change record of one epoch, read through the watcher this wraps when it reads them.

        :param table_name: the table
        :ptype table_name: str
        :param token: the generation that epoch's advance wrote
        :ptype token: str
        :return: the record; ``None`` when the wrapped watcher reads none, so the follower is behind
        :rtype: EpochChange | None
        """
        if isinstance(self._inner, EpochChangeReader):
            return await self._inner.change(table_name, token)
        return None

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        """the change records of some epochs, read together through the watcher this wraps when it reads them.

        :param table_name: the table
        :ptype table_name: str
        :param tokens: the epochs
        :ptype tokens: Sequence[str]
        :return: each epoch's record in the order asked; all ``None`` when the wrapped watcher reads none
        :rtype: tuple[EpochChange | None, ...]
        """
        if isinstance(self._inner, EpochChangeReader):
            return await read_changes(self._inner, table_name, tokens)
        return (None,) * len(tokens)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        """the epochs of a table since a mark, read through the watcher this wraps when it reads them.

        :param table_name: the table
        :ptype table_name: str
        :param after: the mark
        :ptype after: str
        :param upto: the generation read
        :ptype upto: str
        :return: the walk; an incomplete empty one when the wrapped watcher reads none
        :rtype: EpochWalk
        """
        if isinstance(self._inner, EpochChangeReader):
            return await self._inner.changes_after(table_name, after, upto)
        return EpochWalk(changes=(), complete=False, first_missing=upto)

    async def continues(self, incarnation: str) -> tuple[str, int | None] | LogRestoring | None:
        """the lost log a restored one continues, read through the watcher this wraps when it can say.

        :param incarnation: the log's incarnation
        :ptype incarnation: str
        :return: the lost incarnation and the sequence its notes cover it from; :class:`LogRestoring` while it is
            still being restored; ``None`` when none or unknown
        :rtype: tuple[str, int | None] | LogRestoring | None
        """
        if isinstance(self._inner, EpochLogExtent):
            return await self._inner.continues(incarnation)
        return None

    async def quiet_after(self, table_name: str, mark: str) -> EpochQuiet:
        """what the wrapped watcher's log vouches for after a mark; nothing when it cannot say.

        :param table_name: the table
        :ptype table_name: str
        :param mark: the follower's mark
        :ptype mark: str
        :return: the log's answer
        :rtype: EpochQuiet
        """
        if isinstance(self._inner, EpochLogExtent):
            return await self._inner.quiet_after(table_name, mark)
        return EpochQuiet(through=None)


class TableFollower:
    """one supervised generation-key watch per table, on one registry.

    :param registry: the registry that follows the tables; its invalidation listener must be
        running, since it is what hears the rows a watch judges against
    :ptype registry: CollectionRegistry
    :param reader: reads and watches the epoch bucket
    :ptype reader: GenerationWatcher
    :param tables: the tables to follow
    :ptype tables: Sequence[str]
    :param grace: how long a watch waits for an advance's rows before judging them missed
    :ptype grace: timedelta
    :param restart_delay: how long a watch waits after its first failure in a row; doubled after
        each further one, up to ``max_restart_delay``
    :ptype restart_delay: timedelta
    :param max_restart_delay: the longest wait between attempts
    :ptype max_restart_delay: timedelta
    :param stop_timeout: how long :meth:`stop` waits for the cancelled watches to end
    :ptype stop_timeout: timedelta

    A watch whose connection is closed (the watcher's ``closed``) stops instead of starting again:
    the client is shutting down, and a retry loop against it would keep the process alive.

    **A quiet table never ages out.** A watch is pushed only when its table is written, so a table
    nobody writes would keep its mark while the change log's retention moves past it, and then be judged
    behind (``aged_out``) for a stretch in which nothing happened. Where the reader can read the log's
    head (:class:`~threetears.epoch.generation_tick.QuietReader`, as
    :class:`~threetears.epoch.generation.EpochGenerationReader` does), the follower also runs one quiet
    pass for all its tables (:func:`~threetears.epoch.generation_tick.quiet_marks_tick`) as soon as it starts
    and then every :func:`~threetears.epoch.generation_tick.quiet_pass_interval`, a fraction of the log's own
    retention. The pass at start sights a table the log holds no epoch of, which its watch is never pushed.
    Each pass reads only NATS, moves each quiet table's mark to the log's head, and catches up any table the log
    holds an unapplied epoch of through the ordinary walk.
    """

    def __init__(
        self,
        registry: CollectionRegistry,
        reader: GenerationWatcher,
        tables: Sequence[str],
        *,
        grace: timedelta = DEFAULT_BROADCAST_GRACE,
        restart_delay: timedelta = DEFAULT_WATCH_RESTART_DELAY,
        max_restart_delay: timedelta = MAX_WATCH_RESTART_DELAY,
        stop_timeout: timedelta = DEFAULT_STOP_TIMEOUT,
    ) -> None:
        """capture what to follow; no I/O.

        :return: nothing
        :rtype: None
        """
        self._registry = registry
        self._tables = tuple(tables)
        self._grace = grace
        self._restart_delay = restart_delay
        self._max_restart_delay = max_restart_delay
        self._stop_timeout = stop_timeout
        # whether the last pass found no change log, or one that lost what it held
        self._log_lost = False
        self._not_told: Callable[[], None] | None = None
        self._health = {table: WatchHealth() for table in self._tables}
        self._source = reader
        self._reader = _ObservedWatcher(reader, self._health)
        self._tasks: list[asyncio.Task[None]] = []
        # the tables whose watch runs now, and the attempt it is: what a pass began beside. Replaced whole
        self._attempts: Mapping[str, int] = MappingProxyType({})
        # set when a watch fails, so that the pass that proves it again does not wait out the quiet interval
        self._unproven = asyncio.Event()
        # set when a watch lost its consumer or has one again, so that a pass looks at the log at once
        self._consumer_changed = asyncio.Event()
        # table -> what this follower registered with the registry, withdrawn by stop(); replaced whole
        self._watching_by_table: Mapping[str, Callable[[], bool]] = MappingProxyType({})

    @property
    def running(self) -> bool:
        """whether the watches are running.

        :return: ``True`` between :meth:`start` and :meth:`stop`
        :rtype: bool
        """
        return bool(self._tasks)

    @property
    def health(self) -> dict[str, WatchHealth]:
        """each table's watch, as last seen.

        :return: table to its health; a copy
        :rtype: dict[str, WatchHealth]
        """
        return {table: replace(health) for table, health in self._health.items()}

    @property
    def watching(self) -> bool:
        """whether the watches are running and none is failing now.

        Weaker than :attr:`healthy`: a watch on a key never written is pushed nothing, and is still
        watching. What a cache that may serve held answers needs: a watch that is running judges every
        advance it is pushed, its first push included, which is the key's latest. A table the registry
        is behind on (an epoch whose record could not be read) stays served: behind is said through
        the registry's log, counter and gauge, never by withdrawing a cache.

        :return: ``True`` when every table's watch is running with no failure since its last push
        :rtype: bool
        """
        return self.running and all(h.consecutive_failures == 0 for h in self._health.values())

    def why_not_watching(self) -> str | None:
        """why :attr:`watching` is ``False`` now, naming each table whose watch is failing; read from memory only.

        :return: ``None`` while :attr:`watching`; else a short reason naming the tables
        :rtype: str | None
        """
        if not self.running:
            return f"the watches of {', '.join(self._tables)} are not running (the follower is not started)"
        failing = [
            f"watch of {table} not running ({h.consecutive_failures} failures in a row: {h.last_error})"
            for table, h in self._health.items()
            if h.consecutive_failures
        ]
        return "; ".join(failing) or None

    def _table_watching(self, table: str) -> bool:
        """whether ``table``'s watch is running with no failure since its last push.

        :param table: the table
        :ptype table: str
        :return: ``True`` while the watch can judge the table
        :rtype: bool
        """
        return self.running and self._health[table].consecutive_failures == 0

    @property
    def healthy(self) -> bool:
        """whether every table's watch is running, and was pushed a value or judged by a pass since it last failed.

        True of a table nobody ever wrote, once a pass read that the log holds nothing of it: an empty log is a place
        to follow from.

        :return: ``True`` when the follower can judge every table it follows
        :rtype: bool
        """
        return self.running and all(h.healthy for h in self._health.values())

    @property
    def needs_restart(self) -> str | None:
        """why only a restart of this process brings it up to date, where nothing restores a lost change log.

        The change log was lost, or a table is behind for a reason that no later pass ends. What was missed cannot be
        named then, and the tables go on being served as they are held. A process whose stale rows are a danger, such
        as who may do what, ends when this says so and is started again: it holds nothing then, and follows from the
        log's head. In a deployment whose log keeper restores the log, most of these end without a restart.

        :return: the reason, or ``None``
        :rtype: str | None
        """
        if not self.running:
            return None
        if self._log_lost:
            return "the change log was lost, and with it whatever was not heard of"
        for table in self._tables:
            reason = self._registry.behind_reason(table)
            if reason is not None and reason not in _ENDS_BY_ITSELF:
                return f"behind on {table}: {reason}"
        return None

    def start(self) -> None:
        """follow every table on the registry now and start its watch; a no-op while running.

        Each table is followed before its watch's first push, so a row heard in between counts.

        :return: nothing
        :rtype: None
        :raises RuntimeError: when the registry's invalidation listener is not running
        """
        if self._tasks:
            return
        if not self._registry.invalidation_listener_running:
            raise RuntimeError(
                "a table follower needs the registry's invalidation listener running first: it "
                "hears the rows each watch judges against, and an advance judged without them reads as missed"
            )
        # every table followed first, then one watch task each: start() does not yield, so no watch is
        # pushed a value before its table is followed. The tasks are a fixed set, one per table, held to
        # be stopped -- nothing is accumulated or flushed
        # what a cache derived from each table reads to know whether it may serve what it holds
        self._watching_by_table = MappingProxyType(
            {table: functools.partial(self._table_watching, table) for table in self._tables}
        )
        for table in self._tables:
            self._registry.follow_generation(table)
            self._registry.watched_by(table, self._watching_by_table[table])
        if isinstance(self._source, _TellsConsumerChange):
            self._not_told = self._source.tell_consumer_change(self._look_again)
        if not (isinstance(self._source, QuietReader) and isinstance(self._source, _TellsOpen)):
            log.info(
                "the follower's reader cannot say how far the change log goes or whether its watches are open, so a table "
                "counts as followed only once a write of it was pushed",
                extra={"extra_data": {"tables": self._tables, "reader": type(self._source).__name__}},
            )
        # one quiet pass for every table, where the reader can read the log's head
        quiet = (
            [asyncio.create_task(self._run_quiet_passes(self._source), name="generation-quiet-pass")]
            if isinstance(self._source, QuietReader)
            else []
        )
        self._tasks = [
            *(asyncio.create_task(self._watch(table), name=f"follow-generation:{table}") for table in self._tables),
            *quiet,
        ]
        log.info("following tables' write generations", extra={"extra_data": {"tables": self._tables}})

    async def stop(self) -> None:
        """cancel every watch and wait, at most ``stop_timeout``, for them to end. Idempotent.

        A watch that does not end in time is left cancelled and logged: a shutdown never waits on
        it. A cancellation of ``stop`` itself propagates.

        :return: nothing
        :rtype: None
        """
        tasks, self._tasks = self._tasks, []
        if self._not_told is not None:
            self._not_told()
            self._not_told = None
        watching_by_table, self._watching_by_table = self._watching_by_table, MappingProxyType({})
        for table, watching in watching_by_table.items():
            self._registry.not_watched_by(table, watching)
        for task in tasks:
            task.cancel()
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=self._stop_timeout.total_seconds())
            if pending:
                log.warning(
                    "write-generation watches did not end within the stop bound; left cancelled",
                    extra={
                        "extra_data": {
                            "tables": sorted(task.get_name() for task in pending),
                            "stop_timeout_seconds": self._stop_timeout.total_seconds(),
                        }
                    },
                )

    def _look_again(self) -> None:
        """have a pass look at the log now, whatever it waits for.

        :return: nothing
        :rtype: None
        """
        self._unproven.set()
        self._consumer_changed.set()

    def _delay_after(self, failures: int) -> float:
        """the wait before the next attempt, after ``failures`` failures in a row.

        :param failures: consecutive failures, at least one
        :ptype failures: int
        :return: seconds
        :rtype: float
        """
        doubled: float = self._restart_delay.total_seconds() * float(2 ** min(failures - 1, 30))
        return min(doubled, self._max_restart_delay.total_seconds())

    async def _watch(self, table: str) -> None:
        """watch one table's generation key until cancelled, starting the watch again when it ends.

        :param table: the table
        :ptype table: str
        :return: nothing; it ends only when cancelled
        :rtype: None
        """
        health = self._health[table]
        attempt = 0
        while True:
            attempt += 1
            self._attempts = MappingProxyType({**self._attempts, table: attempt})
            try:
                await follow_generation_key(self._registry, self._reader, table, grace=self._grace)
                health.last_error = "the watch ended"
            except asyncio.CancelledError:
                raise
            # prawduct:allow prawduct/broad-except -- a watch that fails for any reason is started again;
            # stopping would leave the table followed with nothing to judge its mark
            except Exception as exc:  # noqa: BLE001
                contain(exc, log=log, what="a write-generation watch failed", extra={"table": table})
                health.last_error = f"{type(exc).__name__}: {exc}"
            health.consecutive_failures += 1
            health.judged = False
            self._attempts = MappingProxyType({each: n for each, n in self._attempts.items() if each != table})
            self._unproven.set()
            if _reader_closed(self._source):
                log.info(
                    "a write-generation watch stopped: its NATS connection is closed",
                    extra={"extra_data": {"table": table, "error": health.last_error}},
                )
                return
            delay = self._delay_after(health.consecutive_failures)
            log.warning(
                "a write-generation watch ended or failed; starting it again",
                extra={
                    "extra_data": {
                        "table": table,
                        "consecutive_failures": health.consecutive_failures,
                        "error": health.last_error,
                        "retry_in_seconds": delay,
                    }
                },
            )
            await asyncio.sleep(delay)

    async def _run_quiet_passes(self, reader: QuietReader) -> None:
        """run the quiet pass over the tables at once, then every pass interval, until cancelled.

        The first pass runs as soon as the watches are started, with no wait. Each pass reads the log's
        retention with it, so the next one follows the log's declared retention. While a table is not proven followed
        (:attr:`healthy`: the log could not be read, is not there yet, or a watch failed), the next pass runs after the
        wait of a failed watch instead, doubled up to its longest: never a tight retry, and never an interval of hours.
        So it does while the log is lost, and a pass runs at once when a watch loses its consumer and when it has one again:
        a log that was lost pushes nothing that would say so.
        Nothing is buffered: each pass reads the log and judges every table there and then.

        Why at once (owner's ruling 2026-12-16; cobalt dev: a fresh hub answered the access-shape prewarm 503 for
        about six hours after every start): a table with no epoch in the log -- never written, or every record
        aged out of the retention -- has nothing pushed by its watch, so it is never sighted and stays unstamped
        until a pass sights it at ``<incarnation>:0``. The first pass used to wait a whole interval (the log's
        retention over four, six hours on a 24 h log).

        Reads per pass, for a follower of N tables: one read of the log's state, then one keyed read per table
        of its newest epoch (``EpochGenerationReader.newest_epochs``: a direct get of each key's last record), all
        from NATS; never a scan of the log and never L3. A table the log holds an unapplied epoch of is walked
        from its mark as any catch-up is. Nothing here grows with viewers.

        :param reader: reads the change log
        :ptype reader: QuietReader
        :return: nothing; it ends only when cancelled
        :rtype: None
        """
        # until a pass reads the log's own retention, the retention a source declares by default sets the interval
        interval = quiet_pass_interval(None)
        unproven = 0
        while True:
            self._unproven.clear()
            self._consumer_changed.clear()
            beside = self._attempts
            found = True
            try:
                done = await quiet_marks_tick(self._registry, reader, self._tables)
                interval, found = done.interval, done.log_found
                self._log_lost = not found
                self._judged(beside, done.behind)
            except asyncio.CancelledError:
                raise
            # prawduct:allow prawduct/broad-except -- a failed pass is run again; stopping would leave quiet tables to age out
            except Exception as exc:  # noqa: BLE001
                found = False
                contain(
                    exc,
                    log=log,
                    what="a quiet pass failed; tables it did not sight stay unstamped until the next one",
                    level="error",
                )
            if found and all(health.healthy for health in self._health.values()):
                unproven = 0
                # NOSILENT: the time simply passed, and the next pass is due
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._unproven.wait(), interval.total_seconds())
            if not found or not all(health.healthy for health in self._health.values()):
                unproven += 1
                # NOSILENT: the time simply passed, and the next pass is due
                with contextlib.suppress(TimeoutError):
                    delay = min(self._delay_after(unproven), interval.total_seconds())
                    await asyncio.wait_for(self._consumer_changed.wait(), delay)

    def _judged(self, beside: Mapping[str, int], behind: Sequence[str]) -> None:
        """note the tables a pass judged: each whose mark it found or took, and whose watch ran from before it to now
        with a consumer NATS took, so that what is written after the pass is pushed.

        :param beside: each running watch's attempt as the pass began
        :ptype beside: Mapping[str, int]
        :param behind: the tables the registry is behind on after it: not proven
        :ptype behind: Sequence[str]
        :return: nothing
        :rtype: None
        """
        marks = self._registry.generation_marks
        for table, attempt in beside.items():
            if self._attempts.get(table) != attempt or table in behind or marks.recorded(table) is None:
                continue
            health = self._health[table]
            if not (isinstance(self._source, _TellsOpen) and self._source.watch_open(table)):
                health.judged = False
                continue
            health.judged, health.consecutive_failures = True, 0


def follow_tables(
    registry: CollectionRegistry,
    reader: GenerationWatcher,
    tables: Sequence[str],
    *,
    grace: timedelta = DEFAULT_BROADCAST_GRACE,
    restart_delay: timedelta = DEFAULT_WATCH_RESTART_DELAY,
    max_restart_delay: timedelta = MAX_WATCH_RESTART_DELAY,
) -> TableFollower:
    """follow ``tables`` on ``registry`` by watching their generation keys, and return the follower, started.

    For tables whose derived caches live on the registry itself -- the visibility-scan cache
    (:meth:`~threetears.core.collections.registry.CollectionRegistry.scan_cache`), which serves an
    entry only while every table it depends on is followed this way. Stop the follower before the
    registry's invalidation listener.

    :param registry: the registry whose listener hears the rows, and which follows the tables
    :ptype registry: CollectionRegistry
    :param reader: reads and watches the epoch bucket
    :ptype reader: GenerationWatcher
    :param tables: the tables to follow
    :ptype tables: Sequence[str]
    :param grace: how long a watch waits for an advance's rows before judging them missed
    :ptype grace: timedelta
    :param restart_delay: a failing watch's first wait before it starts again
    :ptype restart_delay: timedelta
    :param max_restart_delay: the longest wait between a failing watch's attempts
    :ptype max_restart_delay: timedelta
    :return: the running follower
    :rtype: TableFollower
    :raises RuntimeError: when the registry's invalidation listener is not running
    """
    follower = TableFollower(
        registry,
        reader,
        tuple(tables),
        grace=grace,
        restart_delay=restart_delay,
        max_restart_delay=max_restart_delay,
    )
    follower.start()
    return follower


class _L2KeptGenerations:
    """watches, and reads the epochs of, the tables a registry keeps in L2 alone, through their collections.

    A table kept in L2 (``L2_WRITE_GENERATION``) keeps its generation, and each epoch's change record,
    beside its rows in the owner's scope. This hands a :class:`TableFollower` that table's generation key
    watch and its records, so a replica catches the table up on each advance pushed to it -- never on a
    timed pass.

    :param registry: the registry holding the collections
    :ptype registry: CollectionRegistry
    """

    def __init__(self, registry: CollectionRegistry) -> None:
        """capture the registry; no I/O.

        :param registry: the registry holding the collections
        :ptype registry: CollectionRegistry
        :return: nothing
        :rtype: None
        """
        self._registry = registry

    def _collection(self, table_name: str) -> Any:
        """the collection the registry holds for ``table_name``, which keeps its generation in L2.

        :param table_name: the table
        :ptype table_name: str
        :return: the collection
        :rtype: Any
        :raises GenerationUnavailableError: when the registry holds none that keeps it in L2
        """
        collection = self._registry.get_collection(table_name)
        if collection is None or not self._registry.generation_kept_in_l2(table_name):
            raise GenerationUnavailableError(f"{table_name!r} is no table this registry keeps in L2")
        return collection

    async def watch(self, table_name: str) -> AsyncGenerator[str | None]:
        """the table's generation as it stands, then each value it takes.

        :param table_name: the table
        :ptype table_name: str
        :return: the generations
        :rtype: AsyncGenerator[str | None]
        :raises GenerationUnavailableError: when the generation key cannot be watched
        """
        generations = self._collection(table_name).watch_l2_write_generation()
        try:
            async for token in generations:
                yield token
        finally:
            await generations.aclose()

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        """the change record of one epoch of the table, from beside its generation in L2.

        :param table_name: the table
        :ptype table_name: str
        :param token: the epoch
        :ptype token: str
        :return: the record, or ``None`` when L2 does not hold it
        :rtype: EpochChange | None
        """
        record: EpochChange | None = await self._collection(table_name).l2_epoch_change(table_name, token)
        return record

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        """the table's epochs since a mark: an L2-kept table numbers them one apart.

        :param table_name: the table
        :ptype table_name: str
        :param after: the mark
        :ptype after: str
        :param upto: the generation read
        :ptype upto: str
        :return: the walk
        :rtype: EpochWalk
        """
        return await walk_by_count(self, table_name, after, upto)


def follow_l2_kept_tables(
    registry: CollectionRegistry,
    *,
    grace: timedelta = DEFAULT_BROADCAST_GRACE,
    restart_delay: timedelta = DEFAULT_WATCH_RESTART_DELAY,
    max_restart_delay: timedelta = MAX_WATCH_RESTART_DELAY,
) -> TableFollower:
    """follow every table ``registry`` keeps in L2 by watching its generation key, and return the follower, started.

    The event-driven catch-up for ``L2_WRITE_GENERATION`` tables: each advance is pushed and its missed
    epochs applied as it lands, so no timed pass is needed. Register the collections first, and stop the
    follower before the registry's invalidation listener.

    :param registry: the registry holding the collections, whose listener hears their rows
    :ptype registry: CollectionRegistry
    :param grace: how long a watch waits for an advance's rows before walking its epochs
    :ptype grace: timedelta
    :param restart_delay: a failing watch's first wait before it starts again
    :ptype restart_delay: timedelta
    :param max_restart_delay: the longest wait between a failing watch's attempts
    :ptype max_restart_delay: timedelta
    :return: the running follower
    :rtype: TableFollower
    :raises RuntimeError: when the registry's invalidation listener is not running
    """
    return follow_tables(
        registry,
        _L2KeptGenerations(registry),
        registry.l2_kept_tables(),
        grace=grace,
        restart_delay=restart_delay,
        max_restart_delay=max_restart_delay,
    )
