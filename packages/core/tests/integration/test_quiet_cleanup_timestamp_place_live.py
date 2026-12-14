"""Integration: quiet-time cleanup pages a scope of a table keyed by a timestamp past page 1, on a real database.

Run 20 (2026-12-08): cleanup's page 2 of ``result_snapshots_by_id`` (scope AK, 1,105 versions in the window, a batch of
500) bound its ``source_timestamp`` place as text, ``$8::text::timestamptz``. The L3 rail's broker made that ISO text
a datetime, and asyncpg refused a datetime for a text placeholder before sending the statement: every pass failed
there. Here the real statements run through asyncpg, as a pool sends them and as the rail's broker binds them (each
parameter through 3tears' ``transport_param`` and the request's JSON, then the broker's decode of a scalar ISO
datetime string, mirrored from the hub's ``aibots/hub/broker/read_rows.py::deserialize_param``), so a refusal is
asyncpg's own.

Against the session ``db_container``: Postgres in the ``integration`` suite, YugabyteDB in ``integration_yugabyte``.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import datetime
from typing import Any, cast

import asyncpg
import pytest

from threetears.core.backends.schema_sql import json_default, transport_param
from threetears.core.collections.cleanup_progress import CLEANUP_PROGRESS_SCHEMA
from threetears.core.collections.owed_holds import OWED_FILES_SCHEMA
from threetears.core.collections.quiet_cleanup import LoadGate, QuietCleanup
from threetears.core.collections.run_markers import RUN_MARKERS_SCHEMA
from threetears.core.collections.schema_backed import DATETIMETZ_TYPE, INT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.collections.scope_epochs import WHOLE, EpochSnapshot, ScopeEpochs
from threetears.core.ddl.row_epoch import row_versions
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.core.testing.plans import on_yugabyte

pytestmark = pytest.mark.integration

#: a results table keyed by a timestamp, as reports declares ``result_snapshots_by_id``
_SNAPSHOTS = TableSchema(
    name="qt_snapshots",
    primary_key=("office_key", "source_timestamp"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("source_timestamp", DATETIMETZ_TYPE),
        Column("join_state_code", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
    ],
    row_epoch=row_versions("join_state_code"),
    l1_eviction=TEST_L1_TABLE,
)

#: run 20's scope: 1,105 keys, each a distinct snapshot time; here each with two versions under the floor
_KEYS = 1_105
#: a page of cleanup's (quiet_cleanup._DEFAULT_BATCH)
_PAGE = 500
_BASE = 1_000_000 << 15

#: aibots/hub/broker/read_rows.py ``_ISO_DATETIME_RE``: the broker makes a scalar string starting so a datetime
_HUB_ISO_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
#: a placeholder cast to an array of timestamps, whose ISO elements the broker restores (``deserialize_params``)
_TEMPORAL_ARRAY = re.compile(r"\$(\d{1,5})(?!\d)\s*::\s*timestamptz\[\]", re.IGNORECASE)


def _as_the_rail_binds(query: str, params: Sequence[Any]) -> list[Any]:
    """``params`` as the rail's broker hands them to asyncpg: sent as ``NatsProxyL3Backend`` sends them, then decoded
    as the hub's ``deserialize_params`` decodes them (scalars by ``deserialize_param``: an ISO datetime string made a
    datetime whatever its placeholder's type)."""
    sent = json.loads(json.dumps([transport_param(value) for value in params], default=json_default))
    arrays = {int(match.group(1)) for match in _TEMPORAL_ARRAY.finditer(query)}
    bound: list[Any] = []
    for number, value in enumerate(sent, start=1):
        if isinstance(value, list) and number in arrays:
            value = [_restored(element) for element in value]
        elif isinstance(value, str):
            value = _restored(value)
        bound.append(value)
    return bound


def _restored(value: Any) -> Any:
    from_text = value
    if isinstance(value, str) and _HUB_ISO_DATETIME.match(value):
        try:
            from_text = datetime.fromisoformat(value)
        except ValueError:
            from_text = value
    return from_text


class _Epochs:
    """the scope epochs cleanup listens to, nothing loading."""

    def __init__(self, scopes: list[str]) -> None:
        self.snap = EpochSnapshot(version=1, writing=None, epochs={WHOLE: 1, **dict.fromkeys(scopes, 1)}, previous={})

    def on_change(self, listener: Callable[[], None]) -> Callable[[], None]:
        return lambda: None

    async def snapshot(self) -> EpochSnapshot:
        return self.snap


class _Sender:
    """the connection cleanup runs on: each statement sent as a pool sends it, or as the rail's broker binds it."""

    def __init__(self, conn: asyncpg.Connection, yugabyte: bool, rail: bool) -> None:
        self._conn = conn
        self._yugabyte = yugabyte
        self._rail = rail
        self.pages = 0

    async def answers_from_yugabyte(self) -> bool:
        return self._yugabyte

    def _params(self, query: str, params: Sequence[Any]) -> list[Any]:
        return _as_the_rail_binds(query, params) if self._rail else list(params)

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        if 't."join_state_code" = ' in query and "LIMIT" in query:
            # a page of the scope's versions (QuietCleanup._candidates)
            self.pages += 1
        rows = await self._conn.fetch(query, *self._params(query, params))
        return [dict(row) for row in rows]

    async def execute(self, query: str, /, *params: Any) -> str:
        return str(await self._conn.execute(query, *self._params(query, params)))


@pytest.fixture
async def conn(db_container: str) -> AsyncIterator[asyncpg.Connection]:
    schema = f"cleanup_ts_{uuid.uuid4().hex[:8]}"
    held = await asyncpg.connect(db_container, command_timeout=300)
    try:
        yugabyte = await on_yugabyte(held)
        await held.execute(f"CREATE SCHEMA {schema}")
        await held.execute(f"SET search_path = {schema}")
        # the hub's session answers in UTC
        await held.execute("SET TIME ZONE 'UTC'")
        # the owed-file holds table beside the tables, as a schema cleanup runs on declares it: cleanup reads its holds
        # before it removes anything (QuietCleanup's owed_files)
        for declared in (_SNAPSHOTS, RUN_MARKERS_SCHEMA, CLEANUP_PROGRESS_SCHEMA, OWED_FILES_SCHEMA):
            for statement in declared.create_statements(yugabyte=yugabyte):
                await held.execute(statement)
        yield held
    finally:
        await held.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await held.close()


@pytest.mark.parametrize("rail", [True, False], ids=["through-the-rail", "direct-pool"])
async def test_cleanup_pages_a_timestamp_keyed_scope_past_page_one(conn: asyncpg.Connection, rail: bool) -> None:
    """Flips if cleanup's page past page 1 of a scope of a table keyed by a timestamp is refused (run 20: the place
    bound as text, ``$n::text::timestamptz``, which the rail's broker made a datetime) or pages wrong, on either
    transport: every superseded version of the scope goes, every newest stays."""
    for version in range(2):
        await conn.execute(
            "INSERT INTO qt_snapshots (office_key, source_timestamp, join_state_code, votes, epoch, gone) "
            "SELECT 'gv_AK', timestamptz '2026-11-13 18:00:00+00' + g * interval '1 second', 'AK', g, $1::bigint, "
            "false FROM generate_series(0, $2 - 1) g",
            _BASE + version,
            _KEYS,
        )
    sender = _Sender(conn, await on_yugabyte(conn), rail)

    async def window() -> int | None:
        return _BASE + 2

    gate = LoadGate(cast(ScopeEpochs, _Epochs(["AK"])))
    swept = await QuietCleanup(sender, (_SNAPSHOTS,), gate, window, batch=_PAGE, run_markers=None).clean()
    assert swept.finished
    assert swept.removed == _KEYS
    # 2,210 versions in pages of 500: the scope was paged well past page 1
    assert sender.pages >= 3, sender.pages
    left = await conn.fetchval(
        "SELECT count(*) FROM qt_snapshots WHERE join_state_code = 'AK' AND epoch = $1", _BASE + 1
    )
    assert left == _KEYS
    assert await conn.fetchval("SELECT count(*) FROM qt_snapshots WHERE epoch = $1", _BASE) == 0
