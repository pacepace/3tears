"""the shape of a single-key KV watch: what it yields, and the slice of a bucket that offers it.

Pure python, with no nats-py import, so the in-memory double in
:mod:`threetears.core.testing.kv` can yield the same type the real watch does without dragging the
NATS client into a process that only runs the L1 tier. The real watch is
:meth:`threetears.nats.kv.NatsKvBucket.watch_key`.

**Why a key watch is its own primitive.** nats-py's ``KeyValue.watch`` creates an UNNAMED consumer
(``$JS.API.CONSUMER.CREATE.{stream}``), whose filter rides only in the request body where it could
name the whole bucket. A grant narrowed to one key (``JsCapability.KV_KEY_READ``) therefore cannot
admit it, and an ungranted JetStream call does not raise: it blocks to its deadline, so a watcher
built on the stock watch looks exactly like an unreachable broker. ``watch_key`` creates a NAMED
consumer instead, whose filter rides in the create SUBJECT, where a subject grant can pin it to one
key and the server checks it against the body.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Final, Protocol, runtime_checkable

__all__ = [
    "DEFAULT_KEY_WATCH_HEARTBEAT",
    "DEFAULT_KEY_WATCH_RETRY",
    "KEY_WATCH_ABSENT_WARN_AFTER",
    "KvKeyUpdate",
    "KvKeyWatching",
    "KvPrefixWatching",
]

#: how often the server proves a key watch's consumer is alive when the key is quiet. Three missed
#: beats and the watch replaces the consumer, so this bounds how long a consumer the server lost --
#: a broker restart empties a memory-backed stream and every consumer on it -- goes unnoticed.
DEFAULT_KEY_WATCH_HEARTBEAT: Final[timedelta] = timedelta(seconds=5)

#: how long a key watch waits after a consumer create failed before trying again.
DEFAULT_KEY_WATCH_RETRY: Final[timedelta] = timedelta(seconds=5)
#: How long a key watch's bucket may stay absent before the watch says so at WARNING. A broker
#: restart on memory storage takes the bucket's stream with it, and the watch's consumer creates
#: answer "stream not found" until the bucket's declarer creates it again: about 45 s across a
#: production NATS restart (2026-11-05). That wait is said once at INFO; a bucket still absent past
#: this is one nobody is recreating, and the operator is told. Read when the watch checks, so a
#: deployment (or a test) may set it.
KEY_WATCH_ABSENT_WARN_AFTER: timedelta = timedelta(seconds=120)


@dataclass(frozen=True, slots=True)
class KvKeyUpdate:
    """one message on a watched key: a value, or the marker a delete or purge leaves.

    :ivar key: the watched key
    :ivar value: the stored bytes, or ``None`` when this message is a delete or purge marker
    :ivar revision: the message's stream sequence -- the key's revision as ``get_latest`` reports it
    """

    key: str
    value: bytes | None
    revision: int

    @property
    def deleted(self) -> bool:
        """whether this message removed the key rather than set it.

        :return: ``True`` for a delete or purge marker
        :rtype: bool
        """
        return self.value is None


@runtime_checkable
class KvKeyWatching(Protocol):
    """a bucket that can watch one key -- the slice of :class:`~threetears.nats.kv.NatsKvBucket` a watcher needs.

    Separate from ``KvBucketLike`` on purpose: adding a required method there would un-satisfy every
    double in every consuming repo that implements the operations it advertises, to serve the few
    callers that watch.
    """

    def watch_key(
        self,
        *,
        key: str,
        heartbeat: timedelta = DEFAULT_KEY_WATCH_HEARTBEAT,
        retry: timedelta = DEFAULT_KEY_WATCH_RETRY,
    ) -> AsyncIterator[KvKeyUpdate]:
        """the key's latest message, then every later one, until the caller stops iterating.

        :param key: the key to watch
        :ptype key: str
        :param heartbeat: how often a quiet consumer proves it is alive
        :ptype heartbeat: timedelta
        :param retry: the pause after a consumer create failed
        :ptype retry: timedelta
        :return: the key's messages, in order
        :rtype: AsyncIterator[KvKeyUpdate]
        """
        ...


@runtime_checkable
class KvPrefixWatching(Protocol):
    """a bucket that can watch every key under a prefix -- the slice of :class:`~threetears.nats.kv.NatsKvBucket` a
    follower of a family of keys needs (``threetears.core.collections.landed_cuts.LandedFollow`` watches a set's
    claims and landed notes through it). Separate from ``KvBucketLike`` for the reason :class:`KvKeyWatching` is.

    It also answers whether the bucket places the server's limit markers (:meth:`limit_marker_ttl`): a follower that
    must hear a key expire refuses a bucket without them at its start, where a process that only binds the bucket can
    still read its stream's configuration (the bind's own ``STREAM.INFO``).
    """

    async def limit_marker_ttl(self) -> timedelta | None:
        """the lifetime of the markers the server places when a key goes by age (``subject_delete_marker_ttl``), as
        the server reports it now; ``None`` when it places none, so no watcher is told a key expired.

        :return: the marker lifetime, or ``None``
        :rtype: timedelta | None
        """
        ...

    def watch_prefix(
        self,
        *,
        prefix: str,
        heartbeat: timedelta = DEFAULT_KEY_WATCH_HEARTBEAT,
        retry: timedelta = DEFAULT_KEY_WATCH_RETRY,
    ) -> AsyncGenerator[KvKeyUpdate | None]:
        """every key under ``prefix`` as it stands, ``None`` once caught up, then every later change, until the caller
        stops iterating (:meth:`threetears.nats.kv.NatsKvBucket.watch_prefix` says the whole of it).

        :param prefix: ``""`` or a literal prefix ending in ``.``
        :ptype prefix: str
        :param heartbeat: how often a quiet consumer proves it is alive
        :ptype heartbeat: timedelta
        :param retry: the pause after a consumer create failed
        :ptype retry: timedelta
        :return: each key's updates, and ``None`` each time the watch has caught up with the prefix; an async
            generator, so a follower closes it (``contextlib.aclosing``) when it stops
        :rtype: AsyncGenerator[KvKeyUpdate | None]
        """
        ...
