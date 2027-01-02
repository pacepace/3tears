"""thin shell — actual walker logic in :mod:`threetears.enforcement.cache`.

the 3tears self-test consumes the shared ``3tears-enforcement``
workspace package and injects only the per-repo configuration
(allowed-construction sites, table-to-collection mapping, migration
allowlist). every walker, exemption parser, mode resolver, report
emitter, and inheritance walker lives in the package — this file
exists solely to declare the per-repo knobs and call the runner.

the four test methods preserve the canonical class / method names
so any external CI looking for them continues to find them.
"""

from __future__ import annotations

from pathlib import Path

from threetears.enforcement.cache import (
    CacheEnforcementConfig,
    run_cache_enforcement,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


_CONFIG = CacheEnforcementConfig(
    repo_root=_REPO_ROOT,
    allowed_sqlite_construction_sites=frozenset(
        {
            # namespace-task-01 phase 8.5l-3: the registry process gained
            # its first L1 tier for :class:`HeartbeatCollection`. the
            # sanctioned construction site is the per-process factory.
            # every other site is a bespoke wrapper in disguise.
            "packages/registry/src/threetears/registry/l1_cache.py",
            # channels presence: the same sanctioned per-process L1 factory shape
            # as the registry above — presence's two L1+L2-only Collections
            # (``_L1L2OnlyCollection``, "exactly the HeartbeatCollection shape")
            # share one process-owned SQLiteBackend built here and wired into the
            # registry as the default L1 tier.
            "packages/channels/src/threetears/channels/presence/l1_cache.py",
            # coll-task-07c: the tool pod's L1 tier, same per-process factory shape.
            # It exists precisely SO a tool pod constructs no backend of its own -- a
            # pod may live in a partner-operated fourth repository this allowlist
            # cannot see at all, so the builder makes the question moot instead of
            # leaving it to a per-repo exemption nobody there can write.
            #
            # this entry was declared before the walker could reach it:
            # ``find_local_src_roots`` walked ``packages/*/src`` only and so never
            # opened the nested ``packages/agent/*`` tree. the helper now recurses
            # to any depth, and the site it names is live.
            "packages/agent/tools/src/threetears/agent/tools/l1_cache.py",
            # the tier-parity gate: it builds a fresh, empty SQLite L1 per collection to test what
            # that tier hands back for the collection's schema, and resets it at once. It caches
            # nothing; the backend under test IS the subject, so no factory can stand in for it.
            "packages/core/src/threetears/core/testing/tier_parity.py",
        }
    ),
    collection_table_allowlist={
        # 3tears package-owned tables (every table here is created by a
        # migration under ``packages/*/migrations/`` and has a
        # Collection somewhere under ``packages/*/src/``).
        "conversations": "ConversationsCollection",
        # folders (conversations v008) — the per-owner conversation grouping container;
        # the Collection is :class:`threetears.conversations.FolderCollection`.
        "folders": "FolderCollection",
        "context_items": "ContextItemCollection",
        "memories": "MemoriesCollection",
        "media": "MediaCollection",
        "media_content": "MediaContentCollection",
        "memory_chunks": "MemoryChunkCollection",
        # conversation_memory_refs adopted under namespace-task-01
        # phase 8.5l-2 on top of 8.5l-1's composite-pk BaseCollection
        # support.
        "conversation_memory_refs": "MemoryRefsCollection",
        "workspaces": "WorkspaceCollection",
        "workspace_files": "WorkspaceFileCollection",
        "workspace_file_versions": "WorkspaceFileVersionCollection",
        # pod_heartbeats adopted under namespace-task-01 phase 8.5l-3.
        # no migration creates this table (the walker only reports
        # missing Collections for migration-defined tables); listing
        # it here excludes it from the pool-access allowlist path
        # should a future caller reach for raw SQL.
        "pod_heartbeats": "HeartbeatCollection",
        # mcp_tool_grants is the per-tool RBAC grant table created by
        # threetears-mcp's v001 migration; the matching Collection
        # is :class:`threetears.mcp.rbac.McpToolGrantCollection`.
        "mcp_tool_grants": "McpToolGrantCollection",
        # scheduled_jobs / job_fires are the 3tears-scheduled-jobs default
        # store's two tables (v001 migration); the matching Collections
        # are :class:`threetears.scheduled_jobs.collections.ScheduledJobCollection`
        # and :class:`...JobFireCollection`.
        "scheduled_jobs": "ScheduledJobCollection",
        "job_fires": "JobFireCollection",
        # ── the nested ``packages/agent/*`` family ───────────────────
        # every entry below was already backed by a real Collection when
        # it was written; none of them appeared here because
        # ``find_local_src_roots`` walked ``packages/*/src`` only and so
        # never opened a single migration under ``packages/agent/``. the
        # gate reported clean over ten packages. the widening that closed
        # that hole is what surfaced them, and the resolution is to name
        # the Collection that already exists -- NOT to write a class or
        # take an exemption.
        #
        # identity_versions (agent-identity v001) -- the per-agent signing
        # key generation ledger; :class:`threetears.agent.identity.collections.IdentityVersionsCollection`.
        "identity_versions": "IdentityVersionsCollection",
        # intentions (agent-intention v001) --
        # :class:`threetears.agent.intention.collections.IntentionsCollection`.
        "intentions": "IntentionsCollection",
        # memory_consolidations (agent-memory v026) -- the consolidation
        # provenance edge table;
        # :class:`threetears.agent.memory.collections.MemoryConsolidationsCollection`.
        "memory_consolidations": "MemoryConsolidationsCollection",
        # agent_skills / agent_skill_invocations (agent-skills v001/v002) --
        # :class:`threetears.agent.skills.collections.AgentSkillCollection`
        # and :class:`...AgentSkillInvocationCollection`.
        "agent_skills": "AgentSkillCollection",
        "agent_skill_invocations": "AgentSkillInvocationCollection",
        # agent_wake_schedules / wake_fires / webhook_subscriptions
        # (agent-wake v001/v002/v003) --
        # :class:`threetears.agent.wake.collections.WakeScheduleCollection`,
        # :class:`...WakeFireCollection`, :class:`...WebhookSubscriptionCollection`.
        "agent_wake_schedules": "WakeScheduleCollection",
        "wake_fires": "WakeFireCollection",
        "webhook_subscriptions": "WebhookSubscriptionCollection",
        # the rbac tables (agent-acl v001) -- each already backed by its
        # :mod:`threetears.agent.acl.collections` Collection.
        "namespaces": "NamespaceCollection",
        "groups": "GroupCollection",
        "group_members": "GroupMemberCollection",
        "roles": "RoleCollection",
        "role_assignments": "RoleAssignmentCollection",
        # the messaging directory's tables (messaging v001) -- each backed by its
        # :mod:`threetears.messaging.collections` Collection.
        "message_customers": "MessageCustomersCollection",
        "message_spaces": "MessageSpacesCollection",
        "message_names": "MessageNamesCollection",
        "message_inboxes": "MessageInboxesCollection",
        "message_agents": "MessageAgentsCollection",
        "message_agent_keys": "MessageAgentKeysCollection",
        "message_person_keys": "MessagePersonKeysCollection",
        "message_claims": "MessageClaimsCollection",
        "message_conversations": "MessageConversationsCollection",
    },
    migration_table_allowlist=frozenset(
        {
            # internal migration runner state — not a business entity.
            "_schema_migrations",
            # checkpoints / checkpoint_writes are accessed via
            # ``threetears.langgraph.ThreeTierCheckpointSaver`` (the
            # LangGraph ``BaseCheckpointSaver`` contract). LangGraph
            # mandates shape details that cannot be expressed through
            # ``BaseCollection``; 3tears wraps the three-tier backend
            # under the LangGraph contract so the platform gets
            # L1/L2/L3 while satisfying LangGraph.
            "checkpoints",
            "checkpoint_writes",
            # config_epochs is platform-internal coordination state
            # accessed by :class:`threetears.epoch.client.EpochClient`
            # via raw atomic INSERT ... ON CONFLICT. wrapping in a
            # Collection would be circular: the table IS the
            # cache-coordination signal that BaseCollection's L1/L2
            # eviction broadcasts cross-product, so layering its own
            # caches on top of itself buys nothing and risks staleness
            # of the staleness signal. one row per subject, atomic
            # row-lock serialization, no derived view to cache.
            #
            # the table now serves ONLY the durable epoch family -- an
            # epoch whose value escapes the cluster into browser and CDN
            # caches, which therefore cannot live on a counter that
            # resets with the broker. every other epoch counts in NATS
            # KV and touches no table at all.
            "config_epochs",
            # audit_events (agent-audit v001) is an append-only trail written
            # by :func:`threetears.agent.audit.persist.persist_audit_event` and
            # read for prune and erasure only, in Postgres alone: nothing reads
            # a row back on a hot path, so cache tiers would hold copies nobody
            # asks for, and erasure would have caches to chase.
            "audit_events",
            # webhook_refusals (agent-wake v010) is a counted log of refused
            # webhook deliveries, written by one INSERT ... ON CONFLICT per refusal
            # (WebhookSubscriptionCollection.record_refusal) and read only when an
            # agent or person asks for a subscription's history. It has no entity
            # and no row is read by key; cache tiers would hold copies nobody reads.
            "webhook_refusals",
        }
    ),
    exemptions_path=_REPO_ROOT / "tests" / "enforcement" / "_cache_exemptions.txt",
)


class TestCachePrimitiveUsage:
    """four enforcement tests across the 3tears Collection primitive."""

    def test_no_bespoke_sqlite_backend_construction(self) -> None:
        """SQLiteBackend is constructed only inside sanctioned factories."""
        run_cache_enforcement(_CONFIG, walker="sqlite_construction")

    def test_no_bespoke_cache_wrapper_classes(self) -> None:
        """no class stores SQLiteBackend + exposes cache api without BaseCollection."""
        run_cache_enforcement(_CONFIG, walker="wrapper_class")

    def test_no_direct_pool_access_to_collection_tables(self) -> None:
        """pool.fetch/execute never targets a Collection-backed table directly."""
        run_cache_enforcement(_CONFIG, walker="pool_access")

    def test_all_tables_have_collections(self) -> None:
        """every migration-defined table has a matching Collection class."""
        run_cache_enforcement(_CONFIG, walker="missing_collection")
