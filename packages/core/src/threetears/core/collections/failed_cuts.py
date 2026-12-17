"""A failed cut's record: one small key beside its set's position saying "this cut's own build failed at this
version, with this code, pinned at this copy position" (the owner, 2026-12-09). The design, and how a set's pass, rule 1
and a lost position use it, is "A failed cut's record" in :mod:`~threetears.core.collections.cut_updates`.

The key lives in the caller's positions bucket (memory storage, three replicas, no TTL), the same bucket as the set's
position, so a NATS restart loses both together and the position is re-derived from every listing: the safe side.
Every read and write is by the one key; nothing here lists or scans. At most one key a cut of the set.

**The key's prefix is the caller's, always given** (``prefix=``, no default; 2026-12-09). WHY: a pod's grant on a shared
bucket covers only its own owner scope (``<scope>.>``, ``subject_permissions.kv_owner_keys``), so the one prefix that
reaches the record is the caller's lease-stored form (``KVLease.stored_key(FAILED_CUT_PREFIX)``). A default of the bare
:data:`FAILED_CUT_PREFIX` read outside every pod's grant: on a real pod each such read was refused and cost the KV call's
whole deadline, while every test bucket (no grant) passed it. Required, a caller that forgets it fails at type-check
and at the call, never on a live pod.

Nothing here knows who reads a page: a record is written by a build that failed and cleared by one that succeeded.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from threetears.core.collections.cut_claims import CutKey, CutPosition, Recorded, reaches
from threetears.core.coordination.lease import RELEASED_MARKER_TTL
from threetears.core.frozen_state import frozen
from threetears.nats.kv import KvBucketLike
from threetears.observe import get_logger
from threetears.observe.metrics import counter

__all__ = [
    "FAILED_CUT_PREFIX",
    "FailedCut",
    "clear_failed",
    "failed_cut_key",
    "read_failed",
    "record_failed",
]

log = get_logger(__name__)

#: the record keys' leading token, beside the set position's (``cut_updates.SET_POSITION_PREFIX``) and never sharing a
#: name with it
FAILED_CUT_PREFIX: Final = "file_set_failed"

#: how many compare-and-set rounds a record's write tries before it leaves the record found (another replica's, as true)
_TRIES: Final = 8

_RECORDED = counter(
    "file_set_cut_failed_recorded_total",
    description="failed file-set cuts recorded (a record created, or replaced for a newer version or another code); "
    "minus file_set_cut_failed_cleared_total, summed over replicas, the cuts failed now (the difference skews across "
    "process restarts: each process counts from zero)",
)
_CLEARED = counter(
    "file_set_cut_failed_cleared_total",
    description="failed file-set cuts' records deleted once the cut's whole build succeeded or its listing passed the "
    "record's pin; see file_set_cut_failed_recorded_total (the difference skews across process restarts)",
)


def failed_cut_key(cut: CutKey, *, prefix: str) -> str:
    """the key holding a cut's failed record: ``<prefix>.<set segments>.<cut>`` (the set's ``/`` as the key's ``.``).

    :param cut: the cut
    :ptype cut: CutKey
    :param prefix: the key's leading token: the caller's lease-stored form of :data:`FAILED_CUT_PREFIX`
        (``KVLease.stored_key``), required because the caller's grant covers only its own scope (module docstring)
    :ptype prefix: str
    :return: the key
    :rtype: str
    """
    return ".".join((prefix, *cut.set_name.split("/"), cut.cut))


@dataclass(frozen=True, slots=True)
class FailedCut:
    """a cut whose own build failed, as its key holds it.

    :ivar cut: the cut
    :ivar version: the caller's version it failed at (``VersionChoice.version``, the data's); None when the failure came
        before the caller chose one
    :ivar code: the caller's code identity: a build at another code tries the cut again
    :ivar pinned: the copy position the failed build was pinned at; a listing that reaches it on every table makes the
        record stale
    :ivar when: when it was recorded (ISO 8601, UTC): for the operator, never read for a decision
    :ivar error: the failure's type name
    """

    cut: CutKey
    version: int | None
    code: str
    pinned: CutPosition
    when: str
    error: str

    def encoded(self) -> bytes:
        """the record's value: a few dozen bytes of JSON."""
        return json.dumps(
            {
                "cut": self.cut.cut,
                "version": self.version,
                "code": self.code,
                "pinned": dict(sorted(self.pinned.items())),
                "when": self.when,
                "error": self.error,
            },
            separators=(",", ":"),
        ).encode()

    def passed_by(self, listed: CutPosition) -> bool:
        """whether a cut listed at ``listed`` reaches this record's pin on every table: a later success went at least as
        far as the failed build, so the record is stale."""
        return reaches(Recorded(reached=listed), self.pinned)

    def supersedes(self, older: FailedCut) -> bool:
        """whether this record replaces ``older``: another code, or a newer version (any version over none)."""
        if self.code != older.code:
            return True
        if self.version is None:
            return False
        return older.version is None or self.version > older.version


def _decoded(set_name: str, value: bytes) -> FailedCut:
    held: dict[str, Any] = json.loads(value)
    version = held.get("version")
    return FailedCut(
        cut=CutKey(set_name, str(held["cut"])),
        version=None if version is None else int(version),
        code=str(held.get("code", "")),
        pinned=frozen({str(table): str(position) for table, position in dict(held.get("pinned", {})).items()}),
        when=str(held.get("when", "")),
        error=str(held.get("error", "")),
    )


async def _read(positions: KvBucketLike, cut: CutKey, prefix: str) -> tuple[FailedCut | None, int | None]:
    entry = await positions.get_entry(key=failed_cut_key(cut, prefix=prefix))
    if entry is None:
        return None, None
    return _decoded(cut.set_name, entry[0]), entry[1]


async def read_failed(positions: KvBucketLike, cut: CutKey, *, prefix: str) -> FailedCut | None:
    """the cut's failed record, by its key (one KV read); None when it has none.

    :param positions: the bucket the sets' positions are kept in
    :ptype positions: KvBucketLike
    :param cut: the cut
    :ptype cut: CutKey
    :param prefix: the record key's leading token (:func:`failed_cut_key`): the caller's own, scoped as its grant
        is; required (module docstring)
    :ptype prefix: str
    :return: the record, or None
    :rtype: FailedCut | None
    """
    found, _revision = await _read(positions, cut, prefix)
    return found


async def record_failed(
    positions: KvBucketLike,
    cut: CutKey,
    *,
    version: int | None,
    code: str,
    pinned: CutPosition,
    error: BaseException | str,
    prefix: str,
) -> FailedCut:
    """record that the cut's own build failed: run under the cut's claim, by whoever ran the build, before the claim
    is let go. The record alone: the set's value does not name the cut here. A caller (a full it writes after the
    set's pass) calls ``cut_updates.record_cut_failed``, which names the cut in its set's value first and then calls
    this; a record written here alone, into a set whose value is marked whole, makes ``cut_updates.failed_names``
    wrong for that cut (``Every failed cut named, one read a set`` in :mod:`~threetears.core.collections.cut_updates`).

    Create-only; found, the record is replaced by compare-and-set at its revision only when this one supersedes it
    (:meth:`FailedCut.supersedes`: another code, or a newer version). Two replicas failing the same cut at the same
    version and code leave one record, the first, its ``when`` kept, counted once. Counted
    (``file_set_cut_failed_recorded_total``) and logged as an error when a write lands.

    :param positions: the bucket the sets' positions are kept in
    :ptype positions: KvBucketLike
    :param cut: the cut
    :ptype cut: CutKey
    :param version: the caller's version the build was for; None when it had none yet
    :ptype version: int | None
    :param code: the caller's code identity
    :ptype code: str
    :param pinned: the copy position the build was pinned at
    :ptype pinned: CutPosition
    :param error: the failure (its type name is kept), or that name
    :ptype error: BaseException | str
    :param prefix: the record key's leading token (:func:`failed_cut_key`): the caller's own, scoped as its grant
        is; required (module docstring)
    :ptype prefix: str
    :return: the record as its key holds it after the call
    :rtype: FailedCut
    """
    name = error if isinstance(error, str) else type(error).__name__
    mine = FailedCut(
        cut=cut,
        version=version,
        code=code,
        pinned=frozen(dict(pinned)),
        when=datetime.now(UTC).isoformat(),
        error=name,
    )
    key = failed_cut_key(cut, prefix=prefix)
    found, revision = await _read(positions, cut, prefix)
    for _ in range(_TRIES):
        if found is not None and not mine.supersedes(found):
            return found
        if found is None or revision is None:
            landed = await positions.create(key=key, value=mine.encoded())
        else:
            landed = await positions.update(key=key, value=mine.encoded(), revision=revision)
        if landed is not None:
            _RECORDED.inc()
            log.error(
                "file set: a cut's own build failed; recorded, the set moves on and the cut is built whole when its "
                "data or the code moves",
                extra={
                    "extra_data": {
                        "set": cut.set_name,
                        "cut": cut.cut,
                        "version": version,
                        "code": code,
                        "why": name,
                        "pinned": dict(pinned),
                    }
                },
            )
            return mine
        found, revision = await _read(positions, cut, prefix)
    log.warning(
        "file set: a cut's failed record lost every compare-and-set; the record found stands",
        extra={"extra_data": {"set": cut.set_name, "cut": cut.cut, "tries": _TRIES}},
    )
    return mine if found is None else found


async def clear_failed(
    positions: KvBucketLike,
    cut: CutKey,
    *,
    upto: CutPosition,
    prefix: str,
) -> bool:
    """delete the cut's failed record once its listing reaches the record's pin (:meth:`FailedCut.passed_by`): by the
    replica whose whole build succeeded, under the same claim, or by a pass that finds the record stale. One KV read and
    one delete at the revision read; a record replaced meanwhile (a newer failure) is left. Counted
    (``file_set_cut_failed_cleared_total``) and logged when it goes.

    :param positions: the bucket the sets' positions are kept in
    :ptype positions: KvBucketLike
    :param cut: the cut
    :ptype cut: CutKey
    :param upto: where the cut's listing now stands, per table
    :ptype upto: CutPosition
    :param prefix: the record key's leading token (:func:`failed_cut_key`): the caller's own, scoped as its grant
        is; required (module docstring)
    :ptype prefix: str
    :return: whether this call deleted the record
    :rtype: bool
    """
    found, revision = await _read(positions, cut, prefix)
    if found is None or revision is None or not found.passed_by(upto):
        return False
    return await _deleted(positions, found, revision, prefix)


async def _deleted(positions: KvBucketLike, found: FailedCut, revision: int, prefix: str) -> bool:
    # a lapsing marker, as a released lease leaves: a plain delete's marker was kept as long as the bucket, one per cut
    # that ever failed and was cleared (cobalt dev: 417 markers beside 11 live records, about 200 KB of the shared
    # leases bucket's 1 MiB). A cut failing again meanwhile is created over it, as an acquire lands over a release's
    gone = await positions.delete(
        key=failed_cut_key(found.cut, prefix=prefix), revision=revision, marker_ttl=RELEASED_MARKER_TTL
    )
    if gone:
        _CLEARED.inc()
        log.info(
            "file set: a failed cut's record cleared; its listing reached the failed build's pin",
            extra={"extra_data": {"set": found.cut.set_name, "cut": found.cut.cut, "version": found.version}},
        )
    return bool(gone)
