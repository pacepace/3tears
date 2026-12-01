"""integration: the rewrite proof of a paged entry reads every page of ``keyset_rows`` and compares it with the old
statement's rows.

A whole read later paged under the transport's row cap (shape ``rows``,
:func:`threetears.core.testing.rewrites.record_paged`) is held to the statement it replaced: every row the call reads
page after page to the last, in several statements, against the statement's rows, on the
columns both read. On the session's ``db_container`` (PostgreSQL), or YugabyteDB through
``THREETEARS_TEST_POSTGRES_URL``; a schema of its own.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest

from threetears.core.testing.rewrites import assert_rewrite_same

pytestmark = pytest.mark.integration

_GRANTS = "rwp_grants"


def _term(column: str) -> dict[str, Any]:
    return {"column": column, "cast": "uuid", "descending": False, "nullable": False, "nulls": None}


#: grants by a set of groups, read whole before; paged in (group_id, grant_id), group_id read for the sort alone
_BY_GROUPS: dict[str, Any] = {
    "shape": "rows",
    "helper": "keyset_rows",
    "function": "by_groups",
    "table": _GRANTS,
    "columns": ["grant_id", "role_id"],
    "old_sql": f"SELECT grant_id, role_id FROM {_GRANTS} WHERE group_id = ANY($1::uuid[])",
    "pins": [{"column": "group_id", "kind": "any", "cast": "uuid", "param": 1, "literal": None, "params": []}],
    "args": ["list(group_ids)"],
    "read": ["grant_id", "role_id", "group_id"],
    "order": [_term("group_id"), _term("grant_id")],
    "page": "PAGE",
}


@pytest.fixture
async def conn(db_container: str) -> AsyncIterator[asyncpg.Connection]:
    """A superuser connection on a fresh schema holding a grants table keyed by its grant id."""
    schema = f"rwp_{uuid.uuid4().hex[:12]}"
    connection = await asyncpg.connect(db_container)
    try:
        await connection.execute(f'CREATE SCHEMA "{schema}"')
        await connection.execute(f'SET search_path TO "{schema}"')
        await connection.execute(
            f"CREATE TABLE {_GRANTS} (grant_id uuid PRIMARY KEY, group_id uuid NOT NULL, role_id uuid NOT NULL)"
        )
        yield connection
    finally:
        await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await connection.close()


async def test_every_page_of_a_paged_read_gives_the_statement_s_rows(conn: asyncpg.Connection) -> None:
    """Flips if the proof of a paged entry stops reading keyset_rows to its last page, or compares a column the
    statement did not read (the sort's own group_id)."""
    await assert_rewrite_same(conn, _BY_GROUPS)


async def test_a_page_s_place_that_ties_drops_rows_and_fails_the_proof(conn: asyncpg.Connection) -> None:
    """Flips if the proof passes a paged call that drops rows: sorted by group_id alone, a page's place past its last
    row skips the rest of that group's grants (a group names many), so its rows are fewer than the statement's."""
    with pytest.raises(AssertionError, match="does not give the old statement's rows"):
        await assert_rewrite_same(conn, {**_BY_GROUPS, "order": [_term("group_id")]})
