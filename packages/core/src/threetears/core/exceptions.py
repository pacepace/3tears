"""Data layer exceptions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from threetears.nats.errors import KvError

# re-exported: a package whose dependency pin names core but not interfaces (3tears-scrape) mixes it in from here
from threetears.interfaces.errors import PicklesWhole

if TYPE_CHECKING:
    from threetears.core.utils.write_ledger import LostAdvance

__all__ = [
    "PicklesWhole",
    "ChangeLogKeyRefusedError",
    "ChangeRecordTooLargeError",
    "CommittedEpochHeldError",
    "ConcurrentModificationError",
    "RestoreTooLargeError",
    "CorruptCacheEntry",
    "DataLayerUnavailableError",
    "DataVersionNotReadyError",
    "DataVersionSupersededError",
    "FilelessResetError",
    "GenerationNotCommittedError",
    "L2LostError",
    "GenerationUnavailableError",
    "InvalidL2ScopeError",
    "L2EpochRegressedError",
    "L2WriteRefusedError",
    "LoadCountMismatchError",
    "LoadFilesBusyError",
    "LoadPrefixesTooLargeError",
    "L2ScopeError",
    "L2ScopeNotConfiguredError",
    "SchemaTenantUnknownError",
    "SplitTenancyError",
]


class GenerationUnavailableError(Exception):
    """Raised when a table's write generation cannot be read or advanced.

    A reader treats it as "cannot trust a cached absence": it neither serves a negative-cache
    marker nor records one, and asks L3. A writer surfaces it, because a generation it failed to
    advance leaves older markers valid over the write it just committed.
    """


class ChangeLogKeyRefusedError(PicklesWhole, GenerationUnavailableError):
    """Raised when a pod's tenants cannot read a table's change-log keys: a wiring error, not an outage.

    The pod's reader names no key for the table (a pod of no schema asked for a schema table), or the broker
    refused a key the reader asked for (the pod's grant does not name it: the pod's schema is not the one its
    host grants). Retrying cannot fix either, so the reader remembers it and answers every later read of the
    table at once, without waiting on the broker again, and a collection logs it at ERROR rather than as a
    passing outage.

    :ivar table: the table
    :ivar keys: the change-log keys the reader asked for, empty when it could name none
    :ivar tenants: the pod's tenants, as the reader was wired with them
    """

    def __init__(self, message: str, *, table: str, keys: tuple[str, ...], tenants: object) -> None:
        """record what was refused.

        :param message: what was refused and why
        :ptype message: str
        :param table: the table
        :ptype table: str
        :param keys: the change-log keys the reader asked for
        :ptype keys: tuple[str, ...]
        :param tenants: the pod's tenants (a :class:`~threetears.core.tenancy.PodTenants`)
        :ptype tenants: object
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.table = table
        self.keys = keys
        self.tenants = tenants


class ChangeRecordTooLargeError(PicklesWhole, GenerationUnavailableError):
    """Raised when a change-log record would be past the record bound even after the writer's splitting, or the log
    refused it for its size.

    A commit's rows and a whole-table change's prefixes are split into records that each fit
    (``epoch_change.changed_row_runs``, ``changed_prefix_runs``); what is left past the bound (one row or one prefix
    alone too large, or a built record past it) no record can hold. It is refused before anything of the commit is
    appended, and counted (``threetears_change_log_records_refused_total``, by table): never cut short, never recorded
    as a whole-table change instead. A :class:`GenerationUnavailableError`, as the refusal always was, so every caller
    catching that still catches it.

    A record whose rows carry their values (an L2-first commit) is not held to the record bound: it is the commit
    itself, stored whole. The log's own size refusal of it (``KvValueTooLargeError`` at the append) is this error
    too, counted on the same counter, with the log's limit as :attr:`limit`.

    :ivar table: the table
    :ivar size: the bytes the record (or the row or prefix alone) would take
    :ivar limit: the bytes it may take; ``None`` when the log refused it without saying its limit (a stream's
        ``max_msg_size``)
    """

    def __init__(self, message: str, *, table: str, size: int, limit: int | None) -> None:
        """record what was refused.

        :param message: what was refused, with its size and the limit
        :ptype message: str
        :param table: the table
        :ptype table: str
        :param size: the bytes it would take
        :ptype size: int
        :param limit: the bytes it may take; ``None`` when the log did not say
        :ptype limit: int | None
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.table = table
        self.size = size
        self.limit = limit


class CommittedEpochHeldError(PicklesWhole, GenerationUnavailableError):
    """Raised when a write committed to L3 and its epoch advance failed, and the process's writer ledger now holds
    that advance (:meth:`~threetears.core.utils.write_ledger.WriteLedger.lost_advance`) and retries it until it lands.

    Raised for this write's own advance only, so a caller can tell from the exception itself that THIS write is in L3
    and THIS write's epoch is held, without looking for another held entry of the table (an older one would say
    nothing about this write). A failure the ledger did not take (the commit did not land, the change was refused
    before anything advanced, a retry that is itself the ledger's) raises the error it always did. ``__cause__`` is
    the advance's own failure.

    A pod's write raises it too, from the broker's report: the reply is a success (the write is in L3) naming the
    table in ``generations_failed``, and the hub that made the advance handed its failure to the HUB's ledger, whose
    backstop lands it. A pod makes no advance (it cannot write the epoch bucket), so its own ledger holds nothing for
    it and ``entry`` is ``None``.

    :ivar table: the table
    :ivar entry: this write's entry in this process's ledger; it leaves :attr:`WriteLedger.lost` once a retry lands it.
        ``None`` on a pod: the advance is the broker's hub's to land, not this process's
    """

    def __init__(self, message: str, *, table: str, entry: LostAdvance | None) -> None:
        """record the table and the held entry.

        :param message: why the advance failed, and that it is held
        :ptype message: str
        :param table: the table
        :ptype table: str
        :param entry: this write's entry in this process's ledger; ``None`` when the hub's ledger holds it
        :ptype entry: LostAdvance | None
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.table = table
        self.entry = entry


class RestoreTooLargeError(GenerationUnavailableError):
    """Raised when a lost change log's restore from the change notes would not fit the log with headroom.

    The restore is not attempted: no record of it is appended and the log is not labelled as continuing
    the lost one, so every follower of the lost log stays behind (said and counted) rather than walking a
    partial log as current.
    """


class L2LostError(GenerationUnavailableError):
    """Raised when a table's epoch log is absent from L2: the broker lost it, and nothing put it back.

    An L2-first commit is its change message, so a write meeting it does not commit; the refiller
    puts the log back from L3 at its old sequences. Never answered by starting a new log, which no
    follower could follow from its mark.
    """


class SchemaTenantUnknownError(GenerationUnavailableError):
    """Raised when a write to an agent-schema table would be recorded without the schema it ran in.

    A ``TENANT_BY_SCHEMA`` table's change records are keyed by the schema (``s-<schema>``), the only key that
    table's pods read it under. A record with no schema would go on ``_all``, where none of them reads, so the
    write's followers would never hear of it; the record is refused instead. A process that writes L3 itself names
    its schema with ``CollectionRegistry.set_l3_schema``; a pod's writes go through the broker, which names it.
    """


class SplitTenancyError(TypeError):
    """Raised at class definition when a collection class's tenancy and its ``TableSchema``'s would key one table's
    changes two ways.

    The class's tenancy is what its pod's reader picks the table's keys by (``PodTenants.keys_for``) and what its live
    writes are keyed by. The schema's is what its DDL writes into the table's restore declaration, which the log
    restore and lost-write recovery key the table's changes by (``table_restore``). The class takes the schema's when
    it declares none; a class that declares one the schema contradicts, or that declares one alone over a table
    carrying an epoch whose restored records its own reader would never read (``TENANT_BY_SCHEMA`` over a schema
    declaring none: restored on ``_all``, read under ``s-<schema>``), is refused here, before anything is keyed.
    """


class FilelessResetError(PicklesWhole, Exception):
    """Raised when a writer folding a table's delta files meets a whole-table reset record that names no file.

    Every reset names its file since this release: a writer's own reset its change file (the clear, then its rows), the
    hub's an owed file its owner writes. A record naming neither cannot be folded, and the old answer (rebuild the
    table from L3 at the writer's start) is deleted (owner, 2026-12-03): the writer's start fails with this error,
    counted (``delta_fold_fileless_resets_total``), nothing folded past the record and nothing read from L3.

    :ivar table: the table
    :ivar position: the record's generation token, its position in the epoch log
    """

    def __init__(self, message: str, *, table: str, position: str) -> None:
        """record what was met.

        :param message: what was met and why it is refused
        :ptype message: str
        :param table: the table
        :ptype table: str
        :param position: the record's generation token
        :ptype position: str
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.table = table
        self.position = position


class GenerationNotCommittedError(GenerationUnavailableError):
    """Raised when a generation is asked for a commit that did not land.

    The transaction rolled back, its commit was refused, or the commit's outcome never came back,
    so nothing was written and there is no advance to name. A collection settling such a
    transaction meets this, which is an ordinary outcome rather than a fault in the generation
    store, and logs it as one.
    """


class L2WriteRefusedError(KvError):
    """Raised when L2 refused a write or delete on a collection whose only store L2 is.

    See :attr:`threetears.core.collections.base.BaseCollection.l2_is_the_store`. A
    :class:`~threetears.nats.errors.KvError`, so a handler written for the transport failure
    still catches it; ``__cause__`` carries the refusal itself.
    """


class ConcurrentModificationError(PicklesWhole, Exception):
    """Raised when optimistic locking detects a concurrent modification."""

    def __init__(self, table_name: str, entity_id: Any, expected_timestamp: Any) -> None:
        self.table_name = table_name
        self.entity_id = entity_id
        self.expected_timestamp = expected_timestamp
        super().__init__(
            f"Concurrent modification on {table_name}:{entity_id} (expected date_updated={expected_timestamp})"
        )


class DataLayerUnavailableError(Exception):
    """Raised when persistence layer is unavailable."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class LoadFilesBusyError(DataLayerUnavailableError):
    """Raised when the broker answers an ``l3.load_files`` request ``LOAD_FILES_BUSY``: NOTHING RAN.

    The request queued on its broker replica until its pod's whole wait had passed, so the broker refused it unrun: no
    file fetched, no row committed, no epoch record written. The caller may send the same request again, after a wait
    of its own choosing. The client never sends it again itself: the broker answers busy only in the last half second
    of the pod's wait, so no second send fits inside the load's one wait, and a send past it could commit rows after
    the pod stopped waiting. A :class:`DataLayerUnavailableError`, so every caller catching that still catches it.
    """


class LoadCountMismatchError(PicklesWhole, DataLayerUnavailableError):
    """Raised when the broker answers a load request a success whose rows are not its files' rows.

    Carries each file's count, the declared and the committed, so a caller can tell the files that landed whole from
    the ones whose rows are in question, rather than the request as one failure. A
    :class:`DataLayerUnavailableError`, as before, so every caller catching that still catches it.

    :ivar declared: each file's rows as the request declared them, in request order
    :ivar committed: each file's rows the broker answered it committed, in request order (empty when it named none)
    :ivar rows: every file's rows the broker answered it committed
    """

    def __init__(self, message: str, *, declared: tuple[int, ...], committed: tuple[int, ...], rows: int) -> None:
        super().__init__(message)
        self.declared = declared
        self.committed = committed
        self.rows = rows

    @property
    def files_in_question(self) -> tuple[int, ...]:
        """the request's files (by index) whose committed rows are not their declared rows, or every file when the
        answer named no file's.

        :return: the files' indexes
        :rtype: tuple[int, ...]
        """
        if len(self.committed) != len(self.declared):
            return tuple(range(len(self.declared)))
        return tuple(
            index
            for index, (declared, committed) in enumerate(zip(self.declared, self.committed, strict=True))
            if declared != committed
        )


class LoadPrefixesTooLargeError(PicklesWhole, ValueError):
    """Raised when a load of a table that opts in to delta files names key prefixes past what one change record of it
    holds (``epoch_change.LOAD_KEY_PREFIXES_MAX_BYTES``): NOTHING WAS SENT.

    The hub's broker records a load naming more by its constants, dropping its prefixes, and checks the bound with the
    copy prefixes only on the load's last request, after the others committed. For a table whose copies read each
    change from its delta file, a stopped load recorded that way names no file: a hole no copy can fill. So the pod
    refuses the load before its first request, and the caller names fewer, wider prefixes. A :class:`ValueError`, as
    every other refusal of a load's arguments is.

    :ivar table: the table
    :ivar size: the bytes the load's prefixes take, measured as the broker measures them
        (``epoch_change.key_prefixes_bytes``)
    :ivar limit: the bytes they may take
    :ivar prefixes: how many prefixes the load named, each once
    """

    def __init__(self, message: str, *, table: str, size: int, limit: int, prefixes: int) -> None:
        """record what was refused.

        :param message: what was refused, its size, the bound and what to do
        :ptype message: str
        :param table: the table
        :ptype table: str
        :param size: the bytes the prefixes take
        :ptype size: int
        :param limit: the bytes they may take
        :ptype limit: int
        :param prefixes: how many prefixes the load named
        :ptype prefixes: int
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.table = table
        self.size = size
        self.limit = limit
        self.prefixes = prefixes


class DataVersionSupersededError(DataLayerUnavailableError):
    """Raised when the broker refuses a pod whose data version is older than its space's target.

    FATAL for the pod. Its space has been, or is being, upgraded to a later version of its table
    list, and a pod on the older list must not touch the new tables; a pod on the new version
    replaces it. The broker keeps refusing every request this pod sends, so there is nothing to
    retry. The backend hands this error to its ``on_superseded`` callback once before raising it,
    so the pod runtime -- not whichever caller happened to issue the refused query -- owns the
    exit.

    A subclass of :class:`DataLayerUnavailableError` because, to code that only needs to know the
    data layer is unusable, that is exactly what it is: an existing handler that treats an outage
    as an outage stays correct, while code that must tell the two apart catches this type.
    """


class DataVersionNotReadyError(DataLayerUnavailableError):
    """Raised when the broker refuses a pod whose data version IS its space's target, mid-upgrade.

    TRANSIENT. The pod is at the right version, but the upgrade that brings its space there has
    not finished, so the tables it expects may not exist yet. The pod waits for the upgrade's
    all-clear and retries; it must not exit, which is the whole difference from
    :class:`DataVersionSupersededError` and why the two are separate types.

    A subclass of :class:`DataLayerUnavailableError` for the reason given there: the data layer
    is, for now, unavailable to this pod.
    """


class L2EpochRegressedError(PicklesWhole, RuntimeError):
    """Raised when L3 holds a row ordered after anything the current L2 bucket can write.

    A compare-and-swap write is stored in L3 with the creation time of the L2 stream it won in,
    and L3 refuses any write ordered at or before what it holds. A stream created EARLIER than an
    order L3 already holds -- the broker's clock moved backwards across a restart -- would have
    every write it accepts refused in L3 as superseded while the caller was told it succeeded.
    :meth:`BaseCollection.l2_cas_mutate` raises this instead, before touching L2, so the loss is
    loud rather than silent.

    :ivar table_name: the collection's table
    :ivar entity_id: the row whose stored order is ahead
    :ivar stored_epoch: the epoch L3 holds
    :ivar bucket_epoch: the current bucket's creation time
    """

    def __init__(self, table_name: str, entity_id: Any, stored_epoch: Any, bucket_epoch: Any) -> None:
        self.table_name = table_name
        self.entity_id = entity_id
        self.stored_epoch = stored_epoch
        self.bucket_epoch = bucket_epoch
        super().__init__(
            f"{table_name}:{entity_id} is stored in L3 under L2 epoch {stored_epoch}, later than the current "
            f"bucket's creation time {bucket_epoch}; every write would be refused as superseded. The broker's "
            f"clock moved backwards across a restart -- correct it, or recreate the bucket once it is ahead"
        )


class L2ScopeError(RuntimeError):
    """Base for the two ways a registry's L2 key scope can be wrong.

    **Deliberately not a subclass of** :class:`threetears.nats.errors.KvError`, and that is the
    whole reason it is its own hierarchy. Four of the five :meth:`BaseCollection.l2_key` call
    sites (``_get_from_l2`` / ``_save_to_l2`` / ``_delete_from_l2`` / ``delete_l2_entry``) sit
    inside ``except KvError`` handlers that degrade to a warning, so a ``KvError`` raised here
    would be swallowed and the fleet would run with L2 silently off -- the exact degradation
    the fail-loud decision exists to prevent. The fifth (``l2_cas_mutate``) deliberately does
    NOT degrade, because L2 is the source of truth there, so a ``KvError`` would additionally
    be inconsistent between the five: swallowed at four sites and propagating at the one where
    a missing scope matters most. A distinct type behaves identically at all five.
    """


class L2ScopeNotConfiguredError(L2ScopeError):
    """Raised when a registry holds an L2 client but no ``kv_key_scope``.

    The primary raise site is :meth:`CollectionRegistry.configure`, evaluated over merged
    registry state -- wiring time, where the process can still fail its startup. The backstop
    raise in :meth:`BaseCollection.l2_key` covers the ``nats_client=``-direct construction path,
    which never calls ``configure`` at all.
    """


class InvalidL2ScopeError(L2ScopeError):
    """Raised when a supplied ``kv_key_scope`` falls outside the scope grammar.

    The scope is the leading NATS subject TOKEN of ``$KV.{bucket}.{scope}.{table}.{body}``, so
    the grammar it is checked against (``threetears.nats.KV_KEY_SCOPE_GRAMMAR``) is stricter
    than the JetStream KV key grammar: a scope carrying ``.`` renders two tokens and silently
    stops matching the per-principal ``$KV.{bucket}.{scope}.>`` grant.
    """


class CorruptCacheEntry(PicklesWhole, Exception):
    """Raised when an L2 value cannot be decoded back into the types it claims to hold.

    Deliberately NOT a data-layer outage and not a caller error. L2 is a cache: an entry that
    will not decode is a corrupt cache entry, and the correct response to one is to stop
    serving it, not to fail the read. Every read path in :class:`BaseCollection` catches this
    and falls through to L3, which is authoritative.

    That is the whole reason it exists as its own type. The alternatives both looked reasonable
    and were both worse: letting the underlying ``ValueError`` propagate turns one poisoned key
    into a failed read that L1 or L3 could have served, and swallowing it to return the raw
    undecoded value hands the caller a string where it declared a ``datetime``, which fails far
    from here and usually at the database border.
    """

    def __init__(self, table_name: str, column: str, value: Any) -> None:
        self.table_name = table_name
        self.column = column
        self.value = value
        super().__init__(f"{table_name}.{column} holds a value that will not decode: {value!r}")
