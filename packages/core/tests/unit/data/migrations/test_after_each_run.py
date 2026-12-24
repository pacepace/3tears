"""``PackageMigrations.after_each_run``: a body every run calls once it leaves the package at its last migration.

A schema keeps what its first run built, and a later run under another setting applies nothing, so what follows the
schema (agent-acl's ``groups`` keys, declared from the catalog) is read on every run, not only on the run that built
it. A run capped below the package's last migration builds an older shape on purpose and calls nothing; a preview
changes nothing and calls nothing.
"""

from __future__ import annotations

import pytest

from threetears.core.data.migrations import MigrationRunner, MigrationScope, PackageMigrations
from threetears.core.data.store import DataStore

from .fake_store import FakeDataStore


def _runner(calls: list[str]) -> MigrationRunner:
    """one package of two migrations whose after-run body records each call.

    :param calls: where each call is recorded
    :ptype calls: list[str]
    :return: the runner
    :rtype: MigrationRunner
    """
    package = PackageMigrations(name="things", scope=MigrationScope.PLATFORM)

    async def create_things(store: DataStore) -> None:
        await store.execute("CREATE TABLE IF NOT EXISTS things (id UUID PRIMARY KEY)")

    async def index_things(store: DataStore) -> None:
        await store.execute("CREATE INDEX IF NOT EXISTS things_by_id ON things (id)")

    async def after(store: DataStore) -> None:
        calls.append("after")

    package.version(1)(create_things)
    package.version(2)(index_things)
    assert package.after_each_run(after) is after
    runner = MigrationRunner()
    runner.register(package)
    return runner


async def test_every_run_calls_it_the_one_that_applies_nothing_too() -> None:
    """Flips if the body runs only on a run that applied a migration: the second run applies nothing and still
    calls it, as a run under another setting on a schema already built does."""
    calls: list[str] = []
    store = FakeDataStore(schema="platform")
    runner = _runner(calls)
    assert await runner.apply_for_platform_schema(store) == 2
    assert calls == ["after"]
    assert await runner.apply_for_platform_schema(store) == 0
    assert calls == ["after", "after"]


async def test_a_run_capped_below_the_last_migration_does_not_call_it() -> None:
    """Flips if a capped run calls the body: what it reads may not exist yet."""
    calls: list[str] = []
    assert await _runner(calls).apply_for_platform_schema(FakeDataStore(schema="platform"), target=1) == 1
    assert calls == []


async def test_an_agent_scope_run_and_a_package_run_call_it() -> None:
    """Flips if either other apply skips the body."""
    calls: list[str] = []
    package = PackageMigrations(name="agent_things", scope=MigrationScope.AGENT)

    async def create(store: DataStore) -> None:
        await store.execute("CREATE TABLE IF NOT EXISTS agent_things (id UUID PRIMARY KEY)")

    async def after(store: DataStore) -> None:
        calls.append("agent")

    package.version(1)(create)
    package.after_each_run(after)
    runner = MigrationRunner()
    runner.register(package)
    assert await runner.apply_for_agent_schema(FakeDataStore(schema="agent_a")) == 1
    assert await runner.apply_package(FakeDataStore(schema="agent_b"), "agent_things") == 1
    assert calls == ["agent", "agent"]


async def test_a_preview_does_not_call_it() -> None:
    """Flips if a preview calls the body: it changed nothing, so there is nothing new to read."""
    calls: list[str] = []
    await _runner(calls).preview_for_scope(FakeDataStore(schema="platform"), MigrationScope.PLATFORM)
    assert calls == []


async def test_a_body_that_raises_fails_the_run() -> None:
    """Flips if the run swallows the body's refusal."""
    package = PackageMigrations(name="refused", scope=MigrationScope.PLATFORM)

    async def create(store: DataStore) -> None:
        await store.execute("CREATE TABLE IF NOT EXISTS refused (id UUID PRIMARY KEY)")

    async def refuse(store: DataStore) -> None:
        raise ValueError("the schema contradicts this process's declaration")

    package.version(1)(create)
    package.after_each_run(refuse)
    runner = MigrationRunner()
    runner.register(package)
    with pytest.raises(ValueError, match="contradicts"):
        await runner.apply_for_platform_schema(FakeDataStore(schema="platform"))
