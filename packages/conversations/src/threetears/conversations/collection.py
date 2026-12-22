"""
ConversationsCollection -- three-tier CRUD for :class:`Conversation`.

mirrors the shape of :class:`~threetears.agent.memory.collections.
MemoriesCollection`: L1 SQLite (pod-local) in front of L2 NATS KV in
front of L3 YugabyteDB, with a :class:`WriteBuffer` batching writes.
the collection is agent-scoped; the underlying asyncpg pool is
expected to have ``search_path`` already set to the per-agent
schema by the L3 broker before the collection is constructed.

CRUD is generated from :attr:`ConversationsCollection.schema` via
:class:`SchemaBackedCollection`. the CAS-fenced UPDATE path uses the
``date_updated`` column so concurrent writers race correctly rather
than silently overwriting each other; the insert path is a
``INSERT ... ON CONFLICT (id) DO UPDATE`` upsert so re-ingest of a
known conversation is safe.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar
from uuid import UUID

from threetears.conversations.entity import Conversation
from threetears.core.collections.flush import WriteBuffer
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.keyed import (
    Count,
    Fragment,
    Sort,
    TextRank,
    aggregate_keyed,
    prefix_conditions,
    read_by,
    read_nearest,
)
from threetears.core.eviction import Declared, Policy

if TYPE_CHECKING:
    from threetears.conversations.buffer import ConversationWriteBuffer
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    INT_TYPE,
    JSONB_TYPE,
    STRING_TYPE,
    TSVECTOR_TYPE,
    UUID_TYPE,
    CheckDef,
    Column,
    ForeignKeyDef,
    SchemaBackedCollection,
    TableSchema,
)
from threetears.core.collections.schema_backed import (
    Index as SchemaIndex,
)
from threetears.core.config import CoreConfig
from threetears.core.data.gin import gin_filter
from threetears.core.tenancy import TENANT_BY_SCHEMA
from threetears.observe import get_logger

__all__ = [
    "ConversationsCollection",
]

log = get_logger(__name__)

# Allow-list mapping ``search(date_field=...)`` values to real column
# names. Lookups go through this map so a caller can never inject a
# column expression into the date predicate -- an unknown value raises
# rather than reaching the SQL.
_SEARCH_DATE_COLUMNS: dict[str, str] = {
    "created": "date_created",
    "updated": "date_updated",
}


class ConversationsCollection(SchemaBackedCollection[Conversation]):
    """three-tier collection for :class:`Conversation` entities.

    the collection is the sole writer to the ``conversations`` table:
    memory and agent-tools packages read conversations through it (or
    via their own foreign-key joins) but never mutate the table
    directly. inserts are upserts keyed on ``id`` so re-ingest is
    safe. CRUD comes from the declarative :class:`TableSchema`;
    domain query :meth:`find_by_user` stays on the subclass because
    its filtered SELECT/ORDER is per-collection.

    :param registry: shared collection registry providing L1 / L3
        handles
    :ptype registry: CollectionRegistry
    :param config: :class:`CoreConfig` controlling flush strategy and
        cache behaviour
    :ptype config: CoreConfig
    :param postgres_pool: asyncpg pool bound to the per-agent schema
    :ptype postgres_pool: Any
    :param nats_client: connected NATS client for L2 propagation, or
        ``None`` in test harnesses
    :ptype nats_client: Any
    :param write_buffer: optional shared :class:`WriteBuffer` for
        bounded-concurrency flushing
    :ptype write_buffer: WriteBuffer | None
    """

    tenancy = TENANT_BY_SCHEMA

    # rationale: ``attach_write_buffer`` wires a back-reference to a
    # pre-constructed ``ConversationWriteBuffer``; it neither reads
    # nor writes table rows, so the partition-column gate has nothing
    # to enforce.
    partition_exempt_methods: ClassVar[frozenset[str]] = frozenset(
        {"attach_write_buffer"},
    )
    # v0.8.0 hygiene enrichment: ``search_vector`` (TSVECTOR,
    # immutable, trigger-maintained per v005 migration);
    # ``language`` server default ``'english'`` matches v006
    # migration. Indexes mirror the migrations after the held
    # contract step (v014 drops v001's ``idx_conv_customer`` and
    # ``idx_conv_status`` and v011's ``idx_conv_parent``, which no read
    # uses): ``idx_conv_user`` (composite by date_created) and v012/v013's
    # agent-led indexes. There is no GIN over
    # ``search_vector``: v010 dropped the one v005 created, because
    # :meth:`search` filters through ``gin_filter`` (YugabyteDB's ybgin
    # refuses a multi-entry scan), so the index had no reader.
    # v0.8.0 shard 04.6: the bare-``id`` PK column was renamed to
    # ``conversation_id`` to standardize on ``<entity>_id`` across all
    # entity tables (matches the JSON API contract).
    primary_key_column: str | tuple[str, ...] = ("agent_id", "conversation_id")
    schema = TableSchema(
        name="conversations",
        primary_key=("agent_id", "conversation_id"),
        columns=[
            Column("agent_id", UUID_TYPE, partition=True),
            Column("conversation_id", UUID_TYPE),
            Column("customer_id", UUID_TYPE, immutable=True),
            Column("user_id", UUID_TYPE, immutable=True),
            Column("channel_type", STRING_TYPE, immutable=True, max_length=50),
            Column("conversation_ref", STRING_TYPE, nullable=True, immutable=True, max_length=500),
            Column("name", STRING_TYPE, nullable=True),
            # v008: mutable FK into the app-agnostic ``folders`` table
            # (a generic Folder primitive). conversations are
            # filed / moved / unfiled over their lifetime, so unlike
            # ``conversation_ref`` this column is NOT immutable.
            Column("folder_id", UUID_TYPE, nullable=True),
            Column("status", STRING_TYPE, max_length=20),
            Column("summary", STRING_TYPE, nullable=True),
            Column(
                "search_vector",
                TSVECTOR_TYPE,
                nullable=True,
                immutable=True,
            ),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
            Column("date_last_message", DATETIMETZ_TYPE, nullable=True),
            Column("metadata", JSONB_TYPE, nullable=True),
            # v002 adds it NOT NULL DEFAULT 0, so rows written before it read 0; the declaration
            # carries the same default so it is the migrated table
            Column("message_count", INT_TYPE, server_default="0"),
            # v006: postgres FTS tokenizer config for the conversation
            # name (and any future name-derived tsvector signals).
            # Default ``'english'``; valid values are any installed
            # ``pg_ts_config`` entry (``simple``, ``spanish``, ``french``,
            # ``german``, etc.). The trigger function rebuilds the
            # search_vector on UPDATE OF this column too, so flipping
            # language re-tokenizes lazily.
            Column("language", STRING_TYPE, server_default="'english'::text"),
            # v011: what started the conversation -- an object type word
            # (the consumer's vocabulary) plus its id. both NULL or both
            # set (the v011 CHECK). declared last so every earlier bind
            # position is unchanged.
            Column("parent_type", STRING_TYPE, nullable=True),
            Column("parent_id", UUID_TYPE, nullable=True),
            # v016: the yolo switch -- who turned it on (an address) and
            # when; both NULL (off) or both set (the v016 CHECK). declared
            # last so every earlier bind position is unchanged.
            Column("yolo_by", STRING_TYPE, nullable=True),
            Column("yolo_since", DATETIMETZ_TYPE, nullable=True),
        ],
        cas_column="date_updated",
        # v009: a folder's deletion unfiles its conversations
        foreign_keys=(ForeignKeyDef(("folder_id",), "folders", ("folder_id",), on_delete="SET NULL"),),
        # v011 and v016: each pair both NULL or both set
        checks=(
            CheckDef("conversations_parent_set_together", "(parent_type IS NULL) = (parent_id IS NULL)"),
            CheckDef("conversations_yolo_set_together", "(yolo_by IS NULL) = (yolo_since IS NULL)"),
        ),
        indexes=(
            # one person's conversations by owner alone: the hub's person erasure (OWNED_CONVERSATIONS_SQL). A user
            # merge's repoint under the schema's agent reads v012's agent-led idx_conv_agent_user_* instead
            SchemaIndex(
                "idx_conv_user",
                "user_id",
                "date_created",
                purpose="src/aibots/hub/customers/person_erasure.py::_anonymize_checkpoints",
                plan_test="packages/conversations/tests/integration/test_index_plans.py::test_conv_user",
                reason="conversations carries twelve indexes: one person's conversations by owner, for an erasure",
            ),
            # v012: the listing's sorts (Pace's ruling B). status and date_created under the agent, agent+user and
            # agent+status pins; date_updated under the agent only (a user / status filter walks it and filters);
            # message_count's sort is deprecated and has none. Each ends in the page's tie-break.
            SchemaIndex(
                "idx_conv_agent_created",
                "agent_id",
                "date_created",
                "conversation_id",
                purpose="src/aibots/hub/admin/conversations.py::fetch_conversation_page",
                plan_test="packages/conversations/tests/integration/test_index_plans.py::test_conv_agent_created",
                reason="conversations carries twelve indexes: one agent's conversations by creation date",
            ),
            SchemaIndex(
                "idx_conv_agent_status",
                "agent_id",
                "status",
                "conversation_id",
                purpose="src/aibots/hub/admin/conversations.py::fetch_conversation_page",
                plan_test="packages/conversations/tests/integration/test_index_plans.py::test_conv_agent_status",
                reason="conversations carries twelve indexes: one agent's conversations by status, or of one status",
            ),
            SchemaIndex(
                "idx_conv_agent_user_created",
                "agent_id",
                "user_id",
                "date_created",
                "conversation_id",
                purpose=(
                    "src/aibots/hub/admin/conversations.py::fetch_conversation_page; "
                    "packages/core/src/threetears/core/collections/merge.py::repoint_user_rows; "
                    "packages/conversations/src/threetears/conversations/collection.py::"
                    "ConversationsCollection.find_by_user; "
                    "packages/conversations/src/threetears/conversations/collection.py::"
                    "ConversationsCollection.search"
                ),
                plan_test="packages/conversations/tests/integration/test_index_plans.py::test_conv_agent_user_created",
                reason="conversations carries twelve indexes: one user's conversations by creation date",
            ),
            SchemaIndex(
                "idx_conv_agent_user_status",
                "agent_id",
                "user_id",
                "status",
                "conversation_id",
                purpose="src/aibots/hub/admin/conversations.py::fetch_conversation_page",
                plan_test="packages/conversations/tests/integration/test_index_plans.py::test_conv_agent_user_status",
                reason="conversations carries twelve indexes: one user's conversations by status",
            ),
            SchemaIndex(
                "idx_conv_agent_status_created",
                "agent_id",
                "status",
                "date_created",
                "conversation_id",
                purpose="src/aibots/hub/admin/conversations.py::fetch_conversation_page",
                plan_test="packages/conversations/tests/integration/test_index_plans.py::test_conv_agent_status_created",
                reason="conversations carries twelve indexes: one status's conversations by creation date",
            ),
            SchemaIndex(
                "idx_conv_agent_updated",
                "agent_id",
                "date_updated",
                "conversation_id",
                purpose="src/aibots/hub/admin/conversations.py::fetch_conversation_page",
                plan_test="packages/conversations/tests/integration/test_index_plans.py::test_conv_agent_updated",
                reason="conversations carries twelve indexes: one agent's conversations by last update, the one "
                "index the per-message date_updated write pays for",
            ),
            # v013: a folder's conversations and one ref's, newest first (each read every conversation of the agent)
            SchemaIndex(
                "idx_conv_agent_folder_created",
                "agent_id",
                "folder_id",
                "date_created",
                "conversation_id",
                purpose=(
                    "packages/conversations/src/threetears/conversations/collection.py::"
                    "ConversationsCollection.find_by_folder; "
                    "packages/conversations/src/threetears/conversations/collection.py::"
                    "ConversationsCollection.count_by_folder"
                ),
                plan_test="packages/conversations/tests/integration/test_index_plans.py::test_conv_agent_folder_created",
                reason="conversations carries twelve indexes: one folder's conversations, newest first, and its count",
            ),
            SchemaIndex(
                "idx_conv_agent_ref_created",
                "agent_id",
                "channel_type",
                "conversation_ref",
                "date_created",
                "conversation_id",
                purpose="packages/conversations/src/threetears/conversations/collection.py::"
                "ConversationsCollection.find_by_ref",
                plan_test="packages/conversations/tests/integration/test_index_plans.py::test_conv_agent_ref_created",
                reason="conversations carries twelve indexes: one ref's conversations on a channel, newest first",
            ),
            # v015: the refs starting with a prefix on a channel, a code-point range (each read the agent's channel)
            SchemaIndex(
                "idx_conv_agent_ref_c",
                "agent_id",
                "channel_type",
                "conversation_ref",
                asc=("conversation_ref",),
                collate=(("conversation_ref", "C"),),
                purpose="packages/conversations/src/threetears/conversations/collection.py::"
                "ConversationsCollection.find_by_ref_prefix",
                plan_test="packages/conversations/tests/integration/test_index_plans.py::test_conv_agent_ref_c",
                reason="conversations carries thirteen indexes: a family of refs on a channel, by their prefix",
            ),
        ),
        l1_eviction=Declared(Policy.EVICTABLE, "rows cached on a read by key; a miss reads L2/L3 and refills"),
    )

    def __init__(
        self,
        registry: CollectionRegistry,
        config: CoreConfig,
        postgres_pool: Any,
        nats_client: Any = None,
        write_buffer: WriteBuffer | None = None,
    ) -> None:
        """initialize the collection and register it with the registry.

        the ``postgres_pool`` kwarg is stored onto ``self.l3_pool`` so
        the generic CRUD path finds the pool uniformly with siblings
        that resolve the pool through the registry.

        :param registry: shared collection registry
        :ptype registry: CollectionRegistry
        :param config: core config driving flush behaviour
        :ptype config: CoreConfig
        :param postgres_pool: asyncpg pool bound to the agent schema
        :ptype postgres_pool: Any
        :param nats_client: optional connected NATS client
        :ptype nats_client: Any
        :param write_buffer: optional shared write buffer
        :ptype write_buffer: WriteBuffer | None
        """
        super().__init__(registry, config, nats_client, write_buffer)
        self.l3_pool = postgres_pool
        # ConversationWriteBuffer for cross-conversation pod-wide
        # batched writes (data-layer-task-01 sub-task 3). attached
        # lazily by callers via :meth:`attach_write_buffer`; remains
        # ``None`` in pure-CRUD test harnesses that do not need
        # batching. distinct from BaseCollection._write_buffer (the
        # generic flush primitive); this attribute is the optional
        # cross-conversation batcher.
        self._conversation_write_buffer: ConversationWriteBuffer | None = None

    def attach_write_buffer(
        self,
        buffer: ConversationWriteBuffer,
    ) -> None:
        """attach a :class:`ConversationWriteBuffer` for delegated batching.

        callers that constructed the collection then constructed the
        buffer (because the buffer takes the collection in its
        constructor) wire the back-reference here so
        :meth:`enqueue_message_recorded` has a target. constructor
        circular-init avoidance.

        :param buffer: cross-conversation write buffer
        :ptype buffer: ConversationWriteBuffer
        :return: nothing
        :rtype: None
        """
        self._conversation_write_buffer = buffer

    async def enqueue_message_recorded(
        self,
        *,
        agent_id: UUID,
        conversation_id: UUID,
        at: datetime,
        role: str,
    ) -> None:
        """delegate one observed message to the attached write buffer.

        no-op when no buffer is attached. the buffer accumulates
        deltas across every conversation the pod is multiplexing and
        flushes opportunistically (timer / threshold / shutdown);
        callers that need an immediate write should construct the
        entity, call :meth:`Conversation.record_message`, and call
        :meth:`save_entity` directly.

        :param agent_id: agent partition the conversation lives in
        :ptype agent_id: UUID
        :param conversation_id: conversation UUID
        :ptype conversation_id: UUID
        :param at: timestamp the message was observed at
        :ptype at: datetime
        :param role: short actor token (``user`` / ``assistant`` / ...)
        :ptype role: str
        :return: nothing
        :rtype: None
        """
        if self._conversation_write_buffer is None:
            return
        await self._conversation_write_buffer.enqueue(
            agent_id=agent_id,
            conversation_id=conversation_id,
            at=at,
            role=role,
        )

    @property
    def table_name(self) -> str:
        """return the table name for this collection.

        :return: ``"conversations"``
        :rtype: str
        """
        return "conversations"

    @property
    def entity_class(self) -> type[Conversation]:
        """return the entity class this collection produces.

        :return: :class:`Conversation`
        :rtype: type[Conversation]
        """
        return Conversation

    async def search(
        self,
        agent_id: UUID,
        user_id: UUID,
        query: str,
        *,
        limit: int = 20,
        offset: int = 0,
        include_closed: bool = False,
        query_language: str = "english",
        date_field: str = "created",
        date_after: datetime | None = None,
        date_before: datetime | None = None,
    ) -> list[Conversation]:
        """full-text search across conversations the user participates in.

        delegates to postgres' ``search_vector @@ websearch_to_tsquery``
        on the ``conversations.search_vector`` column populated by the
        v005 trigger. results come from L3 ordered by ``ts_rank_cd``
        descending (most relevant first), then ``date_updated`` desc, then
        the conversation's id, so the order (and a page) is total.

        the FTS query uses ``websearch_to_tsquery`` (not
        ``plainto_tsquery`` or ``to_tsquery``) so user-typed input
        survives the boundary without breaking on operators -- spaces
        become AND, ``OR`` becomes OR, leading ``-`` becomes NOT,
        double-quoted phrases become phrase queries. matches postgres'
        documented "search-engine-style" parser. queries shorter than
        the minimum useful tokenization length (2 chars) return empty;
        callers that want substring matching on shorter inputs use
        their own ILIKE fallback.

        scope: the WHERE clause pins ``user_id = $2`` so cross-user
        leakage is impossible at the SQL boundary. ``agent_id`` is the
        partition column on ``conversations``; supplying it explicitly
        keeps the lookup inside one agent's slice (matches
        :meth:`find_by_user`). closed conversations are excluded by
        default to match the typical "search my open chats" UX; pass
        ``include_closed=True`` to widen the scan.

        product consumers that need a wider search (also FTS into
        message bodies, hybrid with vector similarity, etc.) compose
        this method's result with their own per-product joins -- 3tears
        does not pin a canonical ``messages`` table so the framework
        cannot do the join itself.

        :param agent_id: agent partition the conversations belong to
        :ptype agent_id: UUID
        :param user_id: user whose conversations to scope the search to
        :ptype user_id: UUID
        :param query: free-text search query (passed to
            ``websearch_to_tsquery``)
        :ptype query: str
        :param limit: maximum rows to return (default 20)
        :ptype limit: int
        :param offset: pagination offset (default 0)
        :ptype offset: int
        :param include_closed: include closed / archived conversations
            in the search scope (default False)
        :ptype include_closed: bool
        :param query_language: postgres FTS config name used to
            tokenize the query (``'english'``, ``'spanish'``, ``'french'``,
            etc.; default ``'english'``). The conversations' stored
            search_vector is tokenized per-row via the language column
            (v006 migration). For mono-language deployments leave the
            default and both sides match. For polyglot deployments the
            caller passes the user's preferred language; matches
            against same-language rows are precise, cross-language
            matches are tokenized differently and may degrade in
            quality but don't crash. It must be a configuration's name
            (an identifier, plain or schema-qualified): the rank writes
            it into the statement as a literal, so anything else raises
            ``ValueError`` before the DB is touched. It is not checked
            against ``pg_ts_config`` -- a misspelt name surfaces as a
            clean postgres error rather than a silent
            wrong-tokenization match
        :ptype query_language: str
        :param date_field: which timestamp the date bounds filter on --
            ``"created"`` (when the conversation started; default) or
            ``"updated"`` (last activity). Selected from a fixed column
            map, never interpolated, so it cannot carry SQL. Raises
            ``ValueError`` for any other value.
        :ptype date_field: str
        :param date_after: when set, restrict to conversations whose
            chosen ``date_field`` is at or after this instant (inclusive
            lower bound). ``None`` leaves the lower bound open.
        :ptype date_after: datetime | None
        :param date_before: when set, restrict to conversations whose
            chosen ``date_field`` is at or before this instant (inclusive
            upper bound). ``None`` leaves the upper bound open. Combine
            with ``date_after`` for a closed date range.
        :ptype date_before: datetime | None
        :return: matching conversations, most-relevant-first
        :rtype: list[Conversation]
        """
        # Defensive: an empty / whitespace-only query would match every
        # row via FTS' empty-query semantics. Return [] explicitly so
        # callers do not accidentally surface every conversation.
        if not query or not query.strip():
            return []

        # The match is a filter, not a GIN index scan: the user types OR / NOT here, and YugabyteDB's GIN index refuses
        # any query needing more than one required entry (threetears.core.data.gin). The language stays a bind there;
        # the rank (TextRank) writes it as a literal, so TextRank refuses one that is not a configuration's name.
        where = [
            Fragment(gin_filter("search_vector @@ websearch_to_tsquery($1::regconfig, $2)"), (query_language, query)),
        ]
        if not include_closed:
            where.append(Fragment("status != $1", ("closed",)))
        # Date bounds apply to whichever timestamp the caller chose:
        # ``"created"`` (when the conversation started) or ``"updated"``
        # (last activity). The column name is selected from a fixed map,
        # never interpolated from raw input, so the predicate can never
        # carry caller-controlled SQL.
        date_column = _SEARCH_DATE_COLUMNS.get(date_field)
        if date_column is None:
            msg = f"date_field must be one of {sorted(_SEARCH_DATE_COLUMNS)}; got {date_field!r}"
            raise ValueError(msg)
        if date_after is not None:
            where.append(Fragment(f"{date_column} >= $1", (date_after,)))
        if date_before is not None:
            where.append(Fragment(f"{date_column} <= $1", (date_before,)))

        # One user's conversations under one agent (idx_conv_agent_user_created's leading pins), the matches ranked best
        # first. The rank names no index: the user's slice is read by its pins and sorted, as the hand-written
        # ``ORDER BY rank DESC, date_updated DESC LIMIT $4 OFFSET $5`` sorted it. Ties on (rank, date_updated) came in
        # the engine's order; they now come in the key's (conversation_id), so a page boundary is stable. The offset
        # is the first ``offset`` rows of the ranked ``limit + offset``, sliced off here: what OFFSET skipped.
        # WHY one ranked statement, as before (use-the-helper / no-whole-reads, C5 2026-11-15): the same plan as the
        # hand-written one, so the same cost. Measured interleaved, 25 runs a query (one user holding 20,000 of an
        # agent's 100,000 conversations, four queries incl. OR / NOT and offsets 0-40): PostgreSQL 0.99-1.03x the old
        # statement (15-30 ms), YugabyteDB 1.00-1.01x (63-81 ms); scratchpad c5/speed-postgres.txt, speed-yugabyte.txt.
        # Equivalence with the old statement on both engines: tests/integration/test_same_results_search.py.
        rows = (
            await read_nearest(
                self.required_l3_pool,
                "conversations",
                by={"agent_id": agent_id, "user_id": user_id},
                nearest=TextRank(
                    "search_vector",
                    query,
                    rank="rank",
                    config=query_language,
                    then=(Sort("date_updated", descending=True), "conversation_id"),
                ),
                limit=limit + offset,
                where=where,
                records=True,
            )
        )[offset:]
        entities: list[Conversation] = []
        for row in rows:
            data = self._coerce_row(dict(row))
            # ``rank`` is a derived projection from the SELECT, not a
            # column on the entity -- strip it before the entity builds
            # itself so a future entity-level audit doesn't think
            # ``rank`` is supposed to be there.
            data.pop("rank", None)
            entity = self.entity_class(data, is_new=False, collection=self)
            entity.original_date_updated = data.get("date_updated")
            # Search hits are not written to L2. A row read here can be older than a write that
            # landed after the query, and an unfenced put would serve it to every reader; the
            # click-through ``get(pk)`` seeds L2 at the key's revision, so it cannot.
            entities.append(entity)
        return entities

    async def find_by_user(
        self,
        agent_id: UUID,
        user_id: UUID,
        include_closed: bool = False,
    ) -> list[Conversation]:
        """fetch every conversation owned by the given user under one agent.

        results come from L3 (the source of truth for historical rows)
        and are NOT promoted into L2 (see ``search``); a later ``get`` seeds the cache
        tier. ordering is newest-first. ``agent_id`` is the partition
        column on the ``conversations`` table; the caller supplies it
        explicitly so the lookup stays inside one agent's data slice
        and the partition predicate is enforced at the SQL boundary.

        :param agent_id: agent partition the conversations belong to
        :ptype agent_id: UUID
        :param user_id: user whose conversations to fetch
        :ptype user_id: UUID
        :param include_closed: include closed / archived conversations
        :ptype include_closed: bool
        :return: conversations owned by ``user_id`` under ``agent_id``
        :rtype: list[Conversation]
        """
        if include_closed:
            rows = await read_by(
                self.required_l3_pool,
                "conversations",
                by={"agent_id": agent_id, "user_id": user_id},
                records=True,
                order=[Sort("date_created", descending=True)],
            )
        else:
            rows = await read_by(
                self.required_l3_pool,
                "conversations",
                by={"agent_id": agent_id, "user_id": user_id},
                where=[Fragment("status != $1", ("closed",))],
                records=True,
                order=[Sort("date_created", descending=True)],
            )
        entities: list[Conversation] = []
        for row in rows:
            data = self._coerce_row(dict(row))
            entity = self.entity_class(data, is_new=False, collection=self)
            entity.original_date_updated = data.get("date_updated")
            entities.append(entity)
        return entities

    async def find_by_folder(
        self,
        agent_id: UUID,
        folder_id: UUID,
    ) -> list[Conversation]:
        """fetch every conversation filed under the given folder.

        the folder grouping is the app-agnostic peer of the owner
        grouping (:meth:`find_by_user`) and the ref grouping
        (:meth:`find_by_ref`): callers list the conversations a user
        has organised into one :class:`~threetears.conversations.
        folder_entity.Folder`. ``agent_id`` is the partition column on
        the ``conversations`` table; the caller supplies it explicitly
        so the lookup stays inside one agent's slice and the partition
        predicate is enforced at the SQL boundary. results come from L3
        (the source of truth), are not promoted into L2, like
        :meth:`find_by_user`, and are ordered newest-first.

        :param agent_id: agent partition the conversations belong to
        :ptype agent_id: UUID
        :param folder_id: the folder whose conversations to fetch
        :ptype folder_id: UUID
        :return: conversations filed under ``folder_id`` under
            ``agent_id``, newest-first
        :rtype: list[Conversation]
        """
        rows = await read_by(
            self.required_l3_pool,
            "conversations",
            by={"agent_id": agent_id, "folder_id": folder_id},
            records=True,
            order=[Sort("date_created", descending=True)],
        )
        entities: list[Conversation] = []
        for row in rows:
            data = self._coerce_row(dict(row))
            entity = self.entity_class(data, is_new=False, collection=self)
            entity.original_date_updated = data.get("date_updated")
            entities.append(entity)
        return entities

    async def clear_folder(
        self,
        agent_id: UUID,
        folder_id: UUID,
    ) -> int:
        """unfile every conversation in a folder, CACHE-COHERENTLY.

        the coherent counterpart to the migration's FK ``ON DELETE SET
        NULL`` backstop: when a consumer holds L1/L2 caches, a raw
        ``UPDATE conversations SET folder_id = NULL`` against L3 alone
        would leave every cached row still pointing at the (now deleted)
        folder until its TTL expired. this method instead fetches the
        filed conversations through :meth:`find_by_folder`, clears each
        entity's ``folder_id``, and persists each through
        :meth:`save_entity` so the write threads all three tiers (L3 +
        L1 + L2) and publishes the cross-pod invalidation. callers
        delete the folder *after* calling this so the DB-level FK finds
        nothing left to null (and serves purely as the backstop for any
        row that raced in between). ``agent_id`` is the partition column;
        the lookup and every write stay inside one agent's slice.

        :param agent_id: agent partition the conversations belong to
        :ptype agent_id: UUID
        :param folder_id: the folder whose conversations to unfile
        :ptype folder_id: UUID
        :return: number of conversations unfiled
        :rtype: int
        """
        filed = await self.find_by_folder(agent_id, folder_id)
        for conversation in filed:
            conversation.folder_id = None
            await self.save_entity(conversation)
        return len(filed)

    async def count_by_folder(
        self,
        agent_id: UUID,
        folder_id: UUID,
    ) -> int:
        """count the conversations filed under one folder.

        the cheap counter peer of :meth:`find_by_folder`: consumers
        rendering a folder list want the per-folder conversation count
        without hydrating every row into an entity. issues a single
        ``SELECT COUNT(*)`` against L3 pinned to the partition column
        (``agent_id = $1``) and the folder (``folder_id = $2``) so the
        scan stays inside one agent's slice at the SQL boundary.

        :param agent_id: agent partition the conversations belong to
        :ptype agent_id: UUID
        :param folder_id: the folder whose conversations to count
        :ptype folder_id: UUID
        :return: number of conversations filed under ``folder_id``
        :rtype: int
        """
        count = (
            await aggregate_keyed(
                self.required_l3_pool,
                "conversations",
                aggregates={"n": Count()},
                by={"agent_id": agent_id, "folder_id": folder_id},
            )
        )[0]["n"]
        return int(count) if count is not None else 0

    async def find_by_ref(
        self,
        agent_id: UUID,
        channel_type: str,
        conversation_ref: str,
    ) -> list[Conversation]:
        """fetch every conversation for one ``conversation_ref`` under an agent + channel.

        the caller-assigned ``conversation_ref`` groups conversations that share a domain
        binding -- e.g. a scriob object chat keys ``conversation_ref`` to its story object so
        every session on that object lists together. the partition column ``agent_id`` keeps the
        lookup inside one agent's slice; ``channel_type`` scopes it to one surface. results come
        from L3 (the source of truth), are not promoted into L2, like :meth:`find_by_user`, and are
        ordered newest-first. this is the ref-grouped peer of :meth:`find_by_user` (owner-scoped)
        and :meth:`search` (FTS) so callers never reach into row coercion themselves.

        :param agent_id: agent partition the conversations belong to
        :ptype agent_id: UUID
        :param channel_type: the channel/surface the conversations belong to
        :ptype channel_type: str
        :param conversation_ref: the caller-assigned grouping ref to match
        :ptype conversation_ref: str
        :return: conversations matching the ref under the agent + channel, newest-first
        :rtype: list[Conversation]
        """
        rows = await read_by(
            self.required_l3_pool,
            "conversations",
            by={"agent_id": agent_id, "channel_type": channel_type, "conversation_ref": conversation_ref},
            records=True,
            order=[Sort("date_created", descending=True)],
        )
        entities: list[Conversation] = []
        for row in rows:
            data = self._coerce_row(dict(row))
            entity = self.entity_class(data, is_new=False, collection=self)
            entity.original_date_updated = data.get("date_updated")
            entities.append(entity)
        return entities

    async def find_by_ref_prefix(
        self,
        agent_id: UUID,
        channel_type: str,
        ref_prefix: str,
    ) -> list[Conversation]:
        """fetch every conversation whose ``conversation_ref`` STARTS WITH ``ref_prefix``.

        the broader peer of :meth:`find_by_ref`: where that matches one exact ref (the sessions on a
        single object), this matches a whole family of refs sharing a prefix -- e.g. a scriob story
        keys every object's ref as ``"{story}:{type}:{object}"``, so ``ref_prefix="{story}:"`` lists
        EVERY chat in the story across all objects (a chat-manager / inbox query), including refs
        whose object no longer exists. the match is an exact, escaping-free prefix range in code-point order (no
        LIKE wildcards to sanitise). partition (``agent_id``) + ``channel_type`` scope it as in
        :meth:`find_by_ref`; results come from L3, are not promoted into L2, newest-first.

        :param agent_id: agent partition the conversations belong to
        :ptype agent_id: UUID
        :param channel_type: the channel/surface the conversations belong to
        :ptype channel_type: str
        :param ref_prefix: the literal ``conversation_ref`` prefix to match (e.g. ``"story-1:"``)
        :ptype ref_prefix: str
        :return: conversations whose ref starts with ``ref_prefix``, newest-first
        :rtype: list[Conversation]
        """
        # the refs starting with the prefix as one code-point range (``COLLATE "C"``: every text starting with it, and no
        # other, sits between it and its successor) read through idx_conv_agent_ref_c (agent_id, channel_type,
        # conversation_ref COLLATE "C"); ``left(conversation_ref, char_length($3)) = $3`` was a filter on every
        # conversation of the agent's channel. An empty prefix starts every ref (a NULL ref none, as ``left`` answered).
        # The read is unordered and sorted here, newest first: ordered by date_created, YugabyteDB's index hint names the
        # agent's date-ordered index instead (threetears.interfaces.keyed.keys.serving_index), every conversation of the
        # agent read in date order and filtered; unordered it names the index binding the most pins, this one
        if ref_prefix:
            ranged, bounds = prefix_conditions({"conversation_ref": ref_prefix}, alias="t")
            within = Fragment(" AND ".join(ranged), tuple(bounds))
        else:
            within = Fragment('t."conversation_ref" IS NOT NULL')
        found = await read_by(
            self.required_l3_pool,
            "conversations",
            by={"agent_id": agent_id, "channel_type": channel_type},
            where=[within],
            records=True,
        )
        rows = sorted(found, key=lambda row: row["date_created"], reverse=True)
        entities: list[Conversation] = []
        for row in rows:
            data = self._coerce_row(dict(row))
            entity = self.entity_class(data, is_new=False, collection=self)
            entity.original_date_updated = data.get("date_updated")
            entities.append(entity)
        return entities
