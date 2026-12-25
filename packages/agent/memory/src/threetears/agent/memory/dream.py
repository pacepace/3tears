"""Dream consolidation -- merges clusters of near-duplicate memories into gists.

A ``DreamService`` sibling to :class:`~threetears.agent.memory.extraction.MemoryExtractor`,
reusing the SAME ``Embeddings`` + ``ChatModelFactory`` deps (no new external
dependency). It reads the salience/scope substrate (v024) and writes the
``memory_consolidations`` edge table (v026).

The cycle, per pinned scope grain (agent / customer / user):

1. Load active memories with embeddings, excluding ``evergreen`` and any
   already superseded by a LIVE gist
   (:meth:`MemoriesCollection.find_active_for_consolidation`).
2. Greedy union-find clustering at cosine >= ``cluster_threshold``.
3. For each cluster of at least ``min_cluster_size``: the reflector
   (``ChatModelFactory``, ``purpose="consolidation"``) synthesizes a gist.
   The gist is embedded and committed as a new memory (salience seeded,
   scope inherited from the pinned grain, ``conversation_id`` inherited from
   the newest source since the column is NOT NULL and a gist spans several
   conversations). ``consolidates`` edges (gist <- each source) are recorded
   with a ``rationale``, then each source's ``superseded_by`` is set to the
   gist.

Auto-apply, non-destructive, no consent gate: sources are kept (superseded,
still directly recallable), never deleted. The edge + ``rationale`` are the
audit trail. A :class:`~threetears.agent.memory.events.MemoryConsolidatedEvent`
is emitted per merge for the presence timeline.

``run_consolidation`` is resilient at the cluster grain: a failing cluster
(reflector error, unparseable response, embedding failure, or a DB write
error) is logged and skipped so the remaining clusters still consolidate. A
failure after a gist commits but before its sources are superseded leaves a
committed-but-unreferenced gist -- non-destructive (the sources are untouched
and still recallable) and self-correcting (a later pass re-clusters and
re-consolidates the sources), so no rollback is attempted.
"""

from __future__ import annotations

import asyncio
import json
import math
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from langchain_core.embeddings import Embeddings
from langchain_core.messages import HumanMessage, SystemMessage
from threetears.observe.text_block import under
from threetears.langgraph.fence import mint_nonce, untrusted_fence, with_fence_rules
from threetears.interfaces.message_text import message_text

from threetears.agent.memory.origin import UNATTENDED_TAG, origin_of
from threetears.agent.memory.revisions import host_labels, supersede
from threetears.agent.memory.collections import (
    MemoriesCollection,
    MemoryConsolidationsCollection,
)
from threetears.agent.memory.events import MemoryConsolidatedEvent
from threetears.agent.memory.prompts import ExtractionPrompts
from threetears.agent.memory.types import MemoryConfig, MemoryType
from threetears.langgraph.embeddings import embed_query
from threetears.langgraph.events import dispatch_event
from threetears.observe import contain, get_logger, traced

__all__ = [
    "ConsolidationResult",
    "DreamService",
    "ReflectorChatModelFactory",
]

log = get_logger(__name__)

# declaration order pins the deterministic tie-break when a cluster's source
# types are evenly split -- the earliest-declared type wins.
_TYPE_ORDER: dict[str, int] = {t.value: i for i, t in enumerate(MemoryType)}


@runtime_checkable
class ReflectorChatModelFactory(Protocol):
    """Protocol for creating the chat model that synthesizes a gist.

    Structurally identical to
    :class:`~threetears.agent.memory.extraction.ChatModelFactory`; declared
    here so ``dream`` does not import the extractor's surface. Production
    wiring passes one factory to both.
    """

    async def create_chat_model(self, purpose: str = "extraction") -> Any:
        """Create a chat model (returns LangChain BaseChatModel or compatible).

        purpose: ``"consolidation"`` for the Dream reflector.
        """
        ...


class ConsolidationResult:
    """Immutable summary of one :meth:`DreamService.run_consolidation` pass.

    Carries the counts a scheduler / observability surface reports and the
    tests assert against. No behaviour — a plain value object.

    :ivar memories_considered: candidates loaded for this scope grain
    :ivar clusters_formed: clusters at or above ``min_cluster_size``
    :ivar gists_created: gists successfully committed (a cluster whose
        reflector failed is counted in ``clusters_formed`` but not here)
    :ivar sources_superseded: source memories pointed at a new gist
    :ivar gist_ids: the committed gist memory ids
    """

    __slots__ = (
        "memories_considered",
        "clusters_formed",
        "gists_created",
        "sources_superseded",
        "gist_ids",
    )

    def __init__(
        self,
        *,
        memories_considered: int,
        clusters_formed: int,
        gists_created: int,
        sources_superseded: int,
        gist_ids: list[UUID],
    ) -> None:
        """initialize the result value object.

        :param memories_considered: candidates loaded
        :ptype memories_considered: int
        :param clusters_formed: clusters at or above min size
        :ptype clusters_formed: int
        :param gists_created: gists committed
        :ptype gists_created: int
        :param sources_superseded: sources marked superseded
        :ptype sources_superseded: int
        :param gist_ids: committed gist ids
        :ptype gist_ids: list[UUID]
        """
        self.memories_considered = memories_considered
        self.clusters_formed = clusters_formed
        self.gists_created = gists_created
        self.sources_superseded = sources_superseded
        self.gist_ids = gist_ids


def _cosine(a: list[float], b: list[float], norm_a: float, norm_b: float) -> float:
    """cosine similarity of two vectors given their precomputed norms.

    :param a: first vector
    :ptype a: list[float]
    :param b: second vector
    :ptype b: list[float]
    :param norm_a: L2 norm of ``a``
    :ptype norm_a: float
    :param norm_b: L2 norm of ``b``
    :ptype norm_b: float
    :return: cosine similarity, or 0.0 when either norm is zero
    :rtype: float
    """
    denom = norm_a * norm_b
    if denom == 0.0:
        return 0.0
    if len(a) != len(b):
        # vectors of two widths pair over the shorter one, as a zip would.
        width = min(len(a), len(b))
        a, b = a[:width], b[:width]
    return math.sumprod(a, b) / denom


def _cluster_by_cosine(
    embeddings: list[list[float]],
    threshold: float,
) -> list[list[int]]:
    """greedy union-find clustering of embeddings at a cosine threshold.

    Pure function (no I/O) so the clustering logic is unit-tested
    exhaustively. Two memories join the same cluster when their cosine
    similarity is at least ``threshold``; membership is transitive (union-
    find connected components), so a chain of pairwise-similar memories
    forms one cluster. O(n^2) pairwise, each pair a C-level
    :func:`math.sumprod`; it is still CPU-bound for a few hundred memories,
    so the async caller runs it in a worker thread, never on the event loop.

    :param embeddings: candidate embedding vectors, index-aligned to the
        caller's candidate list
    :ptype embeddings: list[list[float]]
    :param threshold: minimum cosine similarity to union two memories
    :ptype threshold: float
    :return: clusters as lists of candidate indices; every index appears in
        exactly one cluster (singletons included)
    :rtype: list[list[int]]
    """
    n = len(embeddings)
    parent = list(range(n))

    def find(x: int) -> int:
        root = x
        while parent[root] != root:
            root = parent[root]
        # path compression keeps repeated finds near-constant.
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    norms = [math.sqrt(math.sumprod(e, e)) for e in embeddings]
    for i in range(n):
        for j in range(i + 1, n):
            if _cosine(embeddings[i], embeddings[j], norms[i], norms[j]) >= threshold:
                union(i, j)

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def _modal_type(types: list[str]) -> str:
    """pick the most common memory type in a cluster, deterministically.

    Ties break by :class:`MemoryType` declaration order (the earliest-
    declared type wins) so the gist's type is reproducible across runs.

    :param types: source ``type_memory`` values in the cluster (non-empty)
    :ptype types: list[str]
    :return: the modal type
    :rtype: str
    """
    counts: dict[str, int] = {}
    for t in types:
        counts[t] = counts.get(t, 0) + 1
    return max(counts, key=lambda t: (counts[t], -_TYPE_ORDER.get(t, len(_TYPE_ORDER))))


def _strip_code_block(content: str) -> str:
    """strip a markdown fence + surrounding prose from an LLM JSON response.

    Mirrors the extractor's tolerance: models sometimes wrap JSON in a
    ```` ``` ```` fence or prepend reasoning prose. Extracts the outermost
    ``{...}`` object so ``json.loads`` sees only the payload.

    :param content: raw model content
    :ptype content: str
    :return: the inner JSON text
    :rtype: str
    """
    content = content.strip()
    if content.startswith("```"):
        lines = content.split("\n")
        if len(lines) > 2:
            content = "\n".join(lines[1:-1]).strip()
    start = content.find("{")
    end = content.rfind("}")
    if start != -1 and end > start:
        content = content[start : end + 1]
    return content


class DreamService:
    """Generates consolidation gists from clusters of near-duplicate memories."""

    def __init__(
        self,
        config: MemoryConfig,
        embedding_provider: Embeddings,
        chat_model_factory: ReflectorChatModelFactory,
        memories_collection: MemoriesCollection,
        consolidations_collection: MemoryConsolidationsCollection,
        prompts: ExtractionPrompts | None = None,
    ) -> None:
        """initialize the Dream consolidation service.

        No RBAC authorizer: consolidation is a platform-invoked background
        maintenance pass over a single agent partition (the same class of
        operation as :meth:`MemoriesCollection.bump_salience`, which is also
        unauthorized), not a request-path
        operation with a caller identity to gate.

        :param config: memory configuration; supplies the consolidation
            knobs (cluster threshold, min cluster size, gist salience seed)
        :ptype config: MemoryConfig
        :param embedding_provider: embedding provider used to embed the
            synthesized gist (same protocol the extractor uses)
        :ptype embedding_provider: Embeddings
        :param chat_model_factory: factory producing the reflector chat
            model (``purpose="consolidation"``)
        :ptype chat_model_factory: ReflectorChatModelFactory
        :param memories_collection: three-tier memories collection; the
            candidate load, gist commit, and supersession write go through it
        :ptype memories_collection: MemoriesCollection
        :param consolidations_collection: edge-table collection; the
            provenance edges + cycle-guard go through it
        :ptype consolidations_collection: MemoryConsolidationsCollection
        :param prompts: prompt bundle (defaults to :class:`ExtractionPrompts`);
            the ``consolidation`` field is the reflector template
        :ptype prompts: ExtractionPrompts | None
        """
        self._config = config
        self._embedding_provider = embedding_provider
        self._chat_model_factory = chat_model_factory
        self._memories = memories_collection
        self._consolidations = consolidations_collection
        self._prompts = prompts or ExtractionPrompts()

    @traced(record_args=False)
    async def run_consolidation(
        self,
        agent_id: UUID,
        *,
        customer_id: UUID | None = None,
        user_id: UUID | None = None,
    ) -> ConsolidationResult:
        """cluster + merge the active memories in one scope grain into gists.

        Clusters WITHIN the pinned scope grain (see
        :meth:`MemoriesCollection.find_active_for_consolidation`); the gist
        inherits that grain's identity — ``customer_id`` / ``user_id`` are
        passed straight through, so an agent-scoped run mints agent-scoped
        gists (both null), a user-scoped run mints user-scoped gists.
        metallm always invokes per-user, so its gists are user-scoped and
        never leak across users.

        Fire-and-forget safe at the cluster grain: a cluster whose reflector
        or embedding fails is logged and skipped; the pass still returns a
        result summarizing what committed.

        :param agent_id: partition column (required)
        :ptype agent_id: UUID
        :param customer_id: customer grain; ``None`` = agent-/customer-scoped
        :ptype customer_id: UUID | None
        :param user_id: user grain; ``None`` = agent-/customer-scoped
        :ptype user_id: UUID | None
        :return: a summary of the pass
        :rtype: ConsolidationResult
        """
        if not self._config.consolidation_enabled:
            # convert at border: log extra_data fields
            log.debug(
                "Dream consolidation skipped: MemoryConfig.consolidation_enabled is off",
                extra={"extra_data": {"agent_id": str(agent_id)}},
            )
            return ConsolidationResult(
                memories_considered=0,
                clusters_formed=0,
                gists_created=0,
                sources_superseded=0,
                gist_ids=[],
            )
        candidates = await self._memories.find_active_for_consolidation(
            agent_id,
            customer_id=customer_id,
            user_id=user_id,
        )
        # drop any row whose embedding failed to decode (defensive: the load
        # already filters embedding IS NOT NULL, so this is belt-and-braces).
        candidates = [c for c in candidates if c.get("embedding")]
        considered = len(candidates)
        min_size = self._config.consolidation_min_cluster_size
        if considered < min_size:
            return ConsolidationResult(
                memories_considered=considered,
                clusters_formed=0,
                gists_created=0,
                sources_superseded=0,
                gist_ids=[],
            )

        # the pairwise pass is seconds of CPU for a few hundred memories; on
        # the event loop it stalls every turn this worker is serving.
        clusters = await asyncio.to_thread(
            _cluster_by_cosine,
            [c["embedding"] for c in candidates],
            self._config.consolidation_cluster_threshold,
        )
        mergeable = [idxs for idxs in clusters if len(idxs) >= min_size]

        gists_created = 0
        sources_superseded = 0
        gist_ids: list[UUID] = []
        for idxs in mergeable:
            members = [candidates[i] for i in idxs]
            try:
                gist_id = await self._consolidate_cluster(
                    members,
                    agent_id=agent_id,
                    customer_id=customer_id,
                    user_id=user_id,
                )
            except Exception as exc:
                # a per-cluster failure (DB write, cycle-guard, dispatch)
                # is logged and skipped so the remaining clusters still
                # consolidate. A failure AFTER the gist commits but before
                # supersession leaves a committed-but-unreferenced gist;
                # that is non-destructive (sources are untouched and still
                # recallable) and self-correcting (a later pass re-clusters
                # + re-consolidates the sources), so no rollback is needed.
                contain(
                    exc,
                    log=log,
                    what=f"Dream consolidation skipped a cluster after an error: {exc}",
                    extra={"agent_id": str(agent_id), "source_count": len(members)},
                )
                continue
            if gist_id is not None:
                gists_created += 1
                sources_superseded += len(members)
                gist_ids.append(gist_id)

        return ConsolidationResult(
            memories_considered=considered,
            clusters_formed=len(mergeable),
            gists_created=gists_created,
            sources_superseded=sources_superseded,
            gist_ids=gist_ids,
        )

    async def _consolidate_cluster(
        self,
        members: list[dict[str, Any]],
        *,
        agent_id: UUID,
        customer_id: UUID | None,
        user_id: UUID | None,
    ) -> UUID | None:
        """synthesize + commit one gist for a cluster; return its id or None.

        Skips (returns ``None``, logs) on reflector failure or unparseable
        output so a single bad cluster does not abort the pass. A gist that
        cannot be embedded raises, and the pass's per-cluster handler records
        it as a failure rather than a skip.

        :param members: the cluster's source memory dicts (>= min size)
        :ptype members: list[dict[str, Any]]
        :param agent_id: partition column
        :ptype agent_id: UUID
        :param customer_id: inherited customer grain (may be ``None``)
        :ptype customer_id: UUID | None
        :param user_id: inherited user grain (may be ``None``)
        :ptype user_id: UUID | None
        :return: the committed gist id, or ``None`` on skip
        :rtype: UUID | None
        :raises EmbeddingUnavailableError: when the gist could not be embedded
        """
        source_ids: list[UUID] = [m["memory_id"] for m in members]
        # inherit the conversation anchor from the newest source: memories
        # require a NOT NULL conversation_id (v019, unrelaxed) but a gist
        # spans several source conversations, so it borrows the most-recent
        # contributing one as a grouping key. The true N-source provenance
        # lives in the memory_consolidations edge table, and conversation_id
        # carries no FK, so a later delete of that conversation leaves the
        # gist as a harmless dangling ref rather than cascading it away.
        newest = max(members, key=lambda m: m["date_created"])
        conversation_id = newest["conversation_id"]
        type_memory = _modal_type([m["type_memory"] for m in members])

        if len({host_labels(m.get("tags")) for m in members}) > 1:
            # memories in different host audiences are never merged: the package does not know
            # what the labels mean, so it cannot say which audience a gist of both would be in
            log.info(
                "Dream consolidation skipped cluster: its memories carry different host labels",
                extra={"extra_data": {"agent_id": str(agent_id), "source_count": len(source_ids)}},
            )
            return None

        gist = await self._reflect(members, user_id=user_id, conversation_id=conversation_id)
        if gist is None:
            return None
        gist_text, rationale, one_subject = gist
        if not one_subject:
            # The guard: memories that are similar but about different people or
            # things are never merged, and a gist that names someone none of its
            # sources mention is refused with them. The reflector judges both;
            # nothing here matches names in text.
            log.info(
                "Dream consolidation skipped cluster: not about one subject",
                extra={"extra_data": {"agent_id": str(agent_id), "source_count": len(source_ids)}},
            )
            return None

        # a gist that cannot be embedded raises EmbeddingUnavailableError to the pass's
        # per-cluster handler, which contains it as a failed cluster -- not the deliberate
        # skip a None return means
        embedding = await embed_query(self._embedding_provider, gist_text)

        gist_id = await supersede(
            self._memories,
            self._consolidations,
            agent_id=agent_id,
            source_ids=source_ids,
            fields={
                "customer_id": customer_id,
                "user_id": user_id,
                "conversation_id": conversation_id,
                "type_memory": type_memory,
                "content": gist_text,
                "embedding": embedding,
                "salience": self._config.consolidation_gist_salience_seed,
                # never ``evergreen``: a dream does not make a memory permanent.
                # It marked a merge of the person's own facts permanent in the
                # agent's first person, and nothing but the person can undo that.
                **({"tags": [UNATTENDED_TAG]} if _all_unattended(members) else {}),
            },
            rationale=rationale,
        )

        await self._emit_consolidated_event(
            agent_id=agent_id,
            customer_id=customer_id,
            user_id=user_id,
            gist_id=gist_id,
            gist_text=gist_text,
            source_ids=source_ids,
        )
        return gist_id

    async def _reflect(
        self,
        members: list[dict[str, Any]],
        *,
        user_id: UUID | None,
        conversation_id: UUID,
    ) -> tuple[str, str | None, bool] | None:
        """call the reflector to synthesize a gist + rationale for a cluster, and judge it.

        :param members: the cluster's source memory dicts
        :ptype members: list[dict[str, Any]]
        :param user_id: owning user for gateway-model identity (may be None)
        :ptype user_id: UUID | None
        :param conversation_id: conversation for gateway-model attribution
        :ptype conversation_id: UUID
        :return: ``(gist_text, rationale, one_subject)`` or ``None`` on any
            failure / empty gist (fail-safe: skip the cluster). ``one_subject`` is the
            reflector's word that the sources are about one person or thing and the gist
            names no one they do not. A ``permanent`` in the answer (an older
            prompt asked for one) is not read
        :rtype: tuple[str, str | None, bool] | None
        """
        # Stored memories: what they say came from conversations and tools, so
        # they are read as material, fenced, and the call is told so.
        sources_section = untrusted_fence(
            mint_nonce(),
            "\n".join(
                line for m in members for line in under(str(m["content"]), "  ", first=f"- [{m['type_memory']}] ")
            ),
        )
        prompt = self._prompts.consolidation.format(sources_section=sources_section)
        try:
            model = await self._chat_model_factory.create_chat_model(
                purpose="consolidation",
            )
            response = await model.ainvoke(
                with_fence_rules(
                    [
                        SystemMessage(
                            content="You consolidate related memories into a single dense memory. Return only valid JSON.",
                        ),
                        HumanMessage(content=prompt),
                    ]
                ),
                **_identity_kwargs(user_id, conversation_id),
            )
            # a model that thinks first answers with a list of blocks: only its text blocks are the answer
            content = message_text(response).strip()
            if not content:
                log.warning("Dream reflector call answered with no text; skipping cluster")
                return None
            result = json.loads(_strip_code_block(content))
            gist_text = str(result.get("gist", "")).strip()
            if not gist_text:
                log.warning("Dream reflector returned an empty gist; skipping cluster")
                return None
            rationale_raw = result.get("rationale")
            rationale = str(rationale_raw).strip() if rationale_raw else None
            # absent means the old answer shape: one subject
            one_subject = result.get("one_subject", True) is not False
            return gist_text, rationale, one_subject
        except json.JSONDecodeError, KeyError:
            log.warning("Failed to parse Dream reflector response; skipping cluster")
            return None
        except Exception as exc:
            contain(exc, log=log, what=f"Dream reflector LLM call failed; skipping cluster: {exc}")
            return None

    async def _emit_consolidated_event(
        self,
        *,
        agent_id: UUID,
        customer_id: UUID | None,
        user_id: UUID | None,
        gist_id: UUID,
        gist_text: str,
        source_ids: list[UUID],
    ) -> None:
        """dispatch a :class:`MemoryConsolidatedEvent` for one merge.

        Best-effort: the gist + edges are already committed, so a missing
        stream event (no langgraph run manager in scope — cli / background
        job) is logged at debug and swallowed, never raised. ``str(None)``
        is avoided for a null scope grain — the event fields are typed
        ``str | None`` and receive ``None`` directly.

        :param agent_id: partition agent id
        :ptype agent_id: UUID
        :param customer_id: owning customer or ``None``
        :ptype customer_id: UUID | None
        :param user_id: owning user or ``None``
        :ptype user_id: UUID | None
        :param gist_id: the committed gist id
        :ptype gist_id: UUID
        :param gist_text: the gist content (for the preview)
        :ptype gist_text: str
        :param source_ids: the superseded source ids
        :ptype source_ids: list[UUID]
        :return: nothing
        :rtype: None
        """
        event = MemoryConsolidatedEvent(
            # convert at border: FrameworkEvent wire payload (str-typed fields)
            agent_id=str(agent_id),
            consolidated_memory_id=str(gist_id),  # convert at border: event wire payload
            source_memory_ids=[str(s) for s in source_ids],
            source_count=len(source_ids),
            user_id=str(user_id) if user_id is not None else None,  # convert at border: event wire payload
            customer_id=str(customer_id) if customer_id is not None else None,  # convert at border: event wire payload
            content_preview=gist_text[:120],
        )
        try:
            await dispatch_event(event)
        except RuntimeError as exc:
            # no run manager in scope (background job / cli / test harness):
            # the merge is committed; the stream event is a best-effort
            # surface. Narrowed to RuntimeError so a real dispatch bug (e.g.
            # a pydantic schema regression) still surfaces.
            log.debug(
                "MemoryConsolidatedEvent dropped (no run manager in scope; gist_id=%s, reason=%s)",
                event.consolidated_memory_id,
                exc,
            )


def _all_unattended(members: list[dict[str, Any]]) -> bool:
    """Whether every memory a gist merges was written with nobody present.

    Such a gist is what unattended turns said and nothing else, so it follows
    them out of ambient recall. One attended source is enough to keep it in:
    the gist then holds something a person was there for.

    :param members: the cluster's source memory rows, each with its ``tags``
    :ptype members: list[dict[str, Any]]
    :return: ``True`` only when all of them carry the unattended tag
    :rtype: bool
    """
    return bool(members) and all(origin_of(m.get("tags")).unattended is True for m in members)


def _identity_kwargs(
    user_id: UUID | None,
    conversation_id: UUID | None,
) -> dict[str, Any]:
    """build the identity kwargs a gateway-routed chat model needs on invoke.

    Mirrors the extractor's helper: a ``GatewayChatModel`` resolves the
    invoking ``user_id`` + optional ``conversation_id`` from the invoke
    kwargs. ``None`` values are omitted so a stubbed / non-gateway model is
    unaffected (and an agent-scoped run with no user passes no ``user_id``).

    :param user_id: invoking user identifier
    :ptype user_id: UUID | None
    :param conversation_id: conversation identifier for usage attribution
    :ptype conversation_id: UUID | None
    :return: kwargs to splat into ``model.ainvoke``
    :rtype: dict[str, Any]
    """
    kwargs: dict[str, Any] = {}
    if user_id is not None:
        kwargs["user_id"] = user_id
    if conversation_id is not None:
        kwargs["conversation_id"] = conversation_id
    return kwargs
