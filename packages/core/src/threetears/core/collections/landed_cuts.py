"""a cut's landed version, announced in NATS, and the replicas that hear it: the change-broadcast half of "file sets that
follow a copy", beside the claim (:mod:`~threetears.core.collections.cut_claims`).

**Why.** One replica claims a cut and writes its next file; every other replica that skipped the cut
(``Outcome.HELD_ELSEWHERE``) holds an index naming the cut's old chain. Nothing told it the holder had landed, and
nothing told it when a holder failed or died, so it learned only at its own next move, and a quiet set never moved it
(the owner's decision of 2026-12-08: announce on the change-broadcast system, watch the claim, all of it in 3tears on its
existing key-watch, lease and claim parts, nothing in the consumer).

**The note** (:class:`LandedCuts`): one in-memory NATS key per cut, beside its claim under the same lease's grant
(:meth:`~threetears.core.coordination.KVLease.stored_key`; :func:`landed_key`), holding the version the cut's listing
names. It only rises: :meth:`LandedCuts.announce` raises it by compare-and-set, never lowers it, and a lost race to a
higher value is success. ``CutClaims(..., landed=)`` announces under the lease, after the listing is read again and
confirms the advance (``Outcome.ADVANCED``) and before the lease is released, so a replica that hears the claim end has
already been pushed the note; and repairs it on ``Outcome.CURRENT`` (the holder that listed the version died before it
announced, or NATS lost the note), from the listing it read under the lease. A note is a key and an int: no TTL (it
lives as long as the bucket; a lost one is put back by the next claim of the cut that finds it current).

Nothing here knows who reads a page: work is caused by a data change, never by a page load.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from threetears.observe import get_logger
from threetears.observe.metrics import counter

if TYPE_CHECKING:
    from threetears.core.collections.cut_claims import CutKey
    from threetears.core.coordination import KVLease

__all__ = [
    "LANDED_PREFIX",
    "LandedCuts",
    "LandedNoteContendedError",
    "landed_key",
]

log = get_logger(__name__)

#: the landed notes' keys' leading token, so a note is never a lease's key in the shared leases bucket it sits in
LANDED_PREFIX: Final = "file-set-landed"

#: how many times an announcement writes again after a compare-and-set lost to another writer: each loss is another
#: writer's note, read again, and one at or past this version ends it; a second try nearly always lands
_ANNOUNCE_TRIES: Final = 8

#: every announcement, by what it did to the note: ``raised`` (written to this version) or ``held`` (the note was
#: already at or past it: a repair that found nothing to repair, or a race lost to a higher version)
_ANNOUNCED = counter(
    "file_set_landed_announced_total",
    description="announcements of a file-set cut's landed version, by what they did: raised (the note written to the "
    "version) or held (the note already at or past it)",
    label_names=("result",),
)


def landed_key(cut: CutKey, prefix: str = LANDED_PREFIX) -> str:
    """the key naming a cut's landed note, before the lease's owner scope: ``<prefix>.<set segments>.<cut>`` (the set's
    ``/`` as the key's ``.``), the shape of the cut's claim key (``cut_claims.cut_lease_key``), so two cuts never share
    one.

    :param cut: the cut
    :ptype cut: CutKey
    :param prefix: the key's leading token (:data:`LANDED_PREFIX`)
    :ptype prefix: str
    :return: the key
    :rtype: str
    """
    return ".".join((prefix, *cut.set_name.split("/"), cut.cut))


def _version_of(value: bytes) -> int | None:
    """a note's version, or None when its value is not one (it is then written over)."""
    try:
        version = int(value.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        return None
    return version if version >= 0 else None


class LandedNoteContendedError(RuntimeError):
    """an announcement lost every compare-and-set it tried: other writers kept moving the note. ``CutClaims`` logs it;
    the next claim of the cut repairs the note."""


class LandedCuts:
    """the cuts' landed notes, beside their claims: in the bucket of the lease the claims are held under, under the same
    owner scope, so the pod's grant on the bucket admits them and a replica watching the set watches one bucket.

    :param lease: the lease the cuts' claims are held under (``CutClaims``'s); its bucket and owner scope are the
        notes' (:meth:`~threetears.core.coordination.KVLease.stored_key`)
    :ptype lease: KVLease
    :param prefix: the notes' keys' leading token (:data:`LANDED_PREFIX`)
    :ptype prefix: str
    """

    def __init__(self, lease: KVLease, *, prefix: str = LANDED_PREFIX) -> None:
        self._lease = lease
        self._prefix = prefix

    @property
    def lease(self) -> KVLease:
        """the lease whose bucket and owner scope the notes live under.

        :return: the lease
        :rtype: KVLease
        """
        return self._lease

    @property
    def prefix(self) -> str:
        """the notes' keys' leading token.

        :return: the prefix
        :rtype: str
        """
        return self._prefix

    def stored_key(self, cut: CutKey) -> str:
        """the KV key a cut's note is stored under: :func:`landed_key`, led by the lease's owner scope.

        :param cut: the cut
        :ptype cut: CutKey
        :return: the key
        :rtype: str
        """
        return self._lease.stored_key(landed_key(cut, self._prefix))

    async def announce(self, cut: CutKey, version: int) -> int:
        """raise the cut's note to ``version`` by compare-and-set; never lower it. One read by key, and one write when
        the note is behind (created when absent); a lost race is read again, and a note at or past ``version`` ends it.

        :param cut: the cut
        :ptype cut: CutKey
        :param version: the version the cut's listing names
        :ptype version: int
        :return: the version the note holds once this call ends, at or past ``version``
        :rtype: int
        :raises ValueError: when ``version`` is negative
        :raises LandedNoteContendedError: when every compare-and-set lost
        """
        if version < 0:
            raise ValueError(f"a landed version is never negative, got {version}")
        bucket = await self._lease.bucket()
        key = self.stored_key(cut)
        value = str(version).encode("ascii")
        for _ in range(_ANNOUNCE_TRIES):
            entry = await bucket.get_entry(key=key)
            held = None if entry is None else _version_of(entry[0])
            if held is not None and held >= version:
                _ANNOUNCED.labels(result="held").inc()
                return held
            if entry is None:
                landed = await bucket.create(key=key, value=value)
            else:
                landed = await bucket.update(key=key, value=value, revision=entry[1])
            if landed is not None:
                _ANNOUNCED.labels(result="raised").inc()
                return version
        raise LandedNoteContendedError(
            f"the landed note {key!r} lost {_ANNOUNCE_TRIES} compare-and-sets in a row to other writers; the next "
            "claim of the cut repairs it"
        )
