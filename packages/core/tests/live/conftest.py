"""the BigQuery store's live tests: the run's dataset is deleted when the run ends."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from packages.core.tests.live.bigquery_dataset import remove_run_datasets


@pytest.fixture(scope="session", autouse=True)
def run_datasets_removed() -> Iterator[None]:
    """delete the dataset this run made (``bigquery_dataset.run_dataset``), with every table in it."""
    yield
    remove_run_datasets()
