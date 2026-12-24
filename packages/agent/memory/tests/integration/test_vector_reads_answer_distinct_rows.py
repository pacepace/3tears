"""integration: a nearest read answers k distinct rows whenever k distinct rows match, after rows were updated.

On YugabyteDB a vector index scan whose rows a filter its storage cannot apply drops (``NOT (tags ? 'retracted')``)
reads a second page of the index, and that page repeats the last rows of the first (pacepace/3tears#1685): with half
of a 20,000-memory owner's rows retracted, 56 of 100 reads at k=40 answered a memory twice and were 92 rows short in
all; none at k=5 or k=10, and none with no such filter, or before the retraction. ``read_nearest`` keeps the nearest
copy of a row and asks again for more rows while a repeat leaves it short. Same world as ``test_vector_index_plans``;
PostgreSQL answers the same.

The same seam handed the rows back out of distance order (a similarity of 0.8908 after 0.8897): the statement's outer
``ORDER BY`` named the very distance its subquery was ordered by, so neither planner sorted again and the index scan's
order was the answer's. Each read here is checked for that order too, and the statement's plan for its sort.
"""

from __future__ import annotations

import collections
import random
from collections.abc import Sequence
from typing import Any

import pytest
import pytest_asyncio
from threetears.agent.memory.collections import MemoriesCollection
from threetears.core.testing.captured import CapturedL3
from threetears.core.testing.plans import explain_statement

from .test_vector_index_plans import world  # noqa: F401 -- the seeded world, a fixture of this module too

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

#: the reads asked per size, and the sizes: k=40 is where YugabyteDB repeated
_QUERIES = 100
_SIZES = (5, 10, 40)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def retracted(world: Any) -> Any:  # noqa: F811
    """the world, half of the heavy owner's memories retracted (their tags UPDATEd): where YugabyteDB's index scan reads
    a second page."""
    updated = await world.pool.execute(
        "UPDATE memories SET tags = '[\"retracted\"]'::jsonb"
        " WHERE agent_id = $1 AND user_id = $2 AND (tags->>0) ~ '[02468]$'",
        world.agent,
        world.heavy,
    )
    assert updated == "UPDATE 10000"
    return world


async def _width(seeded: Any) -> int:
    """the seeded embeddings' width."""
    async with seeded.pool.acquire() as conn:
        width: int = await conn.fetchval(
            "SELECT vector_dims(embedding) FROM memories WHERE agent_id = $1 LIMIT 1", seeded.agent
        )
    return width


def _out_of_order(similarities: Sequence[float]) -> int:
    """how many rows come after a row less similar than they are."""
    return sum(later > earlier for earlier, later in zip(similarities, similarities[1:], strict=False))


async def test_nearest_reads_answer_k_distinct_rows_after_half_an_owner_is_retracted(retracted: Any) -> None:
    """Flips if, with half of a 20,000-memory owner's rows retracted (tags UPDATEd), a dedup lookup, a search-tool
    read or a hybrid search answers a memory twice, or fewer than k memories, at k=5, 10 or 40."""
    width = await _width(retracted)
    memories = retracted.collection(MemoriesCollection, CapturedL3(real=retracted.pool))
    weights = {"semantic": 1.0, "keyword": 1.0, "recency": 1.0}
    rng = random.Random(7)
    tally: collections.Counter[str] = collections.Counter()
    for _ in range(_QUERIES):
        query = [rng.uniform(0, 1) for _ in range(width)]
        for k in _SIZES:
            reads = {
                "dedup": await memories.find_similar_for_dedup(
                    user_id=retracted.heavy, agent_id=retracted.agent, embedding=query, top_k=k, threshold=-1.0
                ),
                "semantic": await memories.search_by_semantic(
                    user_id=retracted.heavy,
                    agent_id=retracted.agent,
                    embedding=query,
                    max_results=k,
                    similarity_threshold=-1.0,
                ),
                "hybrid": await memories.hybrid_search(
                    user_id=retracted.heavy,
                    agent_id=retracted.agent,
                    customer_id=retracted.customer,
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


async def test_nearest_reads_answer_nearest_first_after_half_an_owner_is_retracted(retracted: Any) -> None:
    """Flips if, with half of a 20,000-memory owner's rows retracted, a dedup lookup or a search-tool read answers a
    row after one less similar than it, at k=5, 10 or 40: the answer's order is the distance's, not the index scan's."""
    width = await _width(retracted)
    memories = retracted.collection(MemoriesCollection, CapturedL3(real=retracted.pool))
    rng = random.Random(11)
    tally: collections.Counter[str] = collections.Counter()
    for _ in range(_QUERIES):
        query = [rng.uniform(0, 1) for _ in range(width)]
        for k in _SIZES:
            reads = {
                "dedup": await memories.find_similar_for_dedup(
                    user_id=retracted.heavy, agent_id=retracted.agent, embedding=query, top_k=k, threshold=-1.0
                ),
                "semantic": await memories.search_by_semantic(
                    user_id=retracted.heavy,
                    agent_id=retracted.agent,
                    embedding=query,
                    max_results=k,
                    similarity_threshold=-1.0,
                ),
            }
            for name, rows in reads.items():
                misplaced = _out_of_order([float(row["similarity"]) for row in rows])
                tally[f"{name}/k={k}: reads out of distance order"] += misplaced > 0
                tally[f"{name}/k={k}: rows after a less similar row"] += misplaced
    assert not +tally, dict(+tally)


async def test_the_nearest_statement_sorts_the_rows_it_keeps(retracted: Any) -> None:
    """Flips if the nearest statement's plan does not end in a sort of the rows it kept: then its order is the index
    scan's, which a relaxed (PostgreSQL) or paged (YugabyteDB) scan does not keep."""
    captured = CapturedL3(real=retracted.pool)
    memories = retracted.collection(MemoriesCollection, captured)
    query = [1.0, *[0.0] * (await _width(retracted) - 1)]
    await memories.find_similar_for_dedup(
        user_id=retracted.heavy, agent_id=retracted.agent, embedding=query, top_k=40, threshold=-1.0
    )
    nearest = [(sql, args) for sql, args in captured.asked if "<=>" in sql]
    assert nearest, [sql[:120] for sql, _args in captured.asked]
    async with retracted.pool.acquire() as conn:
        for sql, args in nearest:
            plan = await explain_statement(conn, sql, *args)
            assert plan.plan["Node Type"] == "Sort", (plan.plan["Node Type"], sql[:300])
