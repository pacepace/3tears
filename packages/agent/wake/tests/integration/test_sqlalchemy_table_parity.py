"""Integration parity: SQLAlchemy table factories vs canonical migration DDL.

The agent-wake :func:`agent_wake_schedules_table` /
:func:`wake_fires_table` / :func:`webhook_subscriptions_table` /
:func:`webhook_refusals_table` factories construct standalone SQLAlchemy
``Table`` objects (the collections hand-roll their SQL and are not
:class:`SchemaBackedCollection` subclasses, so there is no
``TableSchema`` single source of truth to delegate to -- see
``tables.py`` module docstring). A standalone factory risks drifting
from the canonical migration DDL, so this test builds the wake chain
(with its conversations + agent-skills dependencies, after the held
contract step) and the factories, and compares them through the catalog
(:mod:`threetears.core.testing.catalog_parity`).

The agent-skills factory tables are also emitted so the wake FKs to
``agent_skills(skill_id)`` resolve; only the wake tables are compared.

The factory carries only columns + constraints + indexes -- it does
NOT carry any trigger / function DDL (none of the wake tables have a
trigger today; if one is added later, it lives in the migration and
the consumer installs it, exactly as agent-skills documents for its
FTS ``search_vector`` trigger).

Excluded from CI (``-m "not integration"`` -- no docker on the runner);
run locally / in the integration lane with a docker daemon available.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from threetears.agent.skills.migrations import register as register_skills
from threetears.agent.skills.tables import (
    agent_skill_invocations_table,
    agent_skills_table,
)
from threetears.agent.wake.migrations import register as register_wake
from threetears.agent.wake.tables import (
    agent_wake_schedules_table,
    wake_fires_table,
    webhook_refusals_table,
    webhook_subscriptions_table,
)
from threetears.conversations.migrations import register as register_conversations
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.catalog_parity import migrated_and_emitted

pytestmark = pytest.mark.integration

# The wake tables this factory exposes, in dependency order:
# agent_wake_schedules (FK target of wake_fires) first,
# webhook_subscriptions (the other FK target of wake_fires, and of
# webhook_refusals) next, then wake_fires and webhook_refusals. Only these
# are compared; the agent_skills tables are emitted into the factory schema
# solely so the skill_id / default_skill_id FKs resolve.
_TABLES = (
    "agent_wake_schedules",
    "webhook_subscriptions",
    "wake_fires",
    "webhook_refusals",
)

# Tables emitted into the factory schema in DDL order: agent_skills
# first (FK target for schedules + subscriptions), then the wake tables
# in their own dependency order. agent_skill_invocations is included to
# match the agent_skills factory's own composite-FK shape (harmless;
# the wake tables do not reference it).
_FACTORY_EMIT_ORDER = (
    "agent_skills",
    "agent_skill_invocations",
    "agent_wake_schedules",
    "webhook_subscriptions",
    "wake_fires",
    "webhook_refusals",
)


def _build_runner() -> MigrationRunner:
    """Register conversations + agent-skills + agent-wake on a fresh runner.

    Conversations + agent-skills are required because wake declares
    ``depends_on=("conversations", "agent_skills")``.

    :return: a runner ready to apply the wake migration chain
    :rtype: MigrationRunner
    """
    runner = MigrationRunner()
    register_conversations(runner)
    register_skills(runner)
    # the factories describe the tables after the held contract step (v015 drops the unread indexes)
    register_wake(runner, held_contract=True)
    return runner


@pytest.fixture
def metadata() -> sa.MetaData:
    """Build a metadata carrying the agent-skills + wake factory tables.

    Registration order matters for FK resolution: agent_skills (FK
    target) before the wake tables; agent_wake_schedules +
    webhook_subscriptions (FK targets of wake_fires) before wake_fires.

    A sync fixture: declaring the tables is Python over every column, the test's setup and never a turn of its loop.

    :return: metadata with all five tables registered
    :rtype: sa.MetaData
    """
    metadata = sa.MetaData()
    agent_skills_table(metadata)
    agent_skill_invocations_table(metadata)
    agent_wake_schedules_table(metadata)
    webhook_subscriptions_table(metadata)
    wake_fires_table(metadata)
    webhook_refusals_table(metadata)
    return metadata


async def test_the_factories_build_what_the_migrations_build(pg_url: str, metadata: sa.MetaData) -> None:
    migrated, emitted = await migrated_and_emitted(
        pg_url,
        _build_runner(),
        [metadata.tables[name] for name in _FACTORY_EMIT_ORDER],
        compared=_TABLES,
    )

    assert emitted == migrated
