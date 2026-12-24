"""integration: a nearest read answers k distinct rows whenever k distinct rows match, after rows were updated.

On YugabyteDB a vector index scan whose rows a filter its storage cannot apply drops (``NOT (tags ? 'retracted')``)
reads a second page of the index, and that page repeats the last rows of the first (pacepace/3tears#1685): with half
of a 20,000-memory owner's rows retracted, 56 of 100 reads at k=40 answered a memory twice and were 92 rows short in
all; none at k=5 or k=10, and none with no such filter, or before the retraction. ``read_nearest`` keeps the nearest
copy of a row and asks again for more rows while a repeat leaves it short. Same world as ``test_vector_index_plans``;
PostgreSQL answers the same.
"""

from __future__ import annotations

import collections
import random
from typing import Any

import pytest
from threetears.agent.memory.collections import MemoriesCollection
from threetears.core.testing.captured import CapturedL3

from .test_vector_index_plans import world  # noqa: F401 -- the seeded world, a fixture of this module too

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

#: the reads asked per size, and the sizes: k=40 is where YugabyteDB repeated
_QUERIES = 100
_SIZES = (5, 10, 40)


async def test_nearest_reads_answer_k_distinct_rows_after_half_an_owner_is_retracted(world: Any) -> None:  # noqa: F811
    """Flips if, with half of a 20,000-memory owner's rows retracted (tags UPDATEd), a dedup lookup, a search-tool
    read or a hybrid search answers a memory twice, or fewer than k memories, at k=5, 10 or 40."""
    updated = await world.pool.execute(
        "UPDATE memories SET tags = '[\"retracted\"]'::jsonb"
        " WHERE agent_id = $1 AND user_id = $2 AND (tags->>0) ~ '[02468]$'",
        world.agent,
        world.heavy,
    )
    assert updated == "UPDATE 10000"
    async with world.pool.acquire() as conn:
        width = await conn.fetchval(
            "SELECT vector_dims(embedding) FROM memories WHERE agent_id = $1 LIMIT 1", world.agent
        )
    memories = world.collection(MemoriesCollection, CapturedL3(real=world.pool))
    weights = {"semantic": 1.0, "keyword": 1.0, "recency": 1.0}
    rng = random.Random(7)
    tally: collections.Counter[str] = collections.Counter()
    for _ in range(_QUERIES):
        query = [rng.uniform(0, 1) for _ in range(width)]
        for k in _SIZES:
            reads = {
                "dedup": await memories.find_similar_for_dedup(
                    user_id=world.heavy, agent_id=world.agent, embedding=query, top_k=k, threshold=-1.0
                ),
                "semantic": await memories.search_by_semantic(
                    user_id=world.heavy,
                    agent_id=world.agent,
                    embedding=query,
                    max_results=k,
                    similarity_threshold=-1.0,
                ),
                "hybrid": await memories.hybrid_search(
                    user_id=world.heavy,
                    agent_id=world.agent,
                    customer_id=world.customer,
                    embedding=query,
                    user_text="memory number",
                    top_k=k,
                    candidate_limit=2 * k,
                    similarity_threshold=-1.0,
                    recency_half_life_hours=24.0,
                    signal_weights=weights,
                    recent_cap=5,
                ),
            }
            for name, rows in reads.items():
                ids = [str(row["memory_id"]) for row in rows]
                tally[f"{name}/k={k}: reads answering a memory twice"] += len(ids) != len(set(ids))
                tally[f"{name}/k={k}: rows short of k"] += k - len(set(ids))
    assert not +tally, dict(+tally)
