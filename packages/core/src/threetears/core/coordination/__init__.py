"""cross-pod coordination primitives.

Two backings, chosen by what a broker restart must cost:

- **NATS JetStream KV** for state whose whole life is shorter than the next restart matters --
  leases, single-use nonces, token buckets, in-flight counters. Losing it costs a retry.
- **L3 through a collection**, with L1 and L2 in front, for state a restart must not lose:
  attempt counters, idempotency claims, standing revocations, single-use redemptions and budget
  ledgers. Those take a registry rather than a NATS client, and their tables live in
  :mod:`threetears.core.coordination.tables` (the budget ledger's, which never expire, in
  :mod:`threetears.core.coordination.ledger_tables`).

public surface:

- :class:`KVLease` — distributed mutex factory with TTL and ownership tokens
- :class:`HeldLease` — a lease renewed in the background that reports when it is lost
- :class:`SyncHeldLease` — the same for synchronous code (:meth:`KVLease.hold_sync`), renewed on
  :mod:`threetears.core.sync`'s shared loop
- :class:`LeaseHandle` — per-acquire handle with refresh/release/async-with
- :class:`LeaseUnavailable` — raised by fail-fast acquire when key is held
- :class:`LeaseTimeout` — raised when acquire deadline elapses
- :class:`LeaseLost` — raised when ownership changes mid-operation
- :class:`LeaseLossReason` — why a held lease was lost (the one vocabulary the lock reports too)
- :func:`nats_distributed_lock` — a cross-pod job lock as a context manager, held through
  :meth:`KVLease.hold` (:class:`LockHeld`, :class:`LockHold`, :class:`LockLost`,
  :class:`LockLossReason`)
- :class:`ReplayGuard` -- single-use nonce guard (shared, fail-closed) for replay protection, for
  the seconds an artifact is acceptable; memory-backed, and a wipe fails closed
- :class:`ReplayAnchor` / :class:`CollectionReplayAnchor` -- the durable record of when a
  ledger first existed, which is what lets a guard tell a wipe from a first run instead of
  paying the wipe's refusal window on both
- :class:`RevocationGuard` -- timestamped revocation entries in L3 (fail-closed), for the
  "denylist everything that started before this moment" shape a bare presence test can't express
- :class:`RedemptionLedger` -- a durable single-use ledger in L3 (fail-closed), for an artifact
  whose lifetime is far longer than a nonce's: one sighting is legitimate, a second is reuse
- :class:`WindowedCounter` — generic windowed attempt counter/rate-limiter (fail-open or
  fail-closed, caller's choice), for the "how many times in the last N seconds" shape a bare
  presence test can't express
- :class:`BudgetLedger` -- a durable budget ledger (fail-closed): a reservation is admitted only while
  an account's spend and holds stay under the budget passed with it, across every replica, and each
  change is in L3 before the call returns; plus versioned JSON records swapped by compare-and-set
- :class:`WindowedCounterLike` — what a caller uses of a :class:`WindowedCounter` (it or a double)
- :class:`IdempotencyKeyStore` — claim-once-with-TTL primitive, stores operation result/error
- :class:`IdempotencyRecord` — one idempotency key's current state
- :class:`ClaimResult` — outcome of :meth:`IdempotencyKeyStore.claim`
- :class:`IdempotencyKeyNotFound` — raised by complete()/fail() on an unclaimed key
- :class:`IdempotencyConflict` — raised when a complete()/fail() CAS retry budget is exhausted
- :class:`TokenBucket` — distributed token-bucket rate limiter
- :class:`TokenBucketLike` — what a caller uses of a :class:`TokenBucket` (it or a double)
- :class:`TokenClaimResult` — outcome of :meth:`TokenBucket.claim`
- :class:`TokenBucketConflict` — raised when a claim()'s CAS retry budget is exhausted
- :mod:`threetears.core.coordination.source_token` -- a fence on a producer's "my data is ready"
  signal (``SourceTokenFence``): one row per signal in the owner's L3, advanced only to a newer
  token (a later run, its data not older), by one statement, with the work it starts in the same
  transaction
- :class:`DistributedCounter` — atomic increment/decrement counter, for fixed-window
  rate limiting and concurrent-in-flight tracking
- :class:`DistributedCounterConflict` — raised when an increment()/decrement()'s CAS
  retry budget is exhausted
- :mod:`threetears.core.coordination.parked_writes` -- an extra write that failed after a request's
  commit, parked in a NATS KV bucket and done again under a lease until it lands (``ParkedWrites``);
  imported from its module, not re-exported here
"""

from threetears.core.coordination.budget_ledger import BudgetLedger
from threetears.core.coordination.distributed_counter import (
    DistributedCounter,
    DistributedCounterConflict,
)
from threetears.core.coordination.idempotency import (
    ClaimResult,
    IdempotencyConflict,
    IdempotencyKeyNotFound,
    IdempotencyKeyStore,
    IdempotencyRecord,
)
from threetears.core.coordination.distributed_lock import (
    LockHeld,
    LockHold,
    LockLossReason,
    LockLost,
    nats_distributed_lock,
)
from threetears.core.coordination.lease import (
    HeldLease,
    KVLease,
    LeaseHandle,
    LeaseLossReason,
    LeaseLost,
    LeaseTimeout,
    LeaseUnavailable,
    SyncHeldLease,
)
from threetears.core.coordination.replay_anchor import CollectionReplayAnchor, ReplayAnchor
from threetears.core.coordination.replay_guard import ReplayGuard, ReplayLedger
from threetears.core.coordination.revocation import RedemptionLedger, RevocationGuard
from threetears.core.coordination.token_bucket import (
    TokenBucket,
    TokenBucketConflict,
    TokenBucketLike,
    TokenClaimResult,
)
from threetears.core.coordination.windowed_counter import WindowedCounter, WindowedCounterLike, WindowState

__all__ = [
    "BudgetLedger",
    "ClaimResult",
    "DistributedCounter",
    "DistributedCounterConflict",
    "IdempotencyConflict",
    "IdempotencyKeyNotFound",
    "IdempotencyKeyStore",
    "IdempotencyRecord",
    "HeldLease",
    "KVLease",
    "LeaseHandle",
    "LeaseLossReason",
    "LeaseLost",
    "LeaseTimeout",
    "LeaseUnavailable",
    "SyncHeldLease",
    "LockHeld",
    "LockHold",
    "LockLossReason",
    "LockLost",
    "nats_distributed_lock",
    "CollectionReplayAnchor",
    "RedemptionLedger",
    "ReplayAnchor",
    "ReplayGuard",
    "ReplayLedger",
    "RevocationGuard",
    "TokenBucket",
    "TokenBucketConflict",
    "TokenBucketLike",
    "TokenClaimResult",
    "WindowState",
    "WindowedCounter",
    "WindowedCounterLike",
]
