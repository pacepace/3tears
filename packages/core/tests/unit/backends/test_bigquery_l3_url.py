"""a ``bigquery://`` URL names a BigQuery L3: which dataset it opens, with what, and what it refuses."""

from __future__ import annotations

import threading
from typing import Any

import pytest

from threetears.core.backends.bigquery.store import BigQueryL3Backend
from threetears.core.backends.l3_url import l3_store


class _Client:
    """the part of ``bigquery.Client`` a store that sends no job touches."""

    def __init__(self) -> None:
        self.project = "proj"
        self.location = "US"
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _Connected:
    """what ``BigQueryL3Backend.connect`` was asked, and the client it was given."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.client = _Client()
        self.thread: int | None = None


@pytest.fixture
def connected(monkeypatch: pytest.MonkeyPatch) -> _Connected:
    """``connect`` answered without credentials or the network."""
    seen = _Connected()

    def connect(project: str, dataset: str, *, location: str | None = None, **options: Any) -> BigQueryL3Backend:
        seen.calls.append({"project": project, "dataset": dataset, "location": location, **options})
        seen.thread = threading.get_ident()
        return BigQueryL3Backend(seen.client, f"{project}.{dataset}", owns_client=True, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(BigQueryL3Backend, "connect", connect)
    return seen


async def test_the_url_names_the_project_and_the_dataset(connected: _Connected) -> None:
    async with l3_store("bigquery://my-project/app_data") as store:
        assert isinstance(store, BigQueryL3Backend)
        assert store.dataset == "my-project.app_data"
        assert store.is_open
    assert connected.calls == [{"project": "my-project", "dataset": "app_data", "location": None}]


async def test_the_store_is_closed_with_its_client_when_the_block_ends(connected: _Connected) -> None:
    async with l3_store("bigquery://my-project/app_data") as store:
        assert not connected.client.closed
    assert not store.is_open
    assert connected.client.closed


async def test_the_url_may_name_the_dataset_s_location(connected: _Connected) -> None:
    async with l3_store("bigquery://my-project/app_data?location=europe-west2"):
        pass
    assert connected.calls[0]["location"] == "europe-west2"


async def test_the_store_s_own_options_are_passed_on(connected: _Connected) -> None:
    async with l3_store("bigquery://my-project/app_data", write_wait=5.0, transaction_limit=30.0):
        pass
    assert connected.calls[0]["write_wait"] == 5.0
    assert connected.calls[0]["transaction_limit"] == 30.0


async def test_the_client_is_made_off_the_event_loop(connected: _Connected) -> None:
    async with l3_store("bigquery://my-project/app_data"):
        pass
    # finding credentials reads files and may ask the network
    assert connected.thread != threading.get_ident()


async def test_a_pool_s_options_are_refused(connected: _Connected) -> None:
    with pytest.raises(ValueError, match=r"has no pool; options \['min_size'\] do not apply"):
        async with l3_store("bigquery://my-project/app_data", min_size=2):
            pass
    assert connected.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "bigquery://my-project",
        "bigquery://my-project/",
        "bigquery:///app_data",
        "bigquery://my-project/app_data/table",
        "bigquery://my-project/app_data?credentials=key.json",
        "bigquery://my-project/app_data?location",
    ],
)
async def test_a_url_that_names_no_one_dataset_is_refused(connected: _Connected, url: str) -> None:
    with pytest.raises(ValueError, match="bigquery://<project>/<dataset>"):
        async with l3_store(url):
            pass
    assert connected.calls == []


async def test_an_unknown_scheme_names_bigquery_among_the_urls_it_takes() -> None:
    with pytest.raises(ValueError, match="bigquery://<project>/<dataset>"):
        async with l3_store("mysql://host/db"):
            pass
