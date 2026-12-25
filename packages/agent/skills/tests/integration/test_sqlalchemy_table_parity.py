"""Integration parity: SQLAlchemy table factories vs canonical migration DDL.

The agent-skills :func:`agent_skills_table` /
:func:`agent_skill_invocations_table` factories construct standalone
SQLAlchemy ``Table`` objects (the collections hand-roll their SQL and
are not :class:`SchemaBackedCollection` subclasses, so there is no
``TableSchema`` single source of truth to delegate to -- see
``tables.py`` module docstring). A standalone factory risks drifting
from the schema the canonical migrations produce, so this test builds
both and compares them through the catalog
(:mod:`threetears.core.testing.catalog_parity`): columns with their
types, lengths, nullability and defaults; every constraint by name and
definition; every index by name and definition.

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
from threetears.conversations.migrations import register as register_conversations
from threetears.core.data.migrations import MigrationRunner
from threetears.core.testing.catalog_parity import migrated_and_emitted

pytestmark = pytest.mark.integration

_TABLES = ("agent_skills", "agent_skill_invocations")


def _build_runner() -> MigrationRunner:
    """Register conversations + agent-skills on a fresh runner.

    Conversations is required because skills declares
    ``depends_on=("conversations",)``.

    :return: a runner ready to apply the skills migration chain
    :rtype: MigrationRunner
    """
    runner = MigrationRunner()
    register_conversations(runner)
    # the factories describe the tables after the held contract step (v008 drops v002's conversation index)
    register_skills(runner, held_contract=True)
    return runner


@pytest.fixture
def metadata() -> sa.MetaData:
    """Build a metadata carrying both factory tables.

    A sync fixture: declaring the tables is Python over every column, the test's setup and never a turn of its loop.

    :return: metadata with ``agent_skills`` + ``agent_skill_invocations``
    :rtype: sa.MetaData
    """
    metadata = sa.MetaData()
    agent_skills_table(metadata)
    agent_skill_invocations_table(metadata)
    return metadata


async def test_the_factories_build_what_the_migrations_build(pg_url: str, metadata: sa.MetaData) -> None:
    migrated, emitted = await migrated_and_emitted(pg_url, _build_runner(), [metadata.tables[name] for name in _TABLES])

    assert emitted == migrated
