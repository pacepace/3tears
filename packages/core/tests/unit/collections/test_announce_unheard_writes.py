"""writes no collection made are put on the epoch system by advancing their tables with no rows.

A schema migration or a restore changes rows it cannot name. Advancing each table it wrote, and
publishing nothing, is what makes every follower drop what it holds of the table: the reach is
unknown, so everything derived from the table goes.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from types import SimpleNamespace

import pytest

from threetears.core.collections import announce_unheard_writes
from threetears.core.collections.epoch_change import ChangedRow
from threetears.core.collections.generation import (
    GenerationMarks,
    GenerationVerdict,
    collection_classes,
    note_tenancy_class,
    restore_collection_classes,
)
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.tenancy import TENANT_BY_SCHEMA, epoch_change_key, tenant_column


def _settle(marks: GenerationMarks, table: str, token: str | None) -> GenerationVerdict:
    """judge ``token`` and take it as the mark unless current: a catch-up whose epochs all applied."""
    verdict = marks.judge(table, token)
    if verdict is not GenerationVerdict.CURRENT:
        marks.adopt_generation(table, token)
    return verdict


class _Source:
    """counts per table under one incarnation; refuses the tables it is told to."""

    def __init__(self, refuse: frozenset[str] = frozenset()) -> None:
        self.counts: dict[str, int] = {}
        self.refuse = refuse

    async def current(self, table_name: str) -> str:
        return f"inc-a:{self.counts.get(table_name, 0)}"

    async def advance(self, table_name: str) -> str | None:
        if table_name in self.refuse:
            raise GenerationUnavailableError(f"no write on the bucket for {table_name}")
        self.counts[table_name] = self.counts.get(table_name, 0) + 1
        return f"inc-a:{self.counts[table_name]}"


async def test_each_table_is_advanced_once_and_its_token_returned() -> None:
    source = _Source()
    tokens = await announce_unheard_writes(source, ["groups", "roles", "groups"])
    assert tokens == {"groups": "inc-a:1", "roles": "inc-a:1"}
    assert source.counts == {"groups": 1, "roles": 1}


async def test_a_follower_that_heard_no_rows_drops_the_table() -> None:
    marks = GenerationMarks()
    marks.follow("group_members")
    assert _settle(marks, "group_members", "inc-a:0") is GenerationVerdict.FIRST_SIGHT
    tokens = await announce_unheard_writes(_Source(), ["group_members"])
    verdict = _settle(marks, "group_members", tokens["group_members"])
    assert verdict is GenerationVerdict.MISSED


async def test_every_table_is_attempted_and_the_failures_are_raised_together() -> None:
    source = _Source(refuse=frozenset({"groups", "roles"}))
    with pytest.raises(GenerationUnavailableError) as raised:
        await announce_unheard_writes(source, ["groups", "group_members", "roles", "role_assignments"])
    assert source.counts == {"group_members": 1, "role_assignments": 1}
    assert "groups" in str(raised.value) and "roles" in str(raised.value)


class _SaysNothing(_Source):
    """advances, but returns no generation for the tables it is told to."""

    def __init__(self, silent: frozenset[str]) -> None:
        super().__init__()
        self.silent = silent

    async def advance(self, table_name: str) -> str | None:
        token = await super().advance(table_name)
        return None if table_name in self.silent else token


async def test_an_advance_that_returns_no_generation_fails_the_announcement() -> None:
    """an announcement that may have reached no follower leaves every one serving the old rows."""
    source = _SaysNothing(silent=frozenset({"roles"}))
    with pytest.raises(GenerationUnavailableError, match="roles"):
        await announce_unheard_writes(source, ["groups", "roles"])
    assert source.counts == {"groups": 1, "roles": 1}, "every table is still attempted"


class _Recording:
    """a source that keeps the change log: notes the key each record is appended under."""

    def __init__(self) -> None:
        self.keys: list[str] = []

    async def current(self, table_name: str) -> str:
        return "inc:0"

    async def advance(self, table_name: str) -> str:
        raise AssertionError("a recording source is advanced with its change")

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
        reason: str | None = None,
    ) -> str:
        self.keys.append(epoch_change_key(table_name, tenant))
        return f"inc:{len(self.keys)}"


class _DeclaredByColumn:
    """a class that declares its table's tenancy: a platform table keyed by its customer."""

    schema = SimpleNamespace(name="announced_declared")
    tenancy = tenant_column("customer_id")


@pytest.fixture
def declared() -> Iterator[None]:
    saved = collection_classes()
    note_tenancy_class(_DeclaredByColumn)
    yield
    restore_collection_classes(saved)


async def test_a_table_no_class_declares_is_announced_under_the_tenancy_given(declared: None) -> None:
    """Flips if the tenancy given is ignored: a provider table no imported class declares goes on ``_all``, where none
    of its pods read it, and every pod keeps the rows the upgrade rewrote."""
    source = _Recording()
    await announce_unheard_writes(source, ["announced_provider"], schema="agent_a", tenancy=TENANT_BY_SCHEMA)
    assert source.keys == ["s-agent_a.announced_provider.e"]


async def test_the_tenancy_by_table_keys_only_the_tables_it_names(declared: None) -> None:
    source = _Recording()
    await announce_unheard_writes(
        source,
        ["announced_provider", "announced_other"],
        schema="agent_a",
        tenancy={"announced_provider": TENANT_BY_SCHEMA},
    )
    assert source.keys == ["_all.announced_other.e", "s-agent_a.announced_provider.e"]


async def test_a_class_declared_table_keeps_its_declaration_whatever_tenancy_is_given(declared: None) -> None:
    """Flips if the tenancy given overrides a class's declaration: the table's records would leave the key its pods
    read them by."""
    source = _Recording()
    await announce_unheard_writes(source, ["announced_declared"], schema="agent_a", tenancy=TENANT_BY_SCHEMA)
    assert source.keys == ["_all.announced_declared.e"]


async def test_without_a_tenancy_an_undeclared_table_goes_on_all_as_before(declared: None) -> None:
    source = _Recording()
    await announce_unheard_writes(source, ["announced_provider"], schema="agent_a")
    assert source.keys == ["_all.announced_provider.e"]
