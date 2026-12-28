"""error hierarchy for the 3tears-nats wrapper.

every public method on :class:`threetears.nats.NatsClient` raises one
of these typed exceptions on failure rather than leaking
``nats-py``-specific exception types to callers. this keeps consumer
code decoupled from the underlying client library and makes it
possible to rev ``nats-py`` without breaking every catch site.
"""

from __future__ import annotations

from enum import StrEnum

__all__ = [
    "ChangeLogKeyMovedError",
    "ChangeLogUpdateRefusedError",
    "KvBucketNotFoundError",
    "KvConfigMismatch",
    "KvError",
    "KvFullError",
    "KvReadRefusedError",
    "KvRollupRefusedError",
    "KvStoreExhaustedError",
    "KvValueTooLargeError",
    "LockLossReason",
    "NamespaceNotConfiguredError",
    "NatsClientError",
    "NoRespondersError",
    "ObjectExistsError",
    "ObjectNotFoundError",
    "ObjectStoreError",
    "ObjectStoreFullError",
    "ObjectStoreNotFoundError",
    "OpLogError",
    "OpLogSequenceConflict",
    "OpLogTrimmedError",
    "PayloadTooLargeError",
    "PublishError",
    "PublishTimeoutError",
    "ReadWindowWaitError",
    "RequestBusyError",
    "RequestError",
    "RequestFailedError",
    "RequestFailureKind",
    "RequestTimeoutError",
    "StreamSubjectsOverlapError",
    "SubscribeError",
]


class NatsClientError(Exception):
    """base class for every 3tears-nats wrapper error.

    callers wanting a single ``except`` clause that catches every
    wrapper-raised condition should catch this base.
    """


class NamespaceNotConfiguredError(NatsClientError):
    """raised when a subject namespace is required but none is configured.

    the subject namespace prefix has no default. configure it explicitly
    by calling :func:`threetears.nats.set_default_namespace`, by
    connecting a :class:`threetears.nats.NatsClient` (which binds its
    configured ``nats_subject_namespace``), or by setting the
    ``THREETEARS_NATS_SUBJECT_NAMESPACE`` environment variable. requiring
    an explicit value prevents two unconfigured deployments from silently
    colliding on the same subjects when they share a NATS cluster.
    """


class StreamSubjectsOverlapError(NatsClientError):
    """raised when a JetStream stream cannot be created because its subjects
    are already claimed by a DIFFERENT stream on the same NATS account.

    a subject belongs to exactly one stream. this is NOT the "stream already
    exists under the same name" case (which is reconciled by updating the
    existing stream's subject set): the requested stream name was never
    created, so updating it would raise a confusing ``NotFoundError`` and mask
    this actionable error. the usual cause is another connection publishing
    over these subjects under the WRONG subject namespace -- e.g. a client that
    did not pass its own ``nats_subject_namespace`` and fell back to a shared
    default, minting a stream that squats the subject space. resolve the
    conflicting stream or correct the namespace. ``__cause__`` carries the
    underlying nats-py exception for diagnostics.
    """


class PublishError(NatsClientError):
    """raised when a publish operation fails.

    wraps any underlying nats-py exception. ``__cause__`` carries
    original exception for diagnostics.
    """


class PublishTimeoutError(PublishError):
    """raised when a publish did not complete inside its deadline.

    Distinct from :class:`PublishError` because the outcome is genuinely
    unknown rather than failed: a JetStream publish that times out waiting for
    its ``PubAck`` may still have been persisted by the broker. A caller
    retrying must therefore treat the message as possibly-already-delivered --
    use a deduplication header (``Nats-Msg-Id``) if exactly-once matters.

    **The publish may also still be running.** ``nats-py``'s flush path
    swallows ``asyncio.CancelledError``, so a publish that has stopped
    responding to cancellation cannot be awaited to completion without
    reproducing the wedge this error exists to break. When that happens the
    wrapper abandons the in-flight task and says so in the log rather than
    blocking its caller on a coroutine that has refused to stop.
    """


class PayloadTooLargeError(PublishError):
    """raised when a publish is bigger than the broker will accept.

    An oversized publish is refused **client-side**, before anything leaves the
    process, by comparing the payload and its headers against the ``max_payload``
    the server advertised in its INFO -- 1 MB on an untuned broker. That refusal
    arrived here as a generic :class:`PublishError` carrying a stringified
    cause, which is the one classification a caller most needs to tell apart:
    "the frame we built is too big" is a bug in what we built, and "the broker
    went away" is an outage. They deserve different log lines, and only one of
    them is worth retrying -- **retrying an oversized publish is an infinite
    loop that logs**, because nothing about the next attempt is smaller.

    The failure is quiet in exactly the deployments that produce it. A room
    frame crossing NATS is published once and fanned out; the publisher's own
    socket already has the content, so the person who caused the frame sees
    everything and the room sees nothing. Single-pod tests never reach the
    publish at all.

    Both numbers are attributes rather than only message text, so a caller can
    act on them -- pick a smaller shape, or say by how much it missed --
    without parsing prose. :attr:`max_payload` is ``None`` when the client
    could not say what the broker advertised.

    :ivar subject: the subject the publish targeted
    :ivar size_bytes: the size of the payload that was refused
    :ivar max_payload: the broker's advertised limit, when known
    """

    def __init__(
        self,
        *,
        subject: str,
        size_bytes: int,
        max_payload: int | None,
    ) -> None:
        """build the error, naming both numbers in the message and on the instance.

        :param subject: the subject the publish targeted
        :ptype subject: str
        :param size_bytes: size of the refused payload
        :ptype size_bytes: int
        :param max_payload: the broker's advertised limit, when known
        :ptype max_payload: int | None
        :return: nothing
        :rtype: None
        """
        limit = f"{max_payload} bytes" if max_payload is not None else "unknown (not connected)"
        if max_payload is not None and size_bytes <= max_payload:
            limit += ", which the message's headers count toward"
        super().__init__(
            f"publish refused as too large: subject={subject}: "
            f"payload is {size_bytes} bytes, broker max_payload is {limit}"
        )
        self.subject = subject
        self.size_bytes = size_bytes
        self.max_payload = max_payload


class SubscribeError(NatsClientError):
    """raised when a subscription operation fails to register.

    not raised for callback-side exceptions during message processing
    (those are routed to deadletter or re-raised by the dispatcher).
    """


class RequestError(NatsClientError):
    """raised when a request/reply round-trip fails.

    covers timeout, no-responders, transport failure, and response
    decode failure. the two failures a caller most often needs to tell
    apart -- nobody is subscribed, versus somebody is but did not answer
    in time -- have their own subclasses below. every one of them still
    IS a ``RequestError``, so an existing ``except RequestError`` keeps
    catching all of them unchanged.
    """


class NoRespondersError(RequestError):
    """raised when a request reaches NATS but nothing is subscribed to the subject.

    distinct from :class:`RequestTimeoutError`, and the distinction is
    operationally load-bearing: "nobody is listening" points at a service
    that never started, was never deployed, or is subscribed on a different
    subject/namespace, while a timeout points at one that IS there and is
    slow or wedged. those send an operator to different places.

    the caller that motivated splitting these apart is an agent registering
    with the agent router at boot: on a cold rollout the router may not have
    subscribed yet, which is an ordinary startup race worth waiting out,
    where a transport failure is not. collapsing both into ``RequestError``
    left "wait and retry" indistinguishable from "give up" except by
    matching on message text.
    """


class RequestTimeoutError(RequestError):
    """raised when a request is delivered but no reply arrives within the timeout.

    the responder exists (contrast :class:`NoRespondersError`) and either did
    not answer, answered too slowly, or answered to a reply subject that never
    got back. retrying is often right; retrying forever is not.
    """


class RequestFailureKind(StrEnum):
    """what a responder whose handler failed told its caller about the work.

    A wire vocabulary as well as a type: the value travels in the failure answer's header, so a member is added,
    never renamed.

    :cvar BUSY: the responder ran out of a resource it waits for; the step that needed it did not run, though
        earlier steps of the handler may have; whether sending again is safe is the caller's to know
    :cvar BROKE: something broke while the request was handled; part of it may have run, so only the caller
        knows whether sending it again is safe
    """

    BUSY = "busy"
    BROKE = "broke"


class RequestFailedError(RequestError):
    """raised AT ONCE when the responder answered that its handler failed, instead of waiting out the timeout.

    The responder's client sends this answer for any request whose handler raised before answering (see
    :meth:`threetears.nats.NatsClient.subscribe`). It carries what failed and how, never why: the error's text,
    which can carry table names or pieces of a statement, stays in the responder's log, on a line that carries
    the same :attr:`reference`. Nothing is sent again for it: the handler may have done part of its work, so
    only the caller knows whether sending again is safe. :class:`RequestBusyError` is the kind on which the
    responder ran out of a resource it waits for: the step that needed it did not run, which often makes sending
    again later safe -- the caller's to judge.

    :ivar subject: the subject the request was sent on
    :ivar kind: what the responder said about the work
    :ivar reference: the short code on the responder's log line for this failure
    """

    def __init__(self, *, subject: str, kind: RequestFailureKind, reference: str) -> None:
        """name the failure in plain words, with the reference that finds the responder's log line.

        :param subject: the subject the request was sent on
        :ptype subject: str
        :param kind: what the responder said about the work
        :ptype kind: RequestFailureKind
        :param reference: the code on the responder's log line
        :ptype reference: str
        :return: nothing
        :rtype: None
        """
        if kind is RequestFailureKind.BUSY:
            text = (
                f"the responder to {subject} ran out of a resource it waits for; the step that needed it did not "
                f"run, though earlier steps may have; whether sending again is safe is the caller's to know "
                f"(reference {reference} in the responder's log)"
            )
        else:
            text = (
                f"the responder to {subject} failed while handling the request, and part of it may have run "
                f"(reference {reference} in the responder's log)"
            )
        super().__init__(text)
        self.subject = subject
        self.kind = kind
        self.reference = reference


class RequestBusyError(RequestFailedError):
    """raised when the responder answered busy: it ran out of a resource it waits for.

    The step that needed the resource did not run; earlier steps of the same handler may have. Whether sending
    again is safe is the caller's to know; the client never sends it again itself.
    """

    def __init__(self, *, subject: str, reference: str) -> None:
        """a :class:`RequestFailedError` of kind :attr:`RequestFailureKind.BUSY`.

        :param subject: the subject the request was sent on
        :ptype subject: str
        :param reference: the code on the responder's log line
        :ptype reference: str
        :return: nothing
        :rtype: None
        """
        super().__init__(subject=subject, kind=RequestFailureKind.BUSY, reference=reference)


class KvError(NatsClientError):
    """raised when a JetStream KV bucket operation fails.

    covers bucket creation, get/put/delete/create/update, and CAS
    conflicts. CAS-specific outcomes (revision-mismatch on update)
    surface as a return-value of ``None`` from
    :meth:`threetears.nats.NatsKvBucket.update`; this exception is
    reserved for transport / bucket-existence failures. a bucket that does not exist
    raises the narrower :class:`KvBucketNotFoundError`, which is still a ``KvError``.

    :cvar server_error_code: the JetStream API error code, when the server ANSWERED the operation with
        a refusal; ``None`` when it did not answer at all (a closed connection, a deadline, no
        responder) or the failure never reached it. Tells "the broker said no" from "the broker is
        unreachable" without the caller importing nats-py.
    """

    server_error_code: int | None = None


class ReadWindowWaitError(KvError):
    """raised when a change log read waited too long for a read window on its connection
    (:mod:`threetears.nats.read_windows`): the reads ahead of it are not moving, said rather than waited on."""


class KvReadRefusedError(KvError):
    """raised when the server refused this connection a read: its grant does not name the subject.

    A NATS permissions violation leaves the connection up and answers the refused request with nothing, so
    the read ends at its deadline; this says that deadline was the refusal (the client heard the violation
    on the read's subject), not an unreachable broker. Retrying cannot fix it: the grant must name the
    subject.

    :ivar subject: the refused subject, as the server reported it
    """

    def __init__(self, message: str, *, subject: str) -> None:
        """record the refused subject.

        :param message: what was refused
        :ptype message: str
        :param subject: the refused subject
        :ptype subject: str
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.subject = subject


class KvBucketNotFoundError(KvError):
    """raised when a KV bucket does not exist: the server ANSWERED that its stream is absent.

    distinct from every other :class:`KvError`, and the distinction is operationally
    load-bearing. an absent bucket is ANSWERED -- JetStream replies not-found -- and for a
    process that only binds a bucket it means the declaring identity has not declared it yet
    (first boot before the hub ran, or a NATS restart that wiped memory storage), which is an
    ordinary startup race worth waiting out. a bucket this principal may not read is never
    answered at all: the request dies on its deadline, and that arrives as a plain
    ``KvError`` naming the grant. collapsing the two left consumers matching nats-py's
    exception class NAMES on ``__cause__`` to tell "wait for the declarer" from "fix the
    grant".

    raised by every 3tears KV path that finds the bucket absent: a bind-only open
    (:meth:`threetears.nats.NatsClient.kv_bucket` / ``ensure_kv_bucket`` with
    ``create_if_missing=False``) once its wait for the declarer is spent, a declaring open
    whose create was not answered and whose bind found nothing, and an operation on a bound
    handle whose stream vanished and could not be bound again. still a ``KvError``, so every
    existing ``except KvError`` keeps catching it unchanged. ``__cause__`` carries the
    nats-py exception the server's answer arrived as, when there was one.

    a consumer holding a RAW nats-py KV handle classifies that handle's failures with
    :func:`threetears.nats.is_bucket_not_found` instead, without importing nats-py itself.

    :ivar bucket: the fully-qualified name of the bucket that does not exist
    """

    def __init__(self, message: str, *, bucket: str) -> None:
        """build the error, carrying the absent bucket's name on the instance.

        :param message: human-readable explanation, naming the bucket and what to check
        :ptype message: str
        :param bucket: fully-qualified name of the absent bucket
        :ptype bucket: str
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.bucket = bucket


class KvFullError(KvError):
    """raised when a KV write is refused because a configured bound is reached: the bucket's own
    ``max_bytes``, or the account's storage limit for the stream's storage type.

    the bucket holds what it holds until keys are deleted or expire, so room comes from fewer keys,
    shorter lifetimes, or a larger bound. a retry, a re-open or a reconnect changes none of that.

    :ivar bucket: the fully-qualified bucket name
    """

    def __init__(self, message: str, *, bucket: str) -> None:
        """build the error, carrying the bucket's name on the instance.

        :param message: human-readable explanation, naming the server's own description
        :ptype message: str
        :param bucket: the fully-qualified bucket name
        :ptype bucket: str
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.bucket = bucket


class KvRollupRefusedError(KvError):
    """raised when a stream refuses a write carrying a rollup header (``Nats-Rollup``): the stream does not
    permit rollups (``allow_rollup_hdrs`` off, or ``deny_purge`` on). The server answers "rollup not
    permitted" and stores nothing.

    the same write is refused every time until the stream's owner permits rollups, so the caller either
    writes without the header or waits for the owner; a retry, a re-open or a reconnect changes nothing.

    :ivar bucket: the fully-qualified bucket name
    """

    def __init__(self, message: str, *, bucket: str) -> None:
        """build the error, carrying the bucket's name on the instance.

        :param message: human-readable explanation, naming the server's own description
        :ptype message: str
        :param bucket: the fully-qualified bucket name
        :ptype bucket: str
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.bucket = bucket


class ChangeLogKeyMovedError(KvError):
    """raised when a change log refuses an append that named its key's last record
    (``Nats-Expected-Last-Subject-Sequence``) and the key's last record is another: another writer appended to the key
    first, or the record named left the log (aged out, or removed once listed). Nothing is stored; the writer reads
    the key's last record again, by key, and appends naming it (plan 2 T7b, option B: each record names its key's
    previous one, so a reader notices a record that went missing, whoever wrote it).

    :ivar bucket: the fully-qualified bucket name
    :ivar key: the key the append was refused under
    """

    def __init__(self, message: str, *, bucket: str, key: str) -> None:
        """build the error, carrying the bucket's name and the key on the instance.

        :param message: human-readable explanation, naming the server's own description
        :ptype message: str
        :param bucket: the fully-qualified bucket name
        :ptype bucket: str
        :param key: the key the append was refused under
        :ptype key: str
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.bucket = bucket
        self.key = key


class ChangeLogUpdateRefusedError(KvError):
    """raised when the change log's owner updates its stream in place (``$JS.API.STREAM.UPDATE.<stream>``) and nothing
    answers: the shape a request the connection is not granted takes, since the server never answers one. The owner
    opens a log declared with its anchor to every key, and raises its bound and turns rollups on, by that update
    (:class:`threetears.nats.kv.NatsChangeLog`), so its grant must carry ``STREAM.UPDATE`` on the log's stream, not
    only ``STREAM.CREATE``. The message names the stream, the subject to grant and the state the log is left in.

    :ivar bucket: the fully-qualified bucket name
    :ivar stream: the log's stream
    """

    def __init__(self, message: str, *, bucket: str, stream: str) -> None:
        """build the error, carrying the bucket's and the stream's names on the instance.

        :param message: human-readable explanation, naming what to grant and the log's state
        :ptype message: str
        :param bucket: the fully-qualified bucket name
        :ptype bucket: str
        :param stream: the log's stream
        :ptype stream: str
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.bucket = bucket
        self.stream = stream


class KvStoreExhaustedError(KvError):
    """raised when a KV write is refused because the server's JetStream has no storage left for the
    stream's storage type (memory or file), whatever the bucket's own bound says.

    every stream on that server shares the shortage, so the remedy is the server's: more storage, or
    less held elsewhere.

    :ivar bucket: the fully-qualified bucket name
    """

    def __init__(self, message: str, *, bucket: str) -> None:
        """build the error, carrying the bucket's name on the instance.

        :param message: human-readable explanation, naming the server's own description
        :ptype message: str
        :param bucket: the fully-qualified bucket name
        :ptype bucket: str
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.bucket = bucket


class KvValueTooLargeError(KvError):
    """raised when a KV write is refused for the size of its value: over the broker's ``max_payload``
    (refused before it leaves the process) or over the stream's ``max_msg_size``.

    the same value is refused every time, so the remedy is a smaller value or a larger limit.

    :ivar bucket: the fully-qualified bucket name
    :ivar size: the refused value's bytes, when the refusal measured it (``None`` otherwise)
    :ivar limit: the limit it passed, when known: the broker's advertised ``max_payload`` for a client-side refusal;
        ``None`` for a server's ``max_msg_size`` refusal, which does not say it
    """

    def __init__(self, message: str, *, bucket: str, size: int | None = None, limit: int | None = None) -> None:
        """build the error, carrying the bucket's name, and the size and limit when known, on the instance.

        :param message: human-readable explanation
        :ptype message: str
        :param bucket: the fully-qualified bucket name
        :ptype bucket: str
        :param size: the refused value's bytes, when measured
        :ptype size: int | None
        :param limit: the limit it passed, when known
        :ptype limit: int | None
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.bucket = bucket
        self.size = size
        self.limit = limit


class ObjectStoreError(NatsClientError):
    """raised when a JetStream Object Store operation fails.

    covers binding, declaring, putting, getting, listing and deleting objects. the narrower
    subclasses below name the outcomes a caller acts on.
    """


class ObjectStoreFullError(ObjectStoreError):
    """raised when a write is refused for want of room: the store at its ``max_bytes``, or the server
    or account out of the storage it reserves.

    the store holds what it holds until objects are deleted, so room comes from deleting what is no
    longer served, or from a larger bound.

    :ivar bucket: the fully-qualified bucket name
    :ivar name: the object whose write was refused
    """

    def __init__(self, message: str, *, bucket: str, name: str) -> None:
        """build the error, carrying the bucket and object names on the instance.

        :param message: human-readable explanation, naming the server's own description
        :ptype message: str
        :param bucket: the fully-qualified bucket name
        :ptype bucket: str
        :param name: the object
        :ptype name: str
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.bucket = bucket
        self.name = name


class ObjectStoreNotFoundError(ObjectStoreError):
    """raised when an Object Store bucket does not exist: the server ANSWERED that its stream is absent.

    for a process that only binds a bucket, the declaring identity has not declared it yet, or a
    NATS restart wiped it (memory storage). a bucket this principal may not reach is never answered
    and arrives as a plain :class:`ObjectStoreError` naming the grant.

    :ivar bucket: the fully-qualified name of the bucket that does not exist
    """

    def __init__(self, message: str, *, bucket: str) -> None:
        """build the error, carrying the absent bucket's name on the instance.

        :param message: human-readable explanation, naming the bucket
        :ptype message: str
        :param bucket: fully-qualified name of the absent bucket
        :ptype bucket: str
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.bucket = bucket


class ObjectNotFoundError(ObjectStoreError):
    """raised when an object is absent from its bucket, or was deleted.

    :ivar bucket: the fully-qualified bucket name
    :ivar name: the object's name
    """

    def __init__(self, message: str, *, bucket: str, name: str) -> None:
        """build the error, carrying the bucket and object names on the instance.

        :param message: human-readable explanation
        :ptype message: str
        :param bucket: fully-qualified bucket name
        :ptype bucket: str
        :param name: the object's name
        :ptype name: str
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.bucket = bucket
        self.name = name


class ObjectExistsError(ObjectStoreError):
    """raised when a put names an object the bucket already holds.

    objects are immutable: a name is written once. a changed object is a new name (a new epoch),
    and replacing one in place would need the stream purge only the bucket's declarer holds.

    :ivar bucket: the fully-qualified bucket name
    :ivar name: the object's name
    """

    def __init__(self, message: str, *, bucket: str, name: str) -> None:
        """build the error, carrying the bucket and object names on the instance.

        :param message: human-readable explanation
        :ptype message: str
        :param bucket: fully-qualified bucket name
        :ptype bucket: str
        :param name: the object's name
        :ptype name: str
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.bucket = bucket
        self.name = name


class KvConfigMismatch(NatsClientError):
    """raised when an existing KV bucket's config differs from the requested one.

    **deliberately NOT a :class:`KvError` subclass, and that is the whole point
    of the type.** :class:`KvError` is what ``BaseCollection``'s L2 accessors
    catch and degrade on -- bucket *resolution* sits inside those catches -- so a
    mismatch raised as a ``KvError`` would be downgraded to a per-operation
    warning and the fleet would run with L2 silently disabled. a "fail loud" the
    caller already swallows is not fail-loud. this type sits beside
    ``KvError`` under :class:`NatsClientError` instead, where nothing on the
    read/write path catches it.

    raised only by the BIND path (``create_if_missing=False``), which is the
    reader's contract: a reader states the config it requires and refuses to run
    against a bucket that does not carry it, rather than silently binding to
    whatever exists. the DECLARING path (``create_if_missing=True``) reconciles
    the same field set in place instead, because a declarer is authorised to fix
    what it finds.

    the compared field set is deliberately narrow -- see
    :data:`threetears.nats.kv.RECONCILED_KV_STREAM_FIELDS`. requested and
    server-side stream config differ on some field on essentially every open, so
    a full comparison would raise forever.
    """


class OpLogError(NatsClientError):
    """raised when a JetStream op-log (WAL) operation fails.

    covers stream creation/binding, append transport failures, and
    replay failures on :class:`threetears.nats.OpLog`. the
    expected-last-sequence CAS conflict (fence #1) is *not* a generic
    op-log failure -- it surfaces as the dedicated
    :class:`OpLogSequenceConflict` subclass so callers can catch the
    fence specifically. this base is reserved for transport /
    stream-existence failures.
    """


class OpLogSequenceConflict(OpLogError):
    """raised when an op-log append fails the expected-last-sequence CAS.

    this is fence #1 of the durable write path: an appender whose
    ``expected_last_seq`` no longer matches the stream's current last
    sequence is rejected **in-band** (a stale / split-brain second
    writer). it is distinct from a duplicate-``op_id`` retry, which is
    an at-most-once no-op and returns
    :class:`threetears.nats.AppendResult` with ``deduplicated=True``
    rather than raising.
    """


class OpLogTrimmedError(OpLogError):
    """raised when an op-log replay asks for ops the stream no longer holds: purged or trimmed below ``from_seq``.

    The stream still numbers on (its ``last_seq`` is where it was), so the gap is not an empty log: a reader
    that wanted the ops from ``from_seq`` cannot be told what they were.

    :ivar from_seq: the first sequence the replay asked for
    :ivar first_seq: the first sequence the stream still holds
    :ivar last_seq: the stream's last sequence
    """

    def __init__(self, message: str, *, from_seq: int, first_seq: int, last_seq: int) -> None:
        """describe the refusal.

        :param message: the error text
        :ptype message: str
        :param from_seq: the first sequence the replay asked for
        :ptype from_seq: int
        :param first_seq: the first sequence the stream still holds
        :ptype first_seq: int
        :param last_seq: the stream's last sequence
        :ptype last_seq: int
        :return: None
        :rtype: None
        """
        super().__init__(message)
        self.from_seq = from_seq
        self.first_seq = first_seq
        self.last_seq = last_seq


class LockLossReason(StrEnum):
    """why a holder stopped holding a KV-backed lock or lease before it let it go.

    Not an error itself: the reason a :class:`~threetears.core.coordination.LockLost` carries, and the one
    :class:`~threetears.core.coordination.HeldLease` reports: one vocabulary for a lost hold, not one
    per primitive. It lives here, beside the KV errors, as a plain value this package's own callers
    can name without core; core re-exports it (``threetears.core.coordination.LockLossReason``, and
    as ``LeaseLossReason``).

    :cvar EXPIRED: the entry was gone at renewal -- it expired (the holder stalled past the
        TTL) and nobody has taken it yet
    :cvar TAKEN: the entry carries another holder's identity (or a value this holder cannot read,
        such as an older release's format), or another write landed between the renewal's read and
        its compare-and-swap -- someone else holds it now
    :cvar RENEWAL_FAILED: renewals kept failing (broker unreachable) until the entry may
        have expired, so the hold can no longer be vouched for
    :cvar MAX_HOLD: the holder kept it past the maximum hold and renewal stopped so the TTL
        could hand it on
    """

    EXPIRED = "expired"
    TAKEN = "taken"
    RENEWAL_FAILED = "renewal_failed"
    MAX_HOLD = "max_hold"
