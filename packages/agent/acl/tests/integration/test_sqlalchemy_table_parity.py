"""Integration parity: the access tables' SQLAlchemy factories build what the migrations build.

:mod:`threetears.agent.acl.l3_tables` writes the five tables out (``TableSchema`` cannot say their shape), so this
test builds the acl migration chain in one schema and the factories in another and compares the catalogs
(:mod:`threetears.core.testing.catalog_parity`): columns with their types, lengths, nullability, defaults and
generation expressions; every constraint by name and definition; every index by name and definition.

agent_acl's v007 also creates ``threetears_tenant_moves`` (core's table, beside the moveable ``namespaces``), from
``TENANT_MOVES_SCHEMA.create_statements``; a consumer declares it with ``TENANT_MOVES_SCHEMA.to_sqlalchemy_table``,
so the second test holds that declaration to what v007 built.

Excluded from CI (``-m "not integration"`` -- no docker on the runner);
run locally / in the integration lane with a docker daemon available.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from threetears.agent.acl.l3_tables import register_acl_tables
from threetears.agent.acl.migrations import register as register_acl
from threetears.core.collections.tenant_moves import TENANT_MOVES_SCHEMA
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.catalog_parity import migrated_and_emitted

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("group_names_unique", [True, False], ids=["names-unique", "names-are-labels"])
async def test_the_factories_build_what_the_migrations_build(db_container: str, group_names_unique: bool) -> None:
    """with group names unique, and for a deployment whose group names are labels (no group-name index either side)."""
    runner = MigrationRunner()
    register_acl(runner, group_names_unique=group_names_unique)
    tables = register_acl_tables(sa.MetaData(), group_names_unique=group_names_unique)

    migrated, emitted = await migrated_and_emitted(db_container, runner, list(tables.values()))

    assert emitted == migrated


async def test_the_moves_table_declaration_builds_what_v007_builds(db_container: str) -> None:
    runner = MigrationRunner()
    register_acl(runner)
    table = TENANT_MOVES_SCHEMA.to_sqlalchemy_table(sa.MetaData())

    migrated, emitted = await migrated_and_emitted(db_container, runner, [table])

    assert emitted == migrated
