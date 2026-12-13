"""the BigQuery store keeps the L3 contract (``tests/l3_contract.py``), against a real BigQuery dataset.

The contract is the one ``SqlL3Backend`` keeps over Postgres and ``SqliteL3Backend`` over a file. BigQuery has no
emulator that runs its transactions, so these tests run against the service itself and only where a credential is:

- ``THREETEARS_TEST_BIGQUERY_DATASET`` names the dataset, ``<project>.<dataset>``. The credential is Google's
  application default (``GOOGLE_APPLICATION_CREDENTIALS``, or ``gcloud auth application-default login``); it needs
  to run jobs in the project and to create, write and delete tables in the dataset. Without the variable every
  test skips, saying so.
- the tests create the contract's ``l3c_*`` tables (and each one's lock table) in that dataset and delete them when
  the module ends. Use a dataset kept for this: one run at a time, and nothing else named ``l3c_*`` in it.
- every statement is a BigQuery job of one to six seconds, so the module takes tens of minutes.

Run locally, from the repo root::

    THREETEARS_TEST_BIGQUERY_DATASET=<project>.<dataset> ./scripts/test-integration.sh --here -k bigquery
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Iterator

import pytest
from google.cloud import bigquery

from packages.core.tests.l3_contract import CONTRACT_SCHEMAS, CollectionOverStoreContract, SqlStoreContract
from threetears.core.backends import BigQueryL3Backend, l3_store

pytestmark = [pytest.mark.integration, pytest.mark.live, pytest.mark.secrets]

_DATASET_VARIABLE = "THREETEARS_TEST_BIGQUERY_DATASET"


def _dataset() -> tuple[str, str]:
    """the project and dataset the tests run in, or a skip saying what names them."""
    named = os.environ.get(_DATASET_VARIABLE, "")
    project, _, dataset = named.partition(".")
    if not project or not dataset:
        pytest.skip(f"{_DATASET_VARIABLE} is not set to <project>.<dataset>: the BigQuery store's live tests need one")
    return project, dataset


@pytest.fixture(scope="module", autouse=True)
def contract_tables_removed() -> Iterator[None]:
    """delete the contract's tables, and their lock tables, once the module's tests have run."""
    yield
    project, dataset = _dataset()
    client = bigquery.Client(project=project)
    try:
        for schema in CONTRACT_SCHEMAS:
            for name in (schema.name, f"{schema.name}__tt3_lock"):
                client.delete_table(f"{project}.{dataset}.{name}", not_found_ok=True)
    finally:
        client.close()  # type: ignore[no-untyped-call]


@pytest.fixture
async def store() -> AsyncIterator[BigQueryL3Backend]:
    """an open store over the dataset, holding the contract's tables, each emptied."""
    project, dataset = _dataset()
    # the configuration's one setting, as a deployment names its L3
    async with l3_store(f"bigquery://{project}/{dataset}") as opened:
        assert isinstance(opened, BigQueryL3Backend)
        for schema in CONTRACT_SCHEMAS:
            opened.register_schema(schema.name, schema)
        await asyncio.gather(*(opened.truncate(schema.name) for schema in CONTRACT_SCHEMAS))
        yield opened


class TestTheBigQueryStoreKeepsTheL3Contract(SqlStoreContract):
    """the schema tier, on BigQuery: the same statements, the same answers, the same exceptions."""


class TestCollectionsOverTheBigQueryStore(CollectionOverStoreContract):
    """a collection over this store, with no L2 and with L2."""
