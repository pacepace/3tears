"""unit: the unusable-index repair runs a statement again when YugabyteDB answers it with a serialization conflict.

The repair runs right after DDL (the build that failed), when a statement can still be planned on the table's schema
version from before it: YugabyteDB answers that with SQLSTATE 40001 ("schema version mismatch for table ...: expected
3, got 2") and leaves the retry to the client. Raised, it failed a whole migrate run (#1577).
"""

from __future__ import annotations

from typing import Any

import asyncpg
import pytest

from threetears.core.ddl.index_health import rebuild_unusable_indexes

_INDEX_DEF = "CREATE UNIQUE INDEX ux_u_c ON heal.u USING lsm (c)"
_DROP = 'DROP INDEX IF EXISTS "heal"."ux_u_c"'


def _mismatch() -> asyncpg.PostgresError:
    return asyncpg.SerializationError("schema version mismatch for table u: expected 3, got 2")


class _Conn:
    """one asyncpg-shaped connection: answers the DDL lock and one unusable unique index until it is built again; the
    first statement holding ``fails_on`` raises ``error``."""

    def __init__(self, *, fails_on: str, error: BaseException) -> None:
        self.statements: list[str] = []
        self._unusable = True
        self._fails_on = fails_on
        self._error: BaseException | None = error

    def _said(self, sql: str) -> None:
        self.statements.append(sql)
        if self._error is not None and self._fails_on in sql:
            error, self._error = self._error, None
            raise error

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        self._said(sql)
        if "current_database" in sql:
            return [{"database_name": "aibots"}]
        if "pg_try_advisory_lock" in sql:
            return [{"acquired": True}]
        if "pg_advisory_unlock" in sql:
            return [{"released": True}]
        if "indisvalid" in sql and self._unusable:
            return [
                {
                    "schema_name": "heal",
                    "table_name": "u",
                    "index_name": "ux_u_c",
                    "is_unique": True,
                    "definition": _INDEX_DEF,
                    "predicate": None,
                    "key_terms": ["c"],
                }
            ]
        return []

    async def execute(self, sql: str, *params: Any) -> str:
        self._said(sql)
        if sql == _INDEX_DEF:
            self._unusable = False
        return "OK"


async def test_a_conflict_in_the_duplicate_check_is_run_again_before_any_index_is_dropped() -> None:
    """Flips if a retryable conflict in the duplicate-key read reaches the migrate run."""
    conn = _Conn(fails_on="HAVING count(*) > 1", error=_mismatch())
    assert [index.name for index in await rebuild_unusable_indexes(conn, ["heal"])] == ["ux_u_c"]
    checks = [n for n, sql in enumerate(conn.statements) if "HAVING count(*) > 1" in sql]
    assert len(checks) == 2
    assert checks[-1] < conn.statements.index(_DROP)


async def test_a_conflict_in_the_build_drops_what_it_left_and_builds_whole() -> None:
    """Flips if a build that conflicted is raised, or built again over the index it may have left behind."""
    conn = _Conn(fails_on=_INDEX_DEF, error=_mismatch())
    assert [index.name for index in await rebuild_unusable_indexes(conn, ["heal"])] == ["ux_u_c"]
    assert [sql for sql in conn.statements if sql in (_DROP, _INDEX_DEF)] == [_DROP, _INDEX_DEF, _DROP, _INDEX_DEF]


@pytest.mark.parametrize("fails_on", ["HAVING count(*) > 1", _INDEX_DEF])
async def test_any_other_error_is_raised_at_once(fails_on: str) -> None:
    """Flips if the repair hides or repeats an error that is not a conflict to run again."""
    conn = _Conn(fails_on=fails_on, error=asyncpg.InsufficientPrivilegeError("permission denied for table u"))
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await rebuild_unusable_indexes(conn, ["heal"])
    assert len([sql for sql in conn.statements if fails_on in sql]) == 1
