"""A set's whole rewrite asked by hand: one small record a file set, kept where every replica and a restarted one sees
it, until every cut of the set has its new full (reports, the owner's ruling of 2026-12-11 19:46Z: the hand rebuild of
one report's files keeps its request stored and takes a fresh version number).

**What it holds.** The set's name, the version the rewrite is written at (a fresh number,
``ScopeEpochs.fresh_version``: no commit gave it, so it labels no data change), the data's version the take found
(``committed``: a writer reads the rows from a copy holding at least it, so no commit below the number is left out of
the files it labels), why it was asked, when, and how many times. A few dozen bytes of JSON.

**Where.** In the caller's pod-state bucket (``KVLease.state_bucket()``, memory storage, three replicas, no per-entry
lifetime), beside the landed notes, the set positions and the failed cuts' records, under the caller's lease-stored
prefix (``KVLease.stored_key(REWRITE_REQUEST_PREFIX)``): a pod's grant covers its own owner scope alone (the reason
:mod:`~threetears.core.collections.failed_cuts` takes its prefix from the caller, always). Key: ``<prefix>.<set
segments>``, one key a set. Every read and write is by that key; the follow watches the prefix (a handful of keys).

**One request at a time.** :func:`ask_rewrite` reads the key first: a request already open is the same request, kept at
its version, and its ``asked`` count is raised by compare-and-set so every replica's follow hears it again and tries
the cuts not yet at its version once more (a cut that failed); no second number is taken, no landed cut is written
again. With none open, it takes the number and creates the record; a create that loses to another replica's answers
the winner's record (the number this call took is left unused: numbers need only rise, never be dense).

**Cleared once landed.** :func:`clear_rewrite` deletes the record at the revision read, and only when it still holds
the version the caller rewrote at: a request asked again meanwhile is the same version and is cleared with it, which
is right (its cuts are written). The delete leaves a lapsing marker, as a cleared failed record does
(``failed_cuts._deleted``), so a set asked often leaves nothing lasting.

**Heard by every replica** (:class:`RewriteFollow`): one prefix watch over the pod-state bucket, resumed on the
client's reconnect as the landed follow's watches are, calling back with every open request each time one is asked,
asked again or cleared, once the watch has caught up. Nothing polls and nothing waits on a clock: a request is work
caused by an operator's ask, heard as an event.

Nothing here knows who reads a page.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final

from threetears.core.collections.scope_epochs import FreshVersion
from threetears.core.coordination.lease import RELEASED_MARKER_TTL
from threetears.core.frozen_state import frozen
from threetears.nats.kv import KvBucketLike
from threetears.nats.kv_watch import KvPrefixWatching
from threetears.observe import contain, get_logger

__all__ = [
    "REWRITE_REQUEST_PREFIX",
    "RewriteFollow",
    "RewriteRequest",
    "ask_rewrite",
    "clear_rewrite",
    "read_rewrite",
    "rewrite_request_key",
]

log = get_logger(__name__)

#: the record keys' leading token, beside the failed records' (``failed_cuts.FAILED_CUT_PREFIX``) and the set
#: positions', never sharing a name with either
REWRITE_REQUEST_PREFIX: Final = "file_set_rewrite"

#: how many compare-and-set rounds an ask again tries before it answers the record found
_TRIES: Final = 8

#: what the follow logs when its watch stopped with the connection lost
_RESUMING: Final = "rewrite follow: the watch stopped with the connection lost; it resumes when the client reconnects"


def rewrite_request_key(set_name: str, *, prefix: str) -> str:
    """the key holding a set's request: ``<prefix>.<set segments>`` (the set's ``/`` as the key's ``.``).

    :param set_name: the file set's name
    :ptype set_name: str
    :param prefix: the caller's lease-stored form of :data:`REWRITE_REQUEST_PREFIX` (``KVLease.stored_key``)
    :ptype prefix: str
    :return: the key
    :rtype: str
    """
    return ".".join((prefix, *set_name.split("/")))


@dataclass(frozen=True, slots=True)
class RewriteRequest:
    """a set's whole rewrite asked by hand, as its key holds it.

    :ivar set_name: the file set
    :ivar version: the version every cut is rewritten at (a fresh number: no data change)
    :ivar committed: the data's version when the number was taken: the rows are read from a copy holding at least it
    :ivar why: the operator's reason
    :ivar when: when it was first asked (ISO 8601, UTC): for the operator, never read for a decision
    :ivar asked: how many times it was asked while open (each a wake of every replica, never a second rewrite)
    """

    set_name: str
    version: int
    committed: int
    why: str
    when: str
    asked: int = 1

    def encoded(self) -> bytes:
        """the record's value: a few dozen bytes of JSON."""
        return json.dumps(
            {
                "version": self.version,
                "committed": self.committed,
                "why": self.why,
                "when": self.when,
                "asked": self.asked,
            },
            separators=(",", ":"),
        ).encode()


def _decoded(set_name: str, value: bytes) -> RewriteRequest:
    held: dict[str, Any] = json.loads(value)
    return RewriteRequest(
        set_name=set_name,
        version=int(held["version"]),
        committed=int(held["committed"]),
        why=str(held.get("why", "")),
        when=str(held.get("when", "")),
        asked=int(held.get("asked", 1)),
    )


async def _read(bucket: KvBucketLike, set_name: str, prefix: str) -> tuple[RewriteRequest | None, int | None]:
    entry = await bucket.get_entry(key=rewrite_request_key(set_name, prefix=prefix))
    if entry is None:
        return None, None
    return _decoded(set_name, entry[0]), entry[1]


async def read_rewrite(bucket: KvBucketLike, set_name: str, *, prefix: str) -> RewriteRequest | None:
    """the set's open request, by its key (one KV read); None when none is open.

    :param bucket: the pod-state bucket (``KVLease.state_bucket()``)
    :ptype bucket: KvBucketLike
    :param set_name: the file set
    :ptype set_name: str
    :param prefix: the caller's lease-stored prefix (module docstring)
    :ptype prefix: str
    :return: the request, or None
    :rtype: RewriteRequest | None
    """
    found, _revision = await _read(bucket, set_name, prefix)
    return found


async def ask_rewrite(
    bucket: KvBucketLike,
    set_name: str,
    *,
    take: Callable[[], Awaitable[FreshVersion]],
    why: str,
    prefix: str,
) -> tuple[RewriteRequest, bool]:
    """ask the set's whole rewrite: the open request asked again (the same request, its ``asked`` raised so every
    replica hears it), or a new one at a number ``take`` hands out (module docstring, "One request at a time").

    :param bucket: the pod-state bucket (``KVLease.state_bucket()``)
    :ptype bucket: KvBucketLike
    :param set_name: the file set
    :ptype set_name: str
    :param take: hands out a fresh number with no data change (``ScopeEpochs.fresh_version`` in its own short
        transaction); called only when no request is open
    :ptype take: Callable[[], Awaitable[FreshVersion]]
    :param why: the operator's reason
    :ptype why: str
    :param prefix: the caller's lease-stored prefix (module docstring)
    :ptype prefix: str
    :return: the request as its key holds it after the call, and whether this call opened it
    :rtype: tuple[RewriteRequest, bool]
    """
    key = rewrite_request_key(set_name, prefix=prefix)
    found, revision = await _read(bucket, set_name, prefix)
    answer: tuple[RewriteRequest, bool] | None = None
    if found is None:
        taken = await take()
        mine = RewriteRequest(set_name, taken.version, taken.committed, why, datetime.now(UTC).isoformat())
        if await bucket.create(key=key, value=mine.encoded()) is not None:
            log.info(
                "file set: a whole rewrite asked; every cut is rewritten at a fresh version, its old files served "
                "until each lands",
                extra={"extra_data": {"set": set_name, "version": mine.version, "committed": mine.committed}},
            )
            answer = (mine, True)
        else:
            found, revision = await _read(bucket, set_name, prefix)
    for _ in range(_TRIES if answer is None else 0):
        if found is None or revision is None:
            break
        again = replace(found, asked=found.asked + 1)
        if await bucket.update(key=key, value=again.encoded(), revision=revision) is not None:
            log.info(
                "file set: a whole rewrite asked while one is open; the same request, heard again",
                extra={"extra_data": {"set": set_name, "version": again.version, "asked": again.asked}},
            )
            answer = (again, False)
            break
        found, revision = await _read(bucket, set_name, prefix)
    if answer is None:
        # every compare-and-set lost, or the record went between the reads (its cuts landed): what stands is answered
        found, _revision = await _read(bucket, set_name, prefix)
        if found is None:
            raise RuntimeError(f"file set {set_name}: the rewrite request was cleared as it was asked again; ask again")
        answer = (found, False)
    return answer


async def clear_rewrite(bucket: KvBucketLike, request: RewriteRequest, *, prefix: str) -> bool:
    """delete the set's request once every cut has its new full at ``request.version``: one KV read and one delete at
    the revision read; a record at another version is left.

    :param bucket: the pod-state bucket
    :ptype bucket: KvBucketLike
    :param request: the request the caller rewrote the set for
    :ptype request: RewriteRequest
    :param prefix: the caller's lease-stored prefix (module docstring)
    :ptype prefix: str
    :return: whether this call deleted it
    :rtype: bool
    """
    found, revision = await _read(bucket, request.set_name, prefix)
    gone = False
    if found is not None and revision is not None and found.version == request.version:
        gone = bool(
            await bucket.delete(
                key=rewrite_request_key(request.set_name, prefix=prefix),
                revision=revision,
                marker_ttl=RELEASED_MARKER_TTL,
            )
        )
    if gone:
        log.info(
            "file set: a whole rewrite landed on every cut; its request cleared",
            extra={"extra_data": {"set": request.set_name, "version": request.version}},
        )
    return gone


class RewriteFollow:
    """every open request under a prefix, heard as each is asked, asked again or cleared (module docstring).

    :param bucket: the pod-state bucket's own handle (``PodStateBucket.state``, or the one bucket): new pods alone
        write requests, so the leases bucket an old pod writes its state to holds none
    :ptype bucket: KvPrefixWatching
    :param prefix: the caller's lease-stored prefix (``KVLease.stored_key(REWRITE_REQUEST_PREFIX)``)
    :ptype prefix: str
    :param heard: called with every open request, by set name, each time the watch has caught up and after each change
        from then on; the caller's own, on the loop
    :ptype heard: Callable[[Mapping[str, RewriteRequest]], None]
    """

    def __init__(
        self, bucket: KvPrefixWatching, prefix: str, heard: Callable[[Mapping[str, RewriteRequest]], None]
    ) -> None:
        self._bucket = bucket
        self._prefix = prefix
        self._heard = heard
        #: every open request, by set name: an immutable value replaced whole on change
        self._open: Mapping[str, RewriteRequest] = frozen()

    @property
    def open(self) -> Mapping[str, RewriteRequest]:
        """every open request as last heard, by set name."""
        return self._open

    async def run(self) -> None:
        """follow until cancelled; a watch that stops with the connection lost resumes on the client's reconnect, any
        other failure is raised (the landed follow's rule).

        :return: nothing; it ends only when cancelled, or raises
        :rtype: None
        :raises Exception: what the watch raised while the connection lived
        """
        watched = f"{self._prefix}."
        while True:
            reconnect = self._bucket.next_reconnect()
            caught_up = False
            seen: dict[str, RewriteRequest] = {}
            try:
                # sender-posture: own-consumer -- a request counts only through the KV prefix watch, which takes an
                # update only with its own consumer's ack reply
                async with aclosing(self._bucket.watch_prefix(prefix=watched)) as watch:
                    async for update in watch:
                        if update is None:
                            # the whole prefix as it stands: what this watch has seen is every open request
                            caught_up = True
                            self._told(frozen(dict(seen)))
                            continue
                        set_name = "/".join(update.key.removeprefix(watched).split("."))
                        if update.value is None:
                            seen.pop(set_name, None)
                        else:
                            seen[set_name] = _decoded(set_name, update.value)
                        if caught_up:
                            self._told(frozen(dict(seen)))
            except asyncio.CancelledError:
                raise
            # prawduct:allow prawduct/broad-except -- a watch that fails with the connection lost resumes on the
            # reconnect; any other failure is raised, ending run()
            except Exception as exc:  # noqa: BLE001
                if reconnect is None or not (reconnect.done() or self._bucket.connection_lost):
                    raise
                contain(exc, log=log, what=_RESUMING, extra={"prefix": self._prefix})
                await asyncio.wait({reconnect})
                continue
            if reconnect is None or not (reconnect.done() or self._bucket.connection_lost):
                raise RuntimeError(f"rewrite follow: the watch of {watched!r} ended while its connection lives")
            log.warning(_RESUMING, extra={"extra_data": {"prefix": self._prefix}})
            await asyncio.wait({reconnect})

    def _told(self, now: Mapping[str, RewriteRequest]) -> None:
        """the open requests now: kept, and told to the caller."""
        self._open = now
        self._heard(now)
