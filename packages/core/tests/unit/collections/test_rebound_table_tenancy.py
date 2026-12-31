"""a collection whose instance is bound to another name than its class declares keys its records by its own tenancy.

The hub's ``AuditEventCollection`` declares ``platform_audit.audit_events`` on its class, and each instance rebinds its
schema to the deployment's ``<schema>_audit.audit_events`` and answers ``audit_events`` for its table. The registry
lookups (:func:`~threetears.core.collections.generation.tenancy_of_table`) find a declaration by the class's name, so
the instance's own advance, asking by the bound name, found none: it took the undeclared fallback and reported the
table undeclared (ERROR and ``threetears_undeclared_table_total``) once a process, a fallback due to become a refusal.
The collection knows its own tenancy; its advance names it.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any
from unittest.mock import MagicMock

import pytest
from prometheus_client import REGISTRY

from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections.manifest import load_declared_collections
from threetears.core.collections.generation import WRITE_GENERATION
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.collections.schema_backed import (
    STRING_TYPE,
    UUID_TYPE,
    Column,
    SchemaBackedCollection,
    TableSchema,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.entities.base import BaseEntity
from threetears.core.eviction import Declared, Policy
from threetears.core.tenancy import epoch_change_key, tenant_column, value_tenant
from threetears.core.testing.kv import FakeNatsClient
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationSource

_TABLE = "rebound_tenancy_rows"
_TENANT = "customer_id"
_CUSTOMER = "0193a2b4-0000-7000-8000-0000000000c1"
_LOGGER = "threetears.core.collections.undeclared_tables"


class _Row(BaseEntity):
    primary_key_field = "id"


class _ReboundRows(SchemaBackedCollection[_Row]):
    """declared under one schema on its class, bound under another per instance: the audit collection's shape."""

    schema = TableSchema(
        name=f"declared_schema.{_TABLE}",
        primary_key="id",
        columns=[Column("id", STRING_TYPE), Column(_TENANT, UUID_TYPE, nullable=True)],
        tenancy=tenant_column(_TENANT),
        write_generation=WRITE_GENERATION,
        l1_eviction=Declared(Policy.EVICTABLE, "a test's table bound per instance"),
    )

    def __init__(self, *args: Any, bound_schema: str, **kwargs: Any) -> None:
        object.__setattr__(self, "schema", dataclasses.replace(type(self).schema, name=f"{bound_schema}.{_TABLE}"))
        super().__init__(*args, **kwargs)

    @property
    def table_name(self) -> str:
        return _TABLE

    @property
    def entity_class(self) -> type[_Row]:
        return _Row


def _store() -> Any:
    """a store over a stand-in pool that accepts every write and holds no row."""
    store: Any = SqlL3Backend(MagicMock())

    async def fetch(query: str, *_params: Any) -> list[dict[str, Any]]:
        return []

    async def fetchrow(query: str, *_params: Any) -> dict[str, Any] | None:
        return None

    async def execute(query: str, *_params: Any) -> str:
        return "INSERT 0 1"

    store.fetch, store.fetchrow, store.execute = fetch, fetchrow, execute
    return store


@pytest.fixture
def _declared() -> None:
    """the startup loader run, off the event loop: it imports every listed collection module, as a process start does."""
    load_declared_collections()


def _undeclared_count(lookup: str) -> float:
    value = REGISTRY.get_sample_value("threetears_undeclared_table_total", {"table": _TABLE, "lookup": lookup})
    return 0.0 if value is None else value


@pytest.mark.usefixtures("_declared")
async def test_an_instance_bound_under_another_name_advances_with_its_declared_tenancy(caplog: Any) -> None:
    """Flips if a collection's own advance looks its tenancy up by the name its instance is bound to, which no class
    declares: the lookup's undeclared fallback is taken, logged at ERROR and counted, instead of the collection's own
    declaration; or if its record is not keyed by the row's tenant."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    registry = CollectionRegistry()
    registry.configure(l3_pool=_store())
    registry.set_generation_source(source)
    rows = _ReboundRows(registry, DefaultCoreConfig(), None, bound_schema="bound_schema")

    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        await rows.save_entity(rows.create({"id": "r1", _TENANT: _CUSTOMER}))

    assert [r.getMessage() for r in caplog.records if r.name == _LOGGER] == [], "no undeclared-table fallback"
    assert _undeclared_count("tenancy") == 0.0
    log = bus.change_log(EPOCH_CHANGES_BUCKET)
    keys = [entry.key for entry in await log.records_after(f"*.{_TABLE}.e", 0, 100)]
    assert keys == [epoch_change_key(_TABLE, value_tenant(_CUSTOMER))]
