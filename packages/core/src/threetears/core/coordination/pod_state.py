"""the file sets' lasting state, in its own bucket beside the leases: each cut's landed note
(:mod:`~threetears.core.collections.landed_cuts`), each set's position (:mod:`~threetears.core.collections.cut_updates`)
and each failed cut's record (:mod:`~threetears.core.collections.failed_cuts`).

**Why its own bucket** (the owner's ruling of 2026-12-11). That state was kept in the platform's shared ``leases``
bucket (memory, R3, 1 MiB, discard new). None of it lapses: on cobalt dev one report set with its browser files built
kept 1,075 landed notes (about 450 bytes each as the server counts a message), 21 set positions and the failed cuts'
records there, about 480 KB, and two sets filled the bound, after which every new lease create was refused and loads
stopped. In ``{ns}-pod-state`` (:data:`~threetears.nats.subject_permissions.POD_STATE_BUCKET`, declared and bounded by
the hub, owner-keyed as ``leases`` is) a full bucket refuses state alone, never a lease, and the state can no longer
crowd the leases out.

**Expand, then contract.** Pods move over one at a time, so for a while old pods (which know only ``leases``) and new
ones run side by side. This is the expand step:

- a new pod writes the state to ``pod-state`` only (:class:`PodStateBucket`);
- it reads ``pod-state`` first, and only a key not found there is read from ``leases``. Found there, the key is carried
  over: created in ``pod-state`` with the value read, so the caller's next compare-and-set is against a revision of the
  bucket it writes (each key carried once; a race with another replica carrying it is settled by the create, the loser
  reading the winner's). A read that finds its key in ``pod-state`` is one get, as before; a key in neither costs one
  get more until the contract step;
- nothing an old pod reads is deleted: the old keys stay in ``leases``, and an old pod keeps reading and writing them.
  The one removal is a failed cut's record cleared because its cut was built again: that record goes from both
  buckets (the old copy too, with a lapsing marker), or the read falling back to ``leases`` would bring it back;
- a replica's follow of the landed notes (:class:`~threetears.core.collections.landed_cuts.LandedFollow`) watches
  both buckets (:func:`state_buckets`), so it hears a note an old pod writes as well as a new pod's.

The two can drift while both kinds of pod run: an old pod's later write to ``leases`` is not seen by a new pod that
carried the key before it. Each kind of state takes that on the safe side: a note only rises and the follow hears both
buckets; a set's position is a true "at least" in either bucket (a lower one means more read, never less); a failed
record missed is read from ``leases`` while ``pod-state`` lacks the key.

**Decided once, at the start.** Whether ``pod-state`` exists is learned once per lease, at its first
:meth:`~threetears.core.coordination.KVLease.state_bucket` (a consumer calls it as it starts), and said in one log line.
A pod started against a hub that does not declare the bucket yet (the hub rolled after the pods) keeps its state in
``leases`` for its life, exactly as before: no timer, no polling, no second look.

**The contract step, later** (not built here): once every pod runs this code, the fallback read of ``leases`` goes,
``pod-state`` becomes required at start, and the hub purges the old keys from ``leases``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from threetears.nats.errors import KvError
from threetears.observe.metrics import counter

from threetears.core.collections.l2_degrade import degrade_l2

if TYPE_CHECKING:
    from threetears.nats.kv import KvBucketLike

__all__ = [
    "PodStateBucket",
    "state_buckets",
]

#: every key a read found only in the leases bucket and carried over into the pod-state bucket: falls to zero once
#: every key a pod reads has been carried, or written new, there
_CARRIED = counter(
    "pod_state_carried_total",
    description="file-set state keys (landed notes, set positions, failed records) a read found only in the leases "
    "bucket and carried into the pod-state bucket, while old and new pods run side by side",
)

#: the ``table`` label a failed carry or old-copy removal is counted under (``threetears_l2_degraded_total``)
_SCOPE = "pod_state"


def _lasting(ttl: timedelta | None) -> None:
    """refuse a per-entry lifetime: the state never lapses (the module says why), and an expiry standing in for an
    epoch is what the epoch discipline forbids (``ttl-safety-net``). The parameter is kept only so the bucket is a
    :class:`~threetears.nats.kv.KvBucketLike`; no caller passes one.

    :param ttl: the lifetime a caller asked for
    :ptype ttl: timedelta | None
    :return: nothing
    :rtype: None
    :raises ValueError: when a lifetime is given
    """
    if ttl is not None:
        raise ValueError(f"the file sets' state never lapses; the pod-state bucket takes no per-entry lifetime ({ttl})")


class PodStateBucket:
    """the pod-state bucket, read through to the leases bucket while pods move over (the module says how): a
    :class:`~threetears.nats.kv.KvBucketLike`, so every caller of the state takes it where it took the leases bucket.

    :param state: ``{ns}-pod-state``: every write lands here
    :ptype state: KvBucketLike
    :param old: ``{ns}-leases``: read when a key is not in ``state``; a failed record cleared is removed here too
    :ptype old: KvBucketLike
    :param marker_ttl: the lifetime of the marker a removal from ``old`` leaves, so it leaves nothing lasting there
        (the lease's released-marker lifetime)
    :ptype marker_ttl: timedelta
    """

    def __init__(self, state: KvBucketLike, old: KvBucketLike, *, marker_ttl: timedelta) -> None:
        self._state = state
        self._old = old
        self._marker_ttl = marker_ttl

    @property
    def state(self) -> KvBucketLike:
        """the pod-state bucket, where every write lands.

        :return: the bucket
        :rtype: KvBucketLike
        """
        return self._state

    @property
    def old(self) -> KvBucketLike:
        """the leases bucket, read when a key is not in :attr:`state`.

        :return: the bucket
        :rtype: KvBucketLike
        """
        return self._old

    @property
    def name(self) -> str:
        """the pod-state bucket's name.

        :return: the name
        :rtype: str
        """
        return self._state.name

    @property
    def ttl(self) -> timedelta | None:
        """the pod-state bucket's entry lifetime (none).

        :return: the lifetime
        :rtype: timedelta | None
        """
        return self._state.ttl

    async def get(self, *, key: str) -> bytes | None:
        """the key's value: :meth:`get_entry`'s, without the revision.

        :param key: the key
        :ptype key: str
        :return: the value, or None when neither bucket holds the key
        :rtype: bytes | None
        """
        entry = await self.get_entry(key=key)
        return None if entry is None else entry[0]

    async def get_entry(self, *, key: str) -> tuple[bytes, int] | None:
        """the key's value and its revision in the pod-state bucket: one get when it is there; else read from the
        leases bucket and, found, carried over (the module says why).

        :param key: the key
        :ptype key: str
        :return: the value and its pod-state revision, or None when neither bucket holds the key
        :rtype: tuple[bytes, int] | None
        """
        entry = await self._state.get_entry(key=key)
        if entry is None:
            entry = await self._carried(key)
        return entry

    async def get_latest(self, *, key: str) -> tuple[bytes | None, int]:
        """the key's latest message in the pod-state bucket (a removal's revision with no value); a key that bucket
        never held is read from the leases bucket and carried over, as :meth:`get_entry` does.

        :param key: the key
        :ptype key: str
        :return: the value (None when removed or absent) and its revision (0 when neither bucket holds it)
        :rtype: tuple[bytes | None, int]
        """
        value, revision = await self._state.get_latest(key=key)
        if value is None and revision == 0:
            carried = await self._carried(key)
            if carried is not None:
                value, revision = carried
        return value, revision

    async def _carried(self, key: str) -> tuple[bytes, int] | None:
        """a key the pod-state bucket lacks, read from the leases bucket and created in the pod-state bucket with that
        value. A create lost to another replica reads the winner's entry. A pod-state bucket that refuses the create
        (full) answers the old entry: the read still answers, and the caller's write is refused there as any state
        write is."""
        found = await self._old.get_entry(key=key)
        entry = found
        if found is not None:
            try:
                revision = await self._state.create(key=key, value=found[0])
            except KvError as exc:
                degrade_l2(
                    exc,
                    table=_SCOPE,
                    op="carry",
                    what="pod state: a key read from the leases bucket could not be carried into the pod-state "
                    "bucket; the read answers the old value and a write of the key is refused until the bucket has "
                    "room",
                    entity_id=key,
                )
            else:
                if revision is None:
                    entry = await self._state.get_entry(key=key)
                else:
                    _CARRIED.inc()
                    entry = found[0], revision
        return entry

    async def put(self, *, key: str, value: bytes, ttl: timedelta | None = None) -> int:
        """write the key in the pod-state bucket.

        :param key: the key
        :ptype key: str
        :param value: the value
        :ptype value: bytes
        :param ttl: refused: the state never lapses (:func:`_lasting`)
        :ptype ttl: timedelta | None
        :return: the new revision
        :rtype: int
        :raises ValueError: when a lifetime is given
        """
        _lasting(ttl)
        return await self._state.put(key=key, value=value)

    async def create(self, *, key: str, value: bytes, ttl: timedelta | None = None) -> int | None:
        """create the key in the pod-state bucket.

        :param key: the key
        :ptype key: str
        :param value: the value
        :ptype value: bytes
        :param ttl: refused: the state never lapses (:func:`_lasting`)
        :ptype ttl: timedelta | None
        :return: the new revision, or None when the key is there already
        :rtype: int | None
        :raises ValueError: when a lifetime is given
        """
        _lasting(ttl)
        return await self._state.create(key=key, value=value)

    async def update(self, *, key: str, value: bytes, revision: int, ttl: timedelta | None = None) -> int | None:
        """compare-and-set the key in the pod-state bucket.

        :param key: the key
        :ptype key: str
        :param value: the value
        :ptype value: bytes
        :param revision: the pod-state revision the caller read
        :ptype revision: int
        :param ttl: refused: the state never lapses (:func:`_lasting`)
        :ptype ttl: timedelta | None
        :return: the new revision, or None when the key moved
        :rtype: int | None
        :raises ValueError: when a lifetime is given
        """
        _lasting(ttl)
        return await self._state.update(key=key, value=value, revision=revision)

    async def delete(self, *, key: str, revision: int | None = None, marker_ttl: timedelta | None = None) -> bool:
        """remove the key from the pod-state bucket, and once that landed its old copy from the leases bucket with a
        lapsing marker, or a read falling back there would bring it back. The old copy's removal is one write more,
        only on a removal (a failed record cleared); refused (a full leases bucket refuses a marker for a key it does
        not hold), it is logged and the removal stands.

        :param key: the key
        :ptype key: str
        :param revision: the pod-state revision the caller read; None removes whatever is there
        :ptype revision: int | None
        :param marker_ttl: the pod-state marker's lifetime; None keeps it
        :ptype marker_ttl: timedelta | None
        :return: whether the pod-state removal landed
        :rtype: bool
        """
        gone = await self._state.delete(key=key, revision=revision, marker_ttl=marker_ttl)
        if gone:
            try:
                await self._old.delete(key=key, marker_ttl=self._marker_ttl)
            except KvError as exc:
                degrade_l2(
                    exc,
                    table=_SCOPE,
                    op="delete_old",
                    what="pod state: a removed key's old copy could not be removed from the leases bucket",
                    entity_id=key,
                )
        return gone

    async def date_created(self) -> datetime:
        """when the pod-state bucket was created. Nothing decides by it, so that a bucket emptied by a restart of
        every NATS server keeps its creation time does no harm here.

        :return: the time
        :rtype: datetime
        """
        return await self._state.date_created()

    async def date_begun(self) -> datetime:
        """since when the pod-state bucket has held what was written to it. Nothing here decides by it.

        :return: the time
        :rtype: datetime
        """
        return await self._state.date_begun()

    async def list_keys(self, *, prefix: str = "") -> list[str]:
        """every key under ``prefix`` in either bucket, once each (an operator's listing; nothing on a pass lists).

        :param prefix: the keys' leading text
        :ptype prefix: str
        :return: the keys, sorted
        :rtype: list[str]
        """
        return sorted({*await self._state.list_keys(prefix=prefix), *await self._old.list_keys(prefix=prefix)})


def state_buckets(bucket: KvBucketLike) -> tuple[KvBucketLike, ...]:
    """the buckets a follow of the state watches: the pod-state and leases buckets while pods move over, else the one
    bucket the state is kept in.

    :param bucket: what :meth:`~threetears.core.coordination.KVLease.state_bucket` answered
    :ptype bucket: KvBucketLike
    :return: the buckets, the pod-state bucket first
    :rtype: tuple[KvBucketLike, ...]
    """
    return (bucket.state, bucket.old) if isinstance(bucket, PodStateBucket) else (bucket,)
