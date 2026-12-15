"""Protocol-based configuration for 3tears core."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Protocol, runtime_checkable

__all__ = [
    "DEFAULT_BRIDGE_LOOP_START_TIMEOUT_SECONDS",
    "DEFAULT_COPY_QUERY_TIMEOUT_SECONDS",
    "DEFAULT_EGRESS_HEALTH_TIMEOUT_SECONDS",
    "DEFAULT_HTTP_TIMEOUT_SECONDS",
    "DEFAULT_L1_LEDGER_DRAIN_TIMEOUT_SECONDS",
    "DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS",
    "DEFAULT_POOL_CONNECT_TIMEOUT_SECONDS",
    "DEFAULT_POOL_STARTUP_TIMEOUT_SECONDS",
    "POOL_START_RETRY_FIRST_DELAY_SECONDS",
    "POOL_START_RETRY_MAX_DELAY_SECONDS",
    "CoreConfig",
    "DefaultCoreConfig",
    "VALID_FLUSH_STRATEGIES",
]

VALID_FLUSH_STRATEGIES = frozenset({"ALWAYS", "ON_CHECKPOINT", "ON_SCHEDULE", "ON_SHUTDOWN"})

# default per-request timeout (seconds) for the core outbound HTTP transport
# (:class:`threetears.core.http_client.TracedHttpClient`). the default lives
# here, the designated core config layer, so the transport signature carries
# no hardcoded timeout literal.
DEFAULT_HTTP_TIMEOUT_SECONDS = 30.0

# budget for an egress health probe (:meth:`threetears.core.egress.EgressDriver.health`).
# deliberately shorter than DEFAULT_HTTP_TIMEOUT_SECONDS: this probe runs to answer "is the
# exit up", and a check that hangs as long as a real request tells an operator nothing they
# could not already see from the requests themselves.
DEFAULT_EGRESS_HEALTH_TIMEOUT_SECONDS = 10.0

# startup budget for a PostgreSQL pool (:func:`threetears.core.utils.pg_pool_kwargs
# .create_pool_with_startup_timeout`). the same wall clock as the NATS startup
# budget (``threetears.nats.DEFAULT_STARTUP_TIMEOUT``), pinned equal by a test in
# the nats package, which is the one that can import both. lives here, the core
# config layer, because core cannot import nats and a literal beside the pool
# helper was a timeout constant the hardcoded-timeout gate had to be widened to
# see.
DEFAULT_POOL_STARTUP_TIMEOUT_SECONDS = 30.0

# ceiling on ONE connect while a PostgreSQL pool starts (asyncpg's per-connect ``timeout``). the
# pool helper uses the smaller of this and a third of the startup budget, so a connect whose
# backend never answers costs at most a third of the budget and the rest is left for retries.
# asyncpg's own default is 60s -- twice the startup budget -- which is how one stalled backend
# used to fail a whole pool start with nothing retried. 10s matches what the hub L3 pool had
# already set by hand; a healthy connect, TLS and auth included, takes milliseconds.
DEFAULT_POOL_CONNECT_TIMEOUT_SECONDS = 10.0

# the longest a caller waits to GET a connection from a PostgreSQL pool the platform helper built
# (:func:`threetears.core.utils.pg_pool_kwargs.create_pool_with_startup_timeout`) when it names no
# ``timeout=`` of its own. asyncpg's own default is no limit at all: with every connection held, a
# request waited on the pool's queue for ever, with no error, no log line and no metric (owner ruling
# 2026-12-03). 30s is the bound a statement already runs under on the platform's pools (the hub L3
# pool's ``command_timeout=30``), so a caller waits for a connection no longer than it would wait for
# the statement it is about to send. A caller's explicit ``pool.acquire(timeout=...)`` always wins.
DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS: Final = 30.0

# the pause between pool-start attempts: the first, and the ceiling it doubles up to. a pause
# never runs past the startup budget (``threetears.observe.retry_bounded`` clamps it).
POOL_START_RETRY_FIRST_DELAY_SECONDS = 0.5
POOL_START_RETRY_MAX_DELAY_SECONDS = 4.0

# how long the first caller of the sync-to-async bridge (:mod:`threetears.core._bridge`)
# waits for the new background loop to be running before reporting it failed to start. a
# healthy start takes milliseconds; the bound exists so a loop that never starts is an
# error naming itself, not a caller hung forever holding the lock every later caller needs.
DEFAULT_BRIDGE_LOOP_START_TIMEOUT_SECONDS = 30.0

# how long :meth:`threetears.core.cache.l1_lru.L1Ledger.drain` waits for the ledger's thread to take the hand-offs
# queued when it was called. A hand-off takes microseconds; the bound exists so a ledger thread that stopped is an
# error naming itself, not a test or a caller hung forever.
DEFAULT_L1_LEDGER_DRAIN_TIMEOUT_SECONDS = 30.0

# the longest a query over a shared copy may wait and run, by default
# (:class:`threetears.core.collections.copy_queries.CopyQueries`). The heaviest read over the copy is a report
# build: 12-17 s on cobalt prod (reports' ``compute_workers`` docstring); a query still running at 120 s is runaway,
# and stopping it frees its worker for the queries behind it.
DEFAULT_COPY_QUERY_TIMEOUT_SECONDS = 120.0


@runtime_checkable
class CoreConfig(Protocol):
    """Protocol that any configuration object must satisfy."""

    collection_flush: str  # ALWAYS | ON_CHECKPOINT | ON_SCHEDULE | ON_SHUTDOWN
    collection_flush_interval: int  # seconds
    collection_flush_tables: str  # comma-separated table names


@dataclass
class DefaultCoreConfig:
    """Concrete default configuration."""

    collection_flush: str = "ON_CHECKPOINT"
    collection_flush_interval: int = 30
    collection_flush_tables: str = "messages,token_usage_logs"

    def __post_init__(self) -> None:
        if self.collection_flush not in VALID_FLUSH_STRATEGIES:
            raise ValueError(
                f"collection_flush must be one of {sorted(VALID_FLUSH_STRATEGIES)}, got {self.collection_flush!r}"
            )
