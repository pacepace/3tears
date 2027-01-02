"""what the service keeps in NATS: every stream by its name, how large it may grow, and what its loss costs.

All of it can be lost. Each is made again by the first pod that misses it, and nothing of a message is ever only here. So
memory is right for all of them, and files only where the servers give no memory. A full one refuses what is new: each says
below what happens then. NATS sets the whole of a stream's limit aside when it is made, once for each of its replicas.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Final, Literal

from threetears.core.collections.bucket import COLLECTIONS_BUCKET_SUFFIX
from threetears.nats import NatsClient

__all__ = ["BUCKETS", "Bucket", "Kept", "declare_buckets"]

#: kibibytes and mebibytes
_KIB: Final[int] = 1024
_MIB: Final[int] = 1024 * _KIB


class Bucket(StrEnum):
    """a bucket by what it holds, as the setting of its limit names it.

    :cvar CACHE: rows of the database, read often
    :cvar CHANGES: that who may do what was changed, for every pod to hear
    :cvar PROOFS: proofs of a key that were used
    :cvar CODES: one-time codes
    :cvar LOCK: which pod looks after things now
    """

    CACHE = "cache"
    CHANGES = "changes"
    PROOFS = "proofs"
    CODES = "codes"
    LOCK = "lock"


@dataclass(frozen=True, slots=True)
class _Made:
    """how a bucket is made.

    :ivar name: its name after the deployment's namespace: its stream is ``KV_<namespace>-<name>``
    :ivar max_bytes: the most it holds unless a setting says otherwise
    :ivar ttl: how long an entry is kept; ``None`` where whoever uses it says so
    """

    name: str
    max_bytes: int
    ttl: timedelta | None = None


#: every bucket. What a full or a lost one means:
#:
#: - the cache: rows are read from the database
#: - the changes: a pod that missed one reads rights from the database
#: - the proofs: full, no proof is taken until some are old enough; lost, one from before is refused
#: - the codes: full, no code is made until some are old enough; lost, a waiting code is no good and another is made
#: - the lock: two pods may look after things at once, which does nothing twice
BUCKETS: Final[Mapping[Bucket, _Made]] = {
    Bucket.CACHE: _Made(COLLECTIONS_BUCKET_SUFFIX, 8 * _MIB, timedelta(hours=1)),
    Bucket.CHANGES: _Made("epoch-changes", 4 * _MIB),
    Bucket.PROOFS: _Made("messaging_proofs", 2 * _MIB),
    Bucket.CODES: _Made("messaging_codes", 1 * _MIB),
    Bucket.LOCK: _Made("scheduler-locks", 256 * _KIB, timedelta(seconds=60)),
}


@dataclass(frozen=True, slots=True)
class Kept:
    """how this deployment keeps them.

    :ivar storage: in memory, or in files
    :ivar replicas: how many servers hold each
    :ivar sizes: the most bytes a bucket holds, where it is not the one in :data:`BUCKETS`
    """

    storage: Literal["memory", "file"]
    replicas: int
    sizes: Mapping[Bucket, int]

    def max_bytes(self, bucket: Bucket) -> int:
        """the most a bucket holds.

        :param bucket: the bucket
        :ptype bucket: Bucket
        :return: the bytes
        :rtype: int
        """
        return self.sizes.get(bucket, BUCKETS[bucket].max_bytes)


async def declare_buckets(nats: NatsClient, kept: Kept, *, codes_last: timedelta) -> None:
    """make the buckets that pods share, before anything opens one. The changes and the proofs are made by what uses them.

    :param nats: the connection, which makes each again after it was lost
    :ptype nats: NatsClient
    :param kept: how they are kept
    :ptype kept: Kept
    :param codes_last: how long a code may wait at most
    :ptype codes_last: timedelta
    :return: nothing
    :rtype: None
    """
    in_memory = kept.storage == "memory"
    for bucket in (Bucket.CACHE, Bucket.CODES, Bucket.LOCK):
        made = BUCKETS[bucket]
        await nats.ensure_kv_bucket(
            name=made.name,
            ttl=codes_last if bucket is Bucket.CODES else made.ttl,
            storage=kept.storage,
            # only a bucket in memory has an owner that brings a live one to its limits
            owns_bucket=in_memory,
            drop_file_storage=in_memory,
            max_bytes=kept.max_bytes(bucket),
            replicas=kept.replicas,
        )
