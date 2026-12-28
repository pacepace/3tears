"""JetStream op-log (WAL) primitive — the durable write-path log.

:class:`OpLog` is the canonical wrapper around one JetStream stream used
as an append-only operation log for the durable multi-pod write path
(scriob ``docs/arch/write-path.md`` §2). It is the same *class* of
primitive as :class:`threetears.nats.NatsKvBucket`: a thin, typed
wrapper over a JetStream-backed object, opened via
:meth:`OpLog.open` through the connected client's
:meth:`NatsClient.jetstream_context`.

design notes
------------

- **One stream per ``(repo, branch)``**, ``num_replicas=3`` (R3),
  **in-memory** storage: durability rides replication, not disk
  (write-path.md). A **generous dedup window** (5 minutes) makes a
  retried append an at-most-once no-op; the expected-last-sequence CAS
  is the unbounded backstop.
- **Two fences in one append.** ``Nats-Expected-Last-Sequence`` is the
  optimistic CAS (fence #1): a stale appender is rejected **in-band**
  with :class:`OpLogSequenceConflict`. ``Nats-Msg-Id`` is the dedup key:
  an op retried within the window returns the *original* sequence with
  ``deduplicated=True`` and writes no second message.
- **Ordering subtlety (live-probed, see
  ``docs/oplog-jetstream-api-notes.md``).** JetStream evaluates the CAS
  *before* dedup. So a duplicate ``op_id`` resent with a now-stale
  ``expected_last_seq`` surfaces as a wrong-last-sequence error, *not* a
  ``PubAck(duplicate=True)``. :meth:`append` discriminates: on a
  wrong-last-sequence error it scans the log for the ``op_id``; if found
  the append was a retry (no-op, ``deduplicated=True``), otherwise it is
  a genuine fence and raises.
- **Replay terminates.** :meth:`replay` reads the stream's current
  ``last_seq`` once and stops when caught up, so consuming it eagerly
  (``[r async for r in oplog.replay(...)]``) returns rather than hanging
  on a live subscription. A ``from_seq`` past the end yields nothing. A replay that
  cannot reach that head raises :class:`OpLogError` rather than ending as if it had.
- **Nothing ages out.** The stream sets no ``max_age``, ``max_msgs`` or ``max_bytes``: an op leaves only
  when its owner says no reader needs it again (:meth:`trim`), never because it is old.
- Stream names cannot contain dots; the ``(repo, branch)`` segments are
  sanitized (``.`` -> ``-``) and namespace-prefixed, mirroring
  :func:`threetears.nats.subjects.sanitize_subject_segment`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from nats.errors import Error as NatsError
from nats.js.api import (
    AckPolicy,
    ConsumerConfig,
    DeliverPolicy,
    Header,
    StorageType,
    StreamConfig,
)
from nats.js.errors import APIError
from threetears.observe import contain, get_logger

from threetears.nats._publish import publish_bounded, run_bounded
from threetears.nats.client import DEFAULT_JETSTREAM_PUBLISH_TIMEOUT
from threetears.nats.errors import OpLogError, OpLogSequenceConflict, OpLogTrimmedError, PublishTimeoutError
from threetears.nats.own_consumer import delivered_by_own_consumer, random_consumer_name
from threetears.nats.raw_errors import api_description, api_err_code
from threetears.nats.subjects import Subjects

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from threetears.nats.client import NatsClient

__all__ = ["AppendResult", "OpLog", "OpRecord"]


log = get_logger(__name__)


#: JetStream ``err_code`` for "wrong last sequence" — the in-band signal
#: that an ``Nats-Expected-Last-Sequence`` CAS failed. The *only* safe
#: discriminator for fence #1; every other ``APIError`` must surface as a
#: generic :class:`OpLogError` rather than be mistaken for a CAS conflict.
_WRONG_LAST_SEQUENCE_ERR_CODE: Final[int] = 10071

#: JetStream ``err_code`` for "replicas > 1 not supported in non-clustered
#: mode" — raised when an R3 stream is created against a single-node broker
#: (a dev box / single-node testcontainer). The production intent is R3, but
#: a non-clustered server physically cannot host >1 replica, so creation falls
#: back to a single replica on exactly this error (and only this one).
_REPLICAS_UNSUPPORTED_ERR_CODE: Final[int] = 10074

#: Stream replication factor (R3): durability rides replication, not disk.
#: Falls back to 1 against a non-clustered broker (see
#: :data:`_REPLICAS_UNSUPPORTED_ERR_CODE`).
_NUM_REPLICAS: Final[int] = 3

#: What a nats-py call that reaches the broker raises when the CALL failed, as opposed to the code
#: around it. Every nats-py exception -- a refusal, a deadline, a closed connection -- derives from
#: ``nats.errors.Error``. Two failures leave nats-py as something else: a socket error from the
#: inline flush a publish or request falls back to when the flusher task is gone, as an ``OSError``;
#: and a JetStream API reply that is not JSON (an API prefix or account import answered by something
#: other than JetStream), as the ``JSONDecodeError`` of nats-py's own ``json.loads``. No try body
#: that catches these does file I/O or decodes JSON of ours, so neither hides a bug. Anything else
#: raised there is a bug of ours, and propagates rather than reading as an outage.
_NATS_CALL_FAILURES: Final[tuple[type[Exception], ...]] = (NatsError, OSError, json.JSONDecodeError)

#: A nats-py call run under :func:`~threetears.nats._publish.run_bounded` (or
#: :func:`~threetears.nats._publish.publish_bounded`) fails as one of those, or as the deadline it blew.
_BOUNDED_CALL_FAILURES: Final[tuple[type[Exception], ...]] = (*_NATS_CALL_FAILURES, PublishTimeoutError)

#: Dedup window in seconds — generous (>= minutes) per write-path.md
#: Constants; the expected-last-sequence CAS is the unbounded backstop.
_DEDUP_WINDOW_SECONDS: Final[float] = 300.0

#: Replay fetch batch size and per-fetch timeout (seconds).
_REPLAY_BATCH: Final[int] = 256
_REPLAY_FETCH_TIMEOUT: Final[float] = 2.0
#: fetch timeouts in a row a replay rides out before it reports itself short of the head.
_REPLAY_TIMEOUT_RETRIES: Final[int] = 1
#: what a replay consumer's random name starts with, so an operator can tell whose it is.
_REPLAY_CONSUMER_PREFIX: Final[str] = "oplog-replay-"


@dataclass(frozen=True, slots=True)
class AppendResult:
    """outcome of an :meth:`OpLog.append`.

    :param seq: stream sequence the op occupies (the co-edit version);
        for a deduplicated retry this is the *original* op's sequence
    :ptype seq: int
    :param deduplicated: ``True`` when the append was an at-most-once
        no-op (the ``op_id`` was already in the dedup window); ``False``
        for a fresh append
    :ptype deduplicated: bool
    """

    seq: int
    deduplicated: bool


@dataclass(frozen=True, slots=True)
class OpRecord:
    """one logged operation, as yielded by :meth:`OpLog.replay`.

    :param seq: stream sequence of the op (ordering / version key)
    :ptype seq: int
    :param payload: the op's opaque payload bytes
    :ptype payload: bytes
    :param op_id: the client-assigned dedup key the op was logged with
    :ptype op_id: str
    :param stored_at: when the stream stored the op, by the broker's clock (the timestamp JetStream
        keeps with the message, the same on every replay); ``None`` from a log that does not say
    :ptype stored_at: datetime | None
    """

    seq: int
    payload: bytes
    op_id: str
    stored_at: datetime | None = None


class OpLog:
    """one JetStream-backed append-only op-log for a ``(repo, branch)``.

    instances are produced by :meth:`OpLog.open`; the bare constructor
    is internal. an instance is bound to one stream/subject for its
    client's lifetime; do not cache across client recreations.

    :param client: connected wrapper client owning this op-log
    :ptype client: NatsClient
    :param stream: fully-qualified JetStream stream name (dot-free)
    :ptype stream: str
    :param subject: the single subject the stream is bound to
    :ptype subject: str
    """

    __slots__ = ("_client", "_stream", "_subject")

    def __init__(self, *, client: NatsClient, stream: str, subject: str) -> None:
        self._client = client
        self._stream = stream
        self._subject = subject

    @property
    def stream(self) -> str:
        """fully-qualified JetStream stream name backing this op-log.

        :return: dot-free, namespace-prefixed stream name
        :rtype: str
        """
        return self._stream

    @property
    def subject(self) -> str:
        """the single subject this op-log's stream is bound to.

        :return: dotted subject string
        :rtype: str
        """
        return self._subject

    # ------------------------------------------------------------------
    # opener
    # ------------------------------------------------------------------

    @classmethod
    async def open(cls, *, client: NatsClient, repo: str, branch: str) -> OpLog:
        """open or create the op-log stream for one ``(repo, branch)``.

        idempotent create-or-bind, mirroring
        :meth:`NatsKvBucket.open`: a fresh ``(repo, branch)`` gets a new
        in-memory, R3, single-subject stream with a generous dedup
        window; an existing one is bound. The stream name is the subject
        with dots sanitized to dashes (JetStream stream names forbid
        dots), namespace-prefixed via :meth:`Subjects.oplog`.

        :param client: connected wrapper client
        :ptype client: NatsClient
        :param repo: repository identifier; must be non-empty
        :ptype repo: str
        :param branch: branch / ref name; must be non-empty
        :ptype branch: str
        :return: ready op-log handle
        :rtype: OpLog
        :raises ValueError: if repo or branch is empty
        :raises OpLogError: if stream creation or binding fails
        """
        if not repo:
            raise ValueError("repo must be non-empty")
        if not branch:
            raise ValueError("branch must be non-empty")

        subject_obj = Subjects.oplog(repo, branch)
        subject = str(subject_obj)
        # Stream names cannot contain dots; reuse the subject's already
        # namespace-prefixed, segment-sanitized form and flatten the
        # remaining dotted separators.
        stream = subject.replace(".", "-")

        js = client.jetstream_context()

        def _config(num_replicas: int) -> StreamConfig:
            return StreamConfig(
                name=stream,
                subjects=[subject],
                storage=StorageType.MEMORY,
                num_replicas=num_replicas,
                duplicate_window=_DEDUP_WINDOW_SECONDS,
            )

        try:
            replicas = await cls._create_stream(js, stream=stream, subject=subject, config_for=_config)
            log.info(
                "JetStream op-log stream created",
                extra={
                    "extra_data": {
                        "stream": stream,
                        "subject": subject,
                        "num_replicas": replicas,
                        "dedup_window_seconds": _DEDUP_WINDOW_SECONDS,
                    }
                },
            )
        except OpLogError:
            # Creation genuinely failed; the stream may already exist -- bind to confirm.
            try:
                await js.stream_info(stream)
            except _NATS_CALL_FAILURES as bind_exc:
                raise OpLogError(f"open op-log failed: stream={stream}: bind={bind_exc!r}") from bind_exc
            log.debug(
                "JetStream op-log stream bound (already existed)",
                extra={"extra_data": {"stream": stream, "subject": subject}},
            )

        return cls(client=client, stream=stream, subject=subject)

    @staticmethod
    async def _create_stream(
        js: Any,
        *,
        stream: str,
        subject: str,
        config_for: Callable[[int], StreamConfig],
    ) -> int:
        """create the stream at R3, falling back to 1 replica on a non-clustered broker.

        The production intent is R3 (durability rides replication). A single-node
        broker (dev box / single-node testcontainer) physically cannot host >1
        replica and rejects it with ``err_code`` 10074; on *exactly* that error we
        retry with a single replica so the primitive works on non-clustered infra.
        Any other failure surfaces as :class:`OpLogError` (the caller then tries a
        bind, in case the stream already exists).

        :param js: nats-py JetStream context
        :ptype js: Any
        :param stream: stream name (for diagnostics)
        :ptype stream: str
        :param subject: subject (for diagnostics)
        :ptype subject: str
        :param config_for: builds a :class:`StreamConfig` for a given replica count
        :ptype config_for: Callable[[int], StreamConfig]
        :return: the replica count the stream was actually created with
        :rtype: int
        :raises OpLogError: on any creation failure other than the non-clustered fallback succeeding
        """
        try:
            await js.add_stream(config=config_for(_NUM_REPLICAS))
        except APIError as exc:
            if api_err_code(exc) != _REPLICAS_UNSUPPORTED_ERR_CODE:
                raise OpLogError(f"create op-log stream failed: stream={stream}: {exc!r}") from exc
            log.warning(
                "JetStream broker is non-clustered; op-log stream downgraded R3 -> 1 replica",
                extra={"extra_data": {"stream": stream, "subject": subject}},
            )
            try:
                await js.add_stream(config=config_for(1))
            except _NATS_CALL_FAILURES as retry_exc:
                raise OpLogError(
                    f"create op-log stream failed (single-replica fallback): stream={stream}: {retry_exc!r}"
                ) from retry_exc
            return 1
        except _NATS_CALL_FAILURES as exc:
            raise OpLogError(f"create op-log stream failed: stream={stream}: {exc!r}") from exc
        return _NUM_REPLICAS

    # ------------------------------------------------------------------
    # append (CAS fence #1 + op-id dedup)
    # ------------------------------------------------------------------

    async def append(self, *, payload: bytes, op_id: str, expected_last_seq: int) -> AppendResult:
        """append one op under expected-last-sequence CAS + op-id dedup.

        Publishes with ``Nats-Expected-Last-Sequence`` (fence #1) and
        ``Nats-Msg-Id`` (dedup). ``expected_last_seq=0`` means "expect an
        empty stream".

        - **fresh append** -> ``AppendResult(seq=<new>, deduplicated=False)``.
        - **duplicate op_id within the window** -> at-most-once no-op:
          ``AppendResult(seq=<original>, deduplicated=True)``, no second
          message written.
        - **stale ``expected_last_seq``** -> :class:`OpLogSequenceConflict`
          (fence #1), unless the op_id is already logged (a retry whose
          CAS went stale because the original landed), in which case it
          is treated as the dedup no-op above.

        :param payload: opaque op bytes to log
        :ptype payload: bytes
        :param op_id: client-assigned dedup key, stable across retries; must be non-empty.
            **Caller invariant:** an ``op_id`` identifies exactly one op — distinct ops must
            carry distinct ``op_id`` s. The CAS-conflict path trusts this: a wrong-last-sequence
            append whose ``op_id`` is already logged is treated as a retry no-op (its payload is
            dropped, the original sequence returned), so a client that reused an ``op_id`` for a
            *different* op would lose that write silently.
        :ptype op_id: str
        :param expected_last_seq: stream sequence the appender believes is current (0 == empty); must be >= 0
        :ptype expected_last_seq: int
        :return: append outcome (sequence + dedup flag)
        :rtype: AppendResult
        :raises ValueError: if op_id is empty or expected_last_seq is negative
        :raises OpLogSequenceConflict: if the CAS fails and the op is not a known retry
        :raises OpLogError: on transport / publish failure
        """
        if not op_id:
            raise ValueError("op_id must be non-empty")
        if expected_last_seq < 0:
            raise ValueError(f"expected_last_seq must be >= 0, got {expected_last_seq}")

        js = self._client.jetstream_context()
        headers = {
            Header.EXPECTED_LAST_SEQUENCE: str(expected_last_seq),
            Header.MSG_ID: op_id,
        }
        try:
            # Bounded for the reason `threetears.nats._publish` records: an unacked JetStream
            # publish hangs its caller forever and survives the caller's own cancellation. An
            # op-log append is the worst place to inherit that -- it holds whatever fence the
            # caller is writing under.
            ack = await publish_bounded(
                js,
                self._subject,
                payload,
                timeout=DEFAULT_JETSTREAM_PUBLISH_TIMEOUT.total_seconds(),
                headers=headers,
                stream=self._stream,
            )
        except APIError as exc:
            if api_err_code(exc) != _WRONG_LAST_SEQUENCE_ERR_CODE:
                # Some other JetStream 4xx/5xx (bad stream, bad subject, ...): not a CAS
                # conflict -- never swallow it as one.
                raise OpLogError(f"op-log append failed: stream={self._stream} op_id={op_id}: {exc!r}") from exc
            # Wrong-last-sequence: either a stale fence (genuine conflict) or a retry whose
            # CAS went stale because the original already landed. Discriminate on the dedup
            # key: a logged op_id means it was a retry (no-op); otherwise it is fence #1.
            existing_seq = await self._find_seq_for_op_id(op_id)
            if existing_seq is not None:
                return AppendResult(seq=existing_seq, deduplicated=True)
            raise OpLogSequenceConflict(
                f"op-log append rejected by expected-last-sequence CAS: stream={self._stream} "
                f"op_id={op_id} expected_last_seq={expected_last_seq}: {api_description(exc)}"
            ) from exc
        except _BOUNDED_CALL_FAILURES as exc:
            raise OpLogError(f"op-log append failed: stream={self._stream} op_id={op_id}: {exc!r}") from exc

        return AppendResult(seq=int(ack.seq), deduplicated=bool(ack.duplicate))

    async def _find_seq_for_op_id(self, op_id: str) -> int | None:
        """scan the log for the stored message carrying ``op_id`` and return its seq.

        Used only on the wrong-last-sequence path to tell a duplicate retry apart from a
        genuine fence. Returns the sequence of the first stored message whose
        ``Nats-Msg-Id`` header matches, or ``None`` if the op_id is not logged.

        :param op_id: dedup key to locate
        :ptype op_id: str
        :return: stream sequence of the logged op, or ``None`` if absent
        :rtype: int | None
        :raises OpLogError: on transport failure during the scan, or a scan that ends short of the head --
            an op_id the scan never reached is not proof the append was a genuine fence
        """
        js = self._client.jetstream_context()
        try:
            info = await js.stream_info(self._stream)
        except _NATS_CALL_FAILURES as exc:
            raise OpLogError(f"op-log op_id scan failed (stream_info): stream={self._stream}: {exc!r}") from exc
        # the scan covers what the stream still holds: a retry within the dedup window is near the
        # head, and a trimmed start is not a gap in that question
        async for record in self.replay(from_seq=max(1, int(info.state.first_seq))):
            if record.op_id == op_id:
                return record.seq
        return None

    async def last_seq(self) -> int:
        """The stream's current last sequence (``0`` when empty) — the op-log's authoritative head.

        One ``stream_info`` read (O(1), independent of the log length): the sequence the next
        :meth:`append` will follow, i.e. the value ``expected_last_seq`` must equal. A consumer that
        derives a head from an external record (e.g. a git ``Op-Seq`` trailer) can clamp to this to
        stay in sync when the two diverge — a reset/fresh stream sitting *behind* an ahead-of-it
        external record — instead of wedging on a CAS that can never match the shorter stream.

        :return: the stream's last assigned sequence; ``0`` for an empty/fresh stream
        :rtype: int
        :raises OpLogError: on transport / stream_info failure
        """
        js = self._client.jetstream_context()
        try:
            # Bounded: this is a READ ON A LIVE PATH, not startup. A consumer clamps its fence
            # to this value before appending, so an unresponsive broker hanging here wedges the
            # caller mid-operation with nothing to show for it -- the same shape as the publish
            # wedge, reached through the same flush path that discards CancelledError.
            #
            # The subscription-setup calls elsewhere in this package are deliberately NOT
            # bounded: a hang while opening a stream or a durable consumer stops the process
            # from starting, which an operator sees immediately. It is the calls that wedge a
            # RUNNING system while it still looks healthy that need a ceiling.
            info = await run_bounded(
                lambda: js.stream_info(self._stream),
                timeout=DEFAULT_JETSTREAM_PUBLISH_TIMEOUT.total_seconds(),
                what=f"op-log stream_info on {self._stream}",
            )
        except _BOUNDED_CALL_FAILURES as exc:  # re-raised as the typed OpLogError
            raise OpLogError(f"op-log last_seq failed (stream_info): stream={self._stream}: {exc!r}") from exc
        return int(info.state.last_seq)

    # ------------------------------------------------------------------
    # trim (drop what no reader needs again)
    # ------------------------------------------------------------------

    async def trim(self, *, keep_from: int) -> None:
        """drop every op below ``keep_from``; ``keep_from`` and every op after it stay.

        One JetStream purge up to, not including, ``keep_from``: the stream's ``first_seq`` becomes ``keep_from``
        and its ``last_seq`` does not move, so an append's expected-last-sequence is unchanged and the numbering
        carries on. A :meth:`replay` from below ``keep_from`` is refused after it (:class:`OpLogError`, "purged or
        trimmed"). Trimming to a sequence the stream has already dropped past changes nothing.

        The caller decides what no reader needs again: a ``keep_from`` past the head (``last_seq + 1`` or more)
        empties the stream.

        :param keep_from: the first sequence to keep (1-based); 1 keeps everything
        :ptype keep_from: int
        :return: None
        :rtype: None
        :raises ValueError: if keep_from < 1
        :raises OpLogError: on transport / purge failure
        """
        if keep_from < 1:
            # nats-py sends no ``seq`` for 0, and a purge without one drops the whole stream
            raise ValueError(f"keep_from must be >= 1, got {keep_from}")
        js = self._client.jetstream_context()
        try:
            # bounded for the reason last_seq gives: it runs on a live path (after a push, under the caller's lock)
            await run_bounded(
                lambda: js.purge_stream(self._stream, seq=keep_from),
                timeout=DEFAULT_JETSTREAM_PUBLISH_TIMEOUT.total_seconds(),
                what=f"op-log purge on {self._stream}",
            )
        except _BOUNDED_CALL_FAILURES as exc:  # re-raised as the typed OpLogError
            raise OpLogError(f"op-log trim failed: stream={self._stream} keep_from={keep_from}: {exc!r}") from exc

    # ------------------------------------------------------------------
    # replay (ordered, terminating)
    # ------------------------------------------------------------------

    async def replay(self, from_seq: int) -> AsyncIterator[OpRecord]:
        """replay logged ops in sequence order, starting at ``from_seq``.

        Ordered by stream sequence (``DeliverPolicy.BY_START_SEQUENCE``).
        **Terminates** when caught up to the stream's current last
        sequence (read once up front), so eager consumption returns
        rather than hanging. A ``from_seq`` past the end yields nothing
        and returns cleanly. Read-only (``AckPolicy.NONE``); the
        ephemeral consumer is torn down on exit.

        **Ending normally means the head was reached.** Two fetches in a row that time out (2 s
        each) before the head read up front has been delivered raise :class:`OpLogError` instead,
        after every op delivered so far has been yielded; so does a ``from_seq`` below the
        stream's first sequence, before anything is yielded, since the ops in between were purged
        or trimmed (:class:`OpLogTrimmedError`, which names both sequences). A short replay read
        as complete corrupts materialise and failover.

        The consumer is named at random and a fetched message counts only when it carries that
        consumer's ack reply: any client in the account can get bytes delivered onto the fetch
        inbox, and a forged op replayed into a materialise would be written as if logged.

        :param from_seq: first stream sequence to deliver (1-based); a value past the current end yields nothing
        :ptype from_seq: int
        :return: async iterator over logged ops in sequence order
        :rtype: AsyncIterator[OpRecord]
        :raises ValueError: if from_seq < 1
        :raises OpLogError: on transport / consumer failure, or when the replay ends short of the head
        """
        if from_seq < 1:
            raise ValueError(f"from_seq must be >= 1, got {from_seq}")

        js = self._client.jetstream_context()
        try:
            info = await js.stream_info(self._stream)
        except _NATS_CALL_FAILURES as exc:
            raise OpLogError(f"op-log replay failed (stream_info): stream={self._stream}: {exc!r}") from exc
        last_seq = int(info.state.last_seq)
        if from_seq > last_seq:
            # Past the end (includes an empty stream where last_seq == 0): nothing to yield.
            return
        first_seq = int(info.state.first_seq)
        if from_seq < first_seq:
            # the ops from from_seq up to first_seq are no longer in the stream (purged, trimmed):
            # replaying what is left would hand the consumer a log with its start missing.
            raise OpLogTrimmedError(
                f"op-log replay cannot start at {from_seq}: stream={self._stream} holds seqs "
                f"{first_seq}..{last_seq}; {from_seq}..{first_seq - 1} were purged or trimmed. To recover, delete "
                f"the stream so the next OpLog.open makes it again; the ops it still holds are lost",
                from_seq=from_seq,
                first_seq=first_seq,
                last_seq=last_seq,
            )

        consumer = random_consumer_name(_REPLAY_CONSUMER_PREFIX)
        config = ConsumerConfig(
            name=consumer,
            filter_subject=self._subject,
            deliver_policy=DeliverPolicy.BY_START_SEQUENCE,
            opt_start_seq=from_seq,
            ack_policy=AckPolicy.NONE,
        )
        try:
            # the create nats-py's pull_subscribe makes, with a name this replay chose rather than
            # one nats-py keeps to itself, so each fetched message can be checked against it.
            await js.add_consumer(self._stream, config=config)
            # sender-posture: own-consumer -- an op counts only with the replay consumer's own ack reply
            psub = await js.pull_subscribe_bind(consumer=consumer, stream=self._stream)
        except _NATS_CALL_FAILURES as exc:
            raise OpLogError(f"op-log replay failed (subscribe): stream={self._stream}: {exc!r}") from exc

        try:
            done = False
            last_yielded = from_seq - 1
            timeouts = 0
            while not done:
                try:
                    msgs = await psub.fetch(_REPLAY_BATCH, timeout=_REPLAY_FETCH_TIMEOUT)
                except TimeoutError as exc:
                    timeouts += 1
                    if timeouts <= _REPLAY_TIMEOUT_RETRIES:
                        # NOSILENT: one slow fetch is a broker under load; the next fetch decides, and
                        # a second timeout in a row raises below
                        continue
                    # Reaching here always means the replay stopped short of the head: the
                    # `seq >= last_seq` exit below is the clean terminator, and `from_seq >
                    # last_seq` already returned above, so a timeout can only land with
                    # `last_yielded < last_seq`. nats-py's FetchTimeoutError subclasses builtins
                    # TimeoutError, so this catches it. The cause is not knowable from here --
                    # a purged/expired gap ahead of the head reads identically to a broker too
                    # slow to answer -- and both hand the consumer a short replay, which is the
                    # shape that corrupts materialise / failover (the durability invariant). So
                    # the replay raises: an iteration that ends is a replay that reached the head.
                    raise OpLogError(
                        f"op-log replay ended short of the stream head: stream={self._stream} "
                        f"from_seq={from_seq} last_yielded_seq={last_yielded} last_seq={last_seq}"
                    ) from exc
                except APIError as exc:
                    raise OpLogError(f"op-log replay failed (fetch): stream={self._stream}: {exc!r}") from exc
                # any non-timeout fetch failure surfaces loudly, never as a clean tail
                except _NATS_CALL_FAILURES as exc:
                    raise OpLogError(f"op-log replay failed (fetch): stream={self._stream}: {exc!r}") from exc
                timeouts = 0
                for msg in msgs:
                    if not delivered_by_own_consumer(
                        msg, stream=self._stream, consumer=consumer, receiver="op-log replay"
                    ):
                        continue
                    seq = int(msg.metadata.sequence.stream)
                    headers = msg.headers or {}
                    op_id = headers.get(Header.MSG_ID, "")
                    yield OpRecord(seq=seq, payload=bytes(msg.data), op_id=op_id, stored_at=msg.metadata.timestamp)
                    last_yielded = seq
                    if seq >= last_seq:
                        done = True
                        break
        finally:
            try:
                await psub.unsubscribe()
            except Exception as exc:  # noqa: BLE001 - best-effort teardown of the ephemeral replay consumer
                contain(
                    exc,
                    log=log,
                    what="op-log replay consumer teardown failed (ignored)",
                    extra={"stream": self._stream},
                )
