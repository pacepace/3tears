"""Integration parity: the checkpoint tables' SQLAlchemy factories build what the migrations build.

:mod:`threetears.langgraph.l3_tables` writes the two tables out (no collection describes them), so this test builds
the langgraph migration chain in one schema and the factories in another and compares the catalogs
(:mod:`threetears.core.testing.catalog_parity`): columns with their types, lengths, nullability and defaults; every
constraint by name and definition; every index by name and definition.

Excluded from CI (``-m "not integration"`` -- no docker on the runner);
run locally / in the integration lane with a docker daemon available.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from threetears.core.cache.l1_lru import L1_EVICTION_INFO
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.catalog_parity import migrated_and_emitted
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.langgraph.l3_tables import CHECKPOINT_TABLE_NAMES, register_checkpoint_tables
from threetears.langgraph.migrations import register as register_langgraph

pytestmark = pytest.mark.integration


async def test_the_factories_build_what_the_migrations_build(db_container: str) -> None:
    runner = MigrationRunner()
    register_langgraph(runner)
    tables = register_checkpoint_tables(sa.MetaData(), l1_eviction=TEST_L1_TABLE)

    migrated, emitted = await migrated_and_emitted(db_container, runner, [tables[n] for n in CHECKPOINT_TABLE_NAMES])

    assert emitted == migrated


def test_each_table_carries_the_policy_its_consumer_gives() -> None:
    tables = register_checkpoint_tables(sa.MetaData(), l1_eviction=TEST_L1_TABLE)

    assert {name: table.info.get(L1_EVICTION_INFO) for name, table in tables.items()} == {
        name: TEST_L1_TABLE for name in CHECKPOINT_TABLE_NAMES
    }
