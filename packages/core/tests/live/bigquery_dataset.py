"""the BigQuery dataset one run of the store's live tests works in.

A run works in one of two places, by what it is given:

- **a dataset of its own** (the default). The run makes ``tt3_l3_run_<run>`` in the project and deletes it with
  everything in it when the run ends, so two runs in one project share no table and neither can break the other. A
  run that died leaves its dataset behind: every table in it expires a day after it was made, and the next run
  deletes any dataset of this family more than a day old. The credential needs to run jobs and to create and delete
  datasets in the project (``bigquery.datasets.create``, ``bigquery.datasets.delete``).
- **a dataset it is named**, for a credential that may not make one. The run makes and deletes only tables, in the
  dataset named. The store's own tests name their tables by the run (:func:`table_prefix`), so they share nothing
  with another run. The contract suite names its own tables, the same for every run, so only one run of the
  contract may use a named dataset at a time. The credential needs to run jobs in the project and to create, write
  and delete tables in the dataset.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Collection
from datetime import UTC, datetime, timedelta

from google.cloud import bigquery

__all__ = ["remove_run_datasets", "remove_run_tables", "run_dataset", "store_url", "table_prefix"]

#: what every dataset these tests make is named by
_DATASET_FAMILY = "tt3_l3_run_"

#: what every table the store's own tests make is named by
_TABLE_FAMILY = "l3s_"

#: what a table's lock table is named by, after the table
_LOCK_SUFFIX = "__tt3_lock"

#: this run, in the names of what it makes
_RUN = uuid.uuid7().hex[-12:]

#: how long a table lives in a run's own dataset, and how old a dataset or a table of these families is before a run
#: deletes it as one a dead run left
_LEFT_BEHIND = timedelta(days=1)

#: the dataset this run made for each project and location it was asked for
_MADE: dict[tuple[str, str | None], str] = {}
_MAKING = threading.Lock()


def _remove_left_behind(client: bigquery.Client, project: str) -> None:
    """delete the datasets of the family that a run made more than a day ago and never deleted.

    :param client: a client of the project
    :ptype client: bigquery.Client
    :param project: the project
    :ptype project: str
    :return: nothing
    :rtype: None
    """
    old = datetime.now(UTC) - _LEFT_BEHIND
    for listed in client.list_datasets(project):
        if not listed.dataset_id.startswith(_DATASET_FAMILY):
            continue
        made = client.get_dataset(listed.reference).created
        if made is not None and made < old:
            client.delete_dataset(listed.reference, delete_contents=True, not_found_ok=True)


def run_dataset(project: str, location: str | None = None, named: str | None = None) -> str:
    """the dataset this run works in: ``named`` when one is, else one made the first time it is asked for.

    :param project: the project the run's jobs are billed to and its dataset is in
    :ptype project: str
    :param location: where a dataset is made (``"US"``, ``"europe-west2"``); the client's default when ``None``
    :ptype location: str | None
    :param named: a dataset that exists, for a credential that may not make one; ``None`` to make one
    :ptype named: str | None
    :return: the dataset's name
    :rtype: str
    :raises google.api_core.exceptions.GoogleAPICallError: when the credential may not make a dataset in the project
    """
    if named is not None:
        return named
    with _MAKING:
        made = _MADE.get((project, location))
        if made is not None:
            return made
        name = f"{_DATASET_FAMILY}{_RUN}"
        client = bigquery.Client(project=project, location=location)
        try:
            _remove_left_behind(client, project)
            dataset = bigquery.Dataset(f"{project}.{name}")
            dataset.description = "a run of the 3tears BigQuery L3 live tests; deleted when the run ends"
            dataset.default_table_expiration_ms = int(_LEFT_BEHIND.total_seconds() * 1000)
            if location is not None:
                dataset.location = location
            client.create_dataset(dataset)
        finally:
            client.close()  # type: ignore[no-untyped-call]
        _MADE[(project, location)] = name
        return name


def store_url(project: str, location: str | None = None, named: str | None = None) -> str:
    """the L3 URL of the dataset this run works in, as a deployment names its store.

    :param project: the project
    :ptype project: str
    :param location: the dataset's location, or ``None``
    :ptype location: str | None
    :param named: a dataset that exists, or ``None`` for the run's own
    :ptype named: str | None
    :return: the URL
    :rtype: str
    """
    url = f"bigquery://{project}/{run_dataset(project, location, named)}"
    return url if location is None else f"{url}?location={location}"


def table_prefix(named: str | None = None) -> str:
    """what the store's own tests name their tables by.

    :param named: the dataset the run was named, or ``None`` when it makes its own
    :ptype named: str | None
    :return: the family's prefix in a dataset of the run's own; the family's and the run's in a named one, where
        another run's tables may stand beside these
    :rtype: str
    """
    return _TABLE_FAMILY if named is None else f"{_TABLE_FAMILY}{_RUN}_"


def remove_run_tables(
    project: str, location: str | None = None, named: str | None = None, tables: Collection[str] = ()
) -> None:
    """delete what this run made in a dataset it was named; a dataset of its own is deleted whole.

    Deletes the store's own tests' tables of this run, any of that family more than a day old (a dead run left
    them), and ``tables``, each with its lock table.

    :param project: the project
    :ptype project: str
    :param location: the dataset's location, or ``None``
    :ptype location: str | None
    :param named: the dataset the run was named; ``None`` does nothing
    :ptype named: str | None
    :param tables: tables to delete by name, with their lock tables (the contract's)
    :ptype tables: Collection[str]
    :return: nothing
    :rtype: None
    """
    if named is None:
        return
    own = table_prefix(named)
    old = datetime.now(UTC) - _LEFT_BEHIND
    client = bigquery.Client(project=project, location=location)
    try:
        for listed in client.list_tables(f"{project}.{named}"):
            left = listed.table_id.startswith(_TABLE_FAMILY) and listed.created is not None and listed.created < old
            if listed.table_id.startswith(own) or left:
                client.delete_table(listed.reference, not_found_ok=True)
        for table in tables:
            for name in (table, f"{table}{_LOCK_SUFFIX}"):
                client.delete_table(f"{project}.{named}.{name}", not_found_ok=True)
    finally:
        client.close()  # type: ignore[no-untyped-call]


def remove_run_datasets() -> None:
    """delete every dataset this run made, with what it holds.

    :return: nothing
    :rtype: None
    """
    with _MAKING:
        made = dict(_MADE)
        _MADE.clear()
    for (project, location), name in made.items():
        client = bigquery.Client(project=project, location=location)
        try:
            client.delete_dataset(f"{project}.{name}", delete_contents=True, not_found_ok=True)
        finally:
            client.close()  # type: ignore[no-untyped-call]
