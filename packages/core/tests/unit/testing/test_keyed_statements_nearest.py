"""a test's store answers a ranked read as the database does (:func:`threetears.core.testing.keyed_statements.decode_nearest`):
the statement ``read_nearest`` sends is read back and answered over the rows the store ranks, its limits and the joined
read's repeat guard applied, so a unit test driving a ranked read through a store needs no column of the statement's
own spelled out."""

from __future__ import annotations

from typing import Any

import pytest

from threetears.core.keyed import Joined, Nearest, TextRank, read_by, read_nearest
from threetears.core.testing.keyed_statements import decode_nearest
from threetears.interfaces.keyed.keys import DeclaredIndex, register_table_indexes


class _RankedStore:
    """a store whose ranked read finds ``ranked``, in that order, and answers each ranked read as the database does."""

    def __init__(self, ranked: list[dict[str, Any]]) -> None:
        self.ranked = ranked
        self.asked: list[int] = []

    async def answers_from_yugabyte(self) -> bool:
        """a PostgreSQL reader's: its keyed batches bounded beside their keys, and the question sent nowhere."""
        return False

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        statement = decode_nearest(query, params)
        self.asked.append(statement.ask)
        return statement.answer(self.ranked)


def _keyed(table: str) -> str:
    """``table`` declared with the primary key ``(agent_id, doc_id)``: a name only the test using it declares."""
    register_table_indexes(table, [DeclaredIndex(f"{table}_pkey", ("agent_id", "doc_id"), primary=True)])
    return table


def _docs(*ids: str) -> list[dict[str, Any]]:
    """ranked rows of agent ``a``'s documents, in that order, each with its key, a similarity, a text rank and its
    file."""
    return [
        {"agent_id": "a", "doc_id": i, "title": f"title {i}", "similarity": 0.9, "rank": 0.5, "media_id": f"f{i}"}
        for i in ids
    ]


_FILE = Joined("media", on={"agent_id": "agent_id", "doc_id": "doc_id"}, columns={"media_id": "media_id"}, left=True)


@pytest.mark.parametrize(
    "nearest",
    [Nearest("embedding", "[1,0]", similarity="similarity"), TextRank("search_vector", "basalt", rank="rank")],
    ids=["vector", "text"],
)
async def test_a_joined_ranked_read_over_a_store_that_repeats_a_row_answers_its_distinct_rows(
    nearest: Nearest | TextRank,
) -> None:
    """Flips if the store's answer to the one-statement joined read does not drop a ranked row it found twice, or does
    not count the ranked rows it found as the statement does (read_nearest then fails reading the count, or never
    asks again for the row the repeat cost it)."""
    store = _RankedStore(_docs("d1", "d2", "d2", "d3", "d4"))
    rows = await read_nearest(
        store,
        _keyed("decoded_joined_probe"),
        by={"agent_id": "a"},
        nearest=nearest,
        limit=3,
        columns=("doc_id", "title"),
        joins=[_FILE],
    )
    assert [row["doc_id"] for row in rows] == ["d1", "d2", "d3"]
    assert [row["media_id"] for row in rows] == ["fd1", "fd2", "fd3"]
    assert store.asked == [3, 6]


@pytest.mark.parametrize(
    "nearest",
    [Nearest("embedding", "[1,0]", similarity="similarity"), TextRank("search_vector", "basalt", rank="rank")],
    ids=["vector", "text"],
)
async def test_a_ranked_read_is_answered_no_more_rows_than_it_asks_for(nearest: Nearest | TextRank) -> None:
    """Flips if the store answers a ranked read more ranked rows than its ``LIMIT``, as the database never does."""
    store = _RankedStore(_docs("d1", "d2", "d3", "d4"))
    rows = await read_nearest(
        store, _keyed("decoded_plain_probe"), by={"agent_id": "a"}, nearest=nearest, limit=2, columns=("doc_id",)
    )
    assert [row["doc_id"] for row in rows] == ["d1", "d2"]
    assert store.asked == [2]


async def test_a_statement_that_is_no_ranked_read_is_refused() -> None:
    """Flips if the decoder answers a statement it cannot read as a ranked read, rather than failing loudly."""
    with pytest.raises(ValueError, match="not a ranked read"):
        await read_by(_RankedStore(_docs("d1")), "decoded_point_probe", by={"agent_id": "a"}, columns=("doc_id",))
