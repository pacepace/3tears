"""the BigQuery store keeps the filtered contracts (``tests/filtered_contract.py``), against a real BigQuery dataset.

The same classes ``SqlL3Backend`` keeps over Postgres and ``SqliteL3Backend`` over a file. Where it runs, and what it
needs, is as ``test_bigquery_l3_contract_live.py`` says: ``THREETEARS_TEST_BIGQUERY_PROJECT`` names the project, a
run works in a dataset of its own, or in the one ``THREETEARS_TEST_BIGQUERY_DATASET`` names.

Run locally, from the repo root::

    THREETEARS_TEST_BIGQUERY_PROJECT=<project> ./scripts/test-integration.sh --here -k bigquery
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Iterator

import pytest

from packages.core.tests.filtered_contract import (
    FILTERED_SCHEMAS,
    NEAREST_SCHEMAS,
    FilteredDeleteContract,
    FilteredReadContract,
    NearestReadContract,
)
from packages.core.tests.live.bigquery_dataset import remove_run_tables, store_url
from threetears.core.backends import BigQueryL3Backend, l3_store

pytestmark = [pytest.mark.integration, pytest.mark.live, pytest.mark.secrets]

_PROJECT_VARIABLE = "THREETEARS_TEST_BIGQUERY_PROJECT"
_LOCATION_VARIABLE = "THREETEARS_TEST_BIGQUERY_LOCATION"
_DATASET_VARIABLE = "THREETEARS_TEST_BIGQUERY_DATASET"
#: every table of the contracts, each named once
_SCHEMAS = tuple({schema.name: schema for schema in (*FILTERED_SCHEMAS, *NEAREST_SCHEMAS)}.values())


def _named() -> tuple[str, str | None, str | None]:
    """the project the tests run in, its location and the dataset named for them, or a skip without a project."""
    project = os.environ.get(_PROJECT_VARIABLE, "")
    if not project:
        pytest.skip(f"{_PROJECT_VARIABLE} is not set: the BigQuery store's live tests need a project to run in")
    return project, os.environ.get(_LOCATION_VARIABLE) or None, os.environ.get(_DATASET_VARIABLE) or None


@pytest.fixture(scope="module", autouse=True)
def contract_tables_removed() -> Iterator[None]:
    """delete the contract's tables from a dataset the run was named; a dataset of its own is deleted whole."""
    yield
    if os.environ.get(_PROJECT_VARIABLE):
        remove_run_tables(*_named(), tables=[schema.name for schema in _SCHEMAS])


@pytest.fixture
async def store() -> AsyncIterator[BigQueryL3Backend]:
    """an open store over the run's dataset, holding the contract's tables, each emptied."""
    async with l3_store(store_url(*_named())) as opened:
        assert isinstance(opened, BigQueryL3Backend)
        for schema in _SCHEMAS:
            opened.register_schema(schema.name, schema)
        await asyncio.gather(*(opened.truncate(schema.name) for schema in _SCHEMAS))
        yield opened


class TestTheBigQueryStoreReadsByAFilter(FilteredReadContract):
    """the filtered read, on BigQuery."""


class TestTheBigQueryStoreDeletesByAFilter(FilteredDeleteContract):
    """the filtered delete, on BigQuery."""


class TestTheBigQueryStoreReadsTheNearestRows(NearestReadContract):
    """the nearest-vector read, on BigQuery."""
