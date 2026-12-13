"""the BigQuery store keeps the L3 contract (``tests/l3_contract.py``), against a real BigQuery dataset.

The contract is the one ``SqlL3Backend`` keeps over Postgres and ``SqliteL3Backend`` over a file. BigQuery has no
emulator that runs its transactions, so these tests run against the service itself and only where a credential is:

- ``THREETEARS_TEST_BIGQUERY_PROJECT`` names the project (``THREETEARS_TEST_BIGQUERY_LOCATION`` a location other
  than the client's default). The credential is Google's application default
  (``GOOGLE_APPLICATION_CREDENTIALS``, or ``gcloud auth application-default login``). Without the variable every
  test skips, saying so.
- each run makes a dataset of its own and deletes it when the run ends (``bigquery_dataset``), so the contract's
  tables are this run's alone and two runs in one project never meet. The credential needs to run jobs and to
  create and delete datasets in the project.
- a credential that may not make a dataset names one in ``THREETEARS_TEST_BIGQUERY_DATASET``. The contract names
  its own tables (``l3c_*``), the same for every run, so only one run may use that dataset at a time; they are
  deleted when the module ends.
- every statement is a BigQuery job of one to six seconds, so the module takes tens of minutes.

Run locally, from the repo root::

    THREETEARS_TEST_BIGQUERY_PROJECT=<project> ./scripts/test-integration.sh --here -k bigquery
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Iterator

import pytest

from packages.core.tests.l3_contract import CONTRACT_SCHEMAS, CollectionOverStoreContract, SqlStoreContract
from packages.core.tests.live.bigquery_dataset import remove_run_tables, store_url
from threetears.core.backends import BigQueryL3Backend, l3_store

pytestmark = [pytest.mark.integration, pytest.mark.live, pytest.mark.secrets]

_PROJECT_VARIABLE = "THREETEARS_TEST_BIGQUERY_PROJECT"
_LOCATION_VARIABLE = "THREETEARS_TEST_BIGQUERY_LOCATION"
_DATASET_VARIABLE = "THREETEARS_TEST_BIGQUERY_DATASET"


def _named() -> tuple[str, str | None, str | None]:
    """the project the tests run in, its location and the dataset named for them, or a skip without a project."""
    project = os.environ.get(_PROJECT_VARIABLE, "")
    if not project:
        pytest.skip(f"{_PROJECT_VARIABLE} is not set: the BigQuery store's live tests need a project to run in")
    return project, os.environ.get(_LOCATION_VARIABLE) or None, os.environ.get(_DATASET_VARIABLE) or None


def _url() -> str:
    """the L3 URL of the dataset this run works in."""
    return store_url(*_named())


@pytest.fixture(scope="module", autouse=True)
def contract_tables_removed() -> Iterator[None]:
    """delete the contract's tables from a dataset the run was named; a dataset of its own is deleted whole."""
    yield
    if os.environ.get(_PROJECT_VARIABLE):
        remove_run_tables(*_named(), tables=[schema.name for schema in CONTRACT_SCHEMAS])


@pytest.fixture
async def store() -> AsyncIterator[BigQueryL3Backend]:
    """an open store over the run's dataset, holding the contract's tables, each emptied."""
    # the configuration's one setting, as a deployment names its L3
    async with l3_store(_url()) as opened:
        assert isinstance(opened, BigQueryL3Backend)
        for schema in CONTRACT_SCHEMAS:
            opened.register_schema(schema.name, schema)
        await asyncio.gather(*(opened.truncate(schema.name) for schema in CONTRACT_SCHEMAS))
        yield opened


class TestTheBigQueryStoreKeepsTheL3Contract(SqlStoreContract):
    """the schema tier, on BigQuery: the same statements, the same answers, the same exceptions."""


class TestCollectionsOverTheBigQueryStore(CollectionOverStoreContract):
    """a collection over this store, with no L2 and with L2."""
