"""Integration parity: the ``audit_events`` SQLAlchemy factory builds what the migrations build.

:mod:`threetears.agent.audit.l3_tables` writes the table out (no collection describes it), so this test builds the
agent-audit migration chain, held contract step included, in one schema and the factory in another and compares the
catalogs (:mod:`threetears.core.testing.catalog_parity`): columns with their types, nullability and defaults; every
constraint by name and definition; every index by name and definition.

Excluded from CI (``-m "not integration"`` -- no docker on the runner);
run locally / in the integration lane with a docker daemon available.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from threetears.agent.audit.l3_tables import audit_events_table
from threetears.agent.audit.migrations import register as register_audit
from threetears.core.cache.l1_lru import L1_EVICTION_INFO
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.catalog_parity import migrated_and_emitted
from threetears.core.testing.l1_tables import TEST_L1_TABLE

pytestmark = pytest.mark.integration


async def test_the_factory_builds_what_the_migrations_build(db_container: str) -> None:
    runner = MigrationRunner()
    register_audit(runner, held_contract=True)
    table = audit_events_table(sa.MetaData(), l1_eviction=TEST_L1_TABLE)

    migrated, emitted = await migrated_and_emitted(db_container, runner, [table])

    assert emitted == migrated


def test_the_table_carries_the_policy_its_consumer_gives() -> None:
    table = audit_events_table(sa.MetaData(), l1_eviction=TEST_L1_TABLE)

    assert table.info.get(L1_EVICTION_INFO) is TEST_L1_TABLE
