"""shared test setup for the 3tears-search package test suite.

shared helpers (``search_instances``, the payload modules) are imported by
their repo-root name -- ``from packages.search.tests.search_instances import``.
a bare ``from tests.x import`` cannot work: several workspace packages own a
``tests`` package, and whichever one a run imported first would shadow this
one; putting this directory on ``sys.path`` instead leaks its module names
into every other suite in the same process.
"""

from __future__ import annotations

from importlib import import_module

import pytest

from threetears.search.page_read import TRAFILATURA_INSTALLED


@pytest.fixture(scope="session", autouse=True)
def _page_reader_warmed() -> None:
    """trafilatura's one-time start (justext's stoplists of every language, made once a process) made here, in a sync
    fixture, never in the loop turn of whichever test first reads a page with no workers (``extract`` without a pool
    reads on the caller's thread, :mod:`threetears.search.page_read`). Why: that start, not the test's read, held the
    loop 0.88 s in ``test_a_page_that_yields_no_text_is_recorded_as_failed[nothing-extractable]`` on brooks-14th-mbp at
    a load of 75 on 18 CPUs, past the loop gate (2026-12-16); a read after it costs 0.3 ms here, the start 64 ms."""
    if TRAFILATURA_INSTALLED:
        # trafilatura itself, never page_read's job, which a test calls only as the pool does
        # (tests/enforcement/test_pool_jobs_called_as_the_pool.py). The latest day a date is looked for is given: with
        # none, trafilatura reads today's date, which testament counts against every test that shares this fixture
        import_module("trafilatura").extract(
            "<html><body></body></html>",
            date_extraction_params={"original_date": True, "extensive_search": False, "max_date": "2026-01-01"},
        )
