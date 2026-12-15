"""Integration parity: ``namespaces`` from the access factories plus :func:`add_tool_columns` is what the access
migrations and this package's platform migrations build together (:mod:`threetears.core.testing.catalog_parity`).

Excluded from CI (``-m "not integration"`` -- no docker on the runner);
run locally / in the integration lane with a docker daemon available.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from threetears.agent.acl.l3_tables import ACL_TABLE_NAMES, register_acl_tables
from threetears.agent.acl.migrations import register as register_acl
from threetears.agent.tools.namespace_columns import add_tool_columns
from threetears.agent.tools.platform_migrations import register as register_tools_platform
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.catalog_parity import migrated_and_emitted

pytestmark = pytest.mark.integration


async def test_namespaces_carries_both_packages_columns(db_container: str) -> None:
    runner = MigrationRunner()
    register_acl(runner)
    register_tools_platform(runner, depends_on=("agent_acl",))
    tables = register_acl_tables(sa.MetaData())
    add_tool_columns(tables["namespaces"])

    migrated, emitted = await migrated_and_emitted(
        db_container, runner, [tables[name] for name in ACL_TABLE_NAMES], compared=("namespaces",)
    )

    assert emitted == migrated
