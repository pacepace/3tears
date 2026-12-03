"""Extract's CPU work off the event loop, and a page read from one parse.

A page is hundreds of milliseconds of CPU on a small machine: decoding, the
text, the title and the date. Run on the caller's loop, a few concurrent
reads hold it long enough that their own timers fire late and the reads die
at their bound after the network has answered. A caller that passes page
workers gets that work off the loop; one that passes none gets it inline.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from typing import Any, NoReturn

import pytest

from threetears.core.process_workers import ProcessWorkers, require_plain
from threetears.interfaces.media import EXTRACTION_STATUS_COMPLETE
from threetears.search.contracts.candidate import Candidate, Locator
from threetears.search.extract import (
    EXTRACTION_NOTES_FACET,
    EXTRACTION_STATUS_FACET,
    PageWorkers,
    extract,
)
from threetears.search.testing import RecordedFetchTransport, RecordedPage

from packages.search.tests.search_instances import PROVENANCE

SITE = "https://journal.example.org"
ROBOTS = f"{SITE}/robots.txt"
ALLOW = RecordedPage(body=b"User-agent: *\nAllow: /\n", content_type="text/plain")

#: Paragraphs enough for trafilatura to call it an article; distinct, since it folds repeats into one.
PARAGRAPHS = b"".join(
    f"<p>Capybaras range across most of South America, favouring wetlands and slow rivers "
    f"(field note {n}).</p>".encode()
    for n in range(1, 31)
)

ARTICLE = (
    b"<html><head><title>Capybara habitats</title>"
    b'<meta property="article:published_time" content="2026-09-14T08:00:00Z"></head><body><article>'
    + PARAGRAPHS
    + b"</article></body></html>"
)

#: How long a held job waits for its release before giving up, so a broken test cannot hang the run.
HOLD_SECONDS = 10.0


def candidate(url: str) -> Candidate:
    return Candidate(identity=url, locators=(Locator(url=url, rel="canonical"),), provenance=PROVENANCE)


class HeldWorkers:
    """Page workers that run each job on a thread, only once the test releases it; counts the jobs they were given."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.submitted = 0
        self._threads = ThreadPoolExecutor(max_workers=1)

    async def run(self, job: Callable[..., Any], *args: Any) -> Any:
        self.submitted += 1

        def held() -> Any:
            if not self.release.wait(HOLD_SECONDS):
                raise TimeoutError("the test never released the held job")
            return job(*args)

        return await asyncio.get_running_loop().run_in_executor(self._threads, held)

    def shutdown(self) -> None:
        """Release what is held and let its thread go, so a cancelled read's job ends with the test."""
        self.release.set()
        self._threads.shutdown(wait=True)


class ThreadWorkers:
    """Page workers that run each job on a thread of this process."""

    async def run(self, job: Callable[..., Any], *args: Any) -> Any:
        return await asyncio.to_thread(job, *args)


class InitializedPoolWorkers:
    """Page workers over a process pool whose worker runs ``initializer`` first, holding jobs to plain data as a
    host's pool does (:class:`~threetears.core.process_workers.ProcessWorkers`, which takes no initializer)."""

    def __init__(self, initializer: Callable[[], None]) -> None:
        self.pool = ProcessPoolExecutor(max_workers=1, initializer=initializer)

    async def run(self, job: Callable[..., Any], *args: Any) -> Any:
        require_plain(args, what=f"the arguments of {job.__qualname__}")
        answer = await asyncio.get_running_loop().run_in_executor(self.pool, job, *args)
        require_plain(answer, what=f"the answer of {job.__qualname__}")
        return answer


@pytest.fixture
async def processes() -> AsyncIterator[ProcessWorkers]:
    workers = ProcessWorkers(workers=1, name="search test page reads")
    yield workers
    await workers.close()


@pytest.fixture
def held() -> Iterator[HeldWorkers]:
    workers = HeldWorkers()
    yield workers
    workers.shutdown()


async def until_submitted(workers: HeldWorkers) -> None:
    """Yield to the loop until the job reaches the workers, within the hold bound."""
    async with asyncio.timeout(HOLD_SECONDS):
        while workers.submitted == 0:
            await asyncio.sleep(0.01)


# --- the workers ------------------------------------------------------------


async def test_a_page_read_in_a_process_pool_matches_the_page_read_inline(processes: ProcessWorkers) -> None:
    """The work crosses a process boundary as plain data both ways, and nothing is lost."""
    page = f"{SITE}/article/42"
    inline = await extract(
        candidate(page), transport=RecordedFetchTransport({ROBOTS: ALLOW, page: RecordedPage(body=ARTICLE)})
    )

    pooled = await extract(
        candidate(page),
        transport=RecordedFetchTransport({ROBOTS: ALLOW, page: RecordedPage(body=ARTICLE)}),
        workers=processes,
    )

    assert pooled.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_COMPLETE
    assert pooled.content is not None and inline.content is not None
    assert pooled.content.text == inline.content.text and "South America" in pooled.content.text
    assert pooled.title == inline.title == "Capybara habitats"
    assert pooled.published_at == inline.published_at
    assert pooled.published_at is not None and pooled.published_at.date().isoformat() == "2026-09-14"
    assert pooled.facets == inline.facets


async def test_a_thin_page_s_frame_is_found_and_read_in_a_process_pool(processes: ProcessWorkers) -> None:
    """The frame scan and the frame's own read go through the same workers."""
    page, frame = f"{SITE}/article/42", f"{SITE}/viewer/42.html"
    menu = (
        b"<html><head><title>Journal</title></head><body><nav><a href='/'>Home</a> <a href='/about'>About</a>"
        b"</nav><iframe src='/viewer/42.html'></iframe></body></html>"
    )
    transport = RecordedFetchTransport(
        {ROBOTS: ALLOW, page: RecordedPage(body=menu), frame: RecordedPage(body=ARTICLE)}
    )

    result = await extract(candidate(page), transport=transport, thin_page_chars=1000, workers=processes)

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_COMPLETE
    assert result.content is not None and "South America" in result.content.text
    notes = result.facets[EXTRACTION_NOTES_FACET]
    assert isinstance(notes, list) and any("held only its menu" in str(note) for note in notes)


async def test_the_loop_is_free_while_a_page_is_parsed(held: HeldWorkers) -> None:
    """While the job is held in the workers, other work on the loop runs: here, this test itself."""
    page = f"{SITE}/article/42"
    transport = RecordedFetchTransport({ROBOTS: ALLOW, page: RecordedPage(body=ARTICLE)})
    reading = asyncio.create_task(extract(candidate(page), transport=transport, workers=held))

    await until_submitted(held)
    assert not reading.done(), "the read finished before its job was released"
    held.release.set()
    result = await reading

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_COMPLETE
    assert result.title == "Capybara habitats"


async def test_a_read_cancelled_while_its_page_is_parsed_is_cancelled_and_nothing_stands_in(
    held: HeldWorkers,
) -> None:
    """A bound that fires mid-parse cancels the read: no half-read candidate comes back in its place."""
    page = f"{SITE}/article/42"
    transport = RecordedFetchTransport({ROBOTS: ALLOW, page: RecordedPage(body=ARTICLE)})
    reading = asyncio.create_task(extract(candidate(page), transport=transport, workers=held))
    await until_submitted(held)

    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading
    assert reading.cancelled()


# --- the date ---------------------------------------------------------------


async def test_a_page_with_no_stated_date_is_dated_by_its_address() -> None:
    """The day in a dated article's address is read; a citation's date in the body is not taken for it."""
    page = f"{SITE}/2020/03/25/obituary/"
    body = (
        b"<html><head><title>Obituary</title></head><body><article>"
        + PARAGRAPHS
        + b"<p>Interview with the drummer, Chain DLK, May 29, 2005.</p></article></body></html>"
    )
    transport = RecordedFetchTransport({ROBOTS: ALLOW, page: RecordedPage(body=body)})

    result = await extract(candidate(page), transport=transport)

    assert result.published_at is not None and result.published_at.date().isoformat() == "2020-03-25"


async def test_a_date_found_only_in_running_text_is_not_taken_for_the_page_s() -> None:
    """A page that states no date of its own has none; a date it mentions in passing is not its date."""
    page = f"{SITE}/members/atkins.html"
    body = (
        b"<html><head><title>Members</title></head><body><article>"
        + PARAGRAPHS
        + b"<p>Interview with the drummer, Chain DLK, May 29, 2005.</p></article></body></html>"
    )
    transport = RecordedFetchTransport({ROBOTS: ALLOW, page: RecordedPage(body=body)})

    result = await extract(candidate(page), transport=transport)

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_COMPLETE
    assert result.published_at is None


# --- what a page's read absorbs ----------------------------------------------

#: Extract records under its own modules' loggers: ``threetears.search.extract``, ``threetears.search.page_read``.
LOGGER = "threetears.search"


class PickyError(Exception):
    """An exception whose class does not survive pickling: its constructor needs a keyword ``args`` lacks."""

    def __init__(self, message: str, *, detail: str) -> None:
        super().__init__(message)
        self.detail = detail


def break_the_title_read_with_a_runtime_error() -> None:
    """A worker initializer: the page's title and date read raises, in the worker only."""
    import trafilatura.metadata

    def broken(tree: object) -> NoReturn:
        raise RuntimeError("the meta-tag reader broke")

    trafilatura.metadata.examine_meta = broken


def break_the_title_read_with_an_unpicklable_error() -> None:
    """A worker initializer: the read raises an exception that would not survive pickling; it crosses as text."""
    import trafilatura.metadata

    def broken(tree: object) -> NoReturn:
        raise PickyError("the meta-tag reader broke", detail="unpicklable")

    trafilatura.metadata.examine_meta = broken


def break_the_title_read_with_an_attribute_error() -> None:
    """A worker initializer: the read raises a built-in programming error, in the worker only."""
    import trafilatura.metadata

    def broken(tree: object) -> NoReturn:
        raise AttributeError("the meta-tag reader broke")

    trafilatura.metadata.examine_meta = broken


def break_the_json_ld_and_then_the_date_read() -> None:
    """A worker initializer: the JSON-LD read raises, and then the date read raises too, in the worker only."""
    import htmldate
    import trafilatura.metadata

    def broken_json(tree: object, metadata: object) -> NoReturn:
        raise RuntimeError("the JSON-LD reader broke")

    def broken_date(*args: object, **kwargs: object) -> NoReturn:
        raise RuntimeError("the date reader broke")

    trafilatura.metadata.extract_meta_json = broken_json
    htmldate.find_date = broken_date


def contained_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The records ``contain()`` wrote, in this process, from Extract's modules."""
    return [
        record
        for record in caplog.records
        if record.name.startswith(f"{LOGGER}.") and "contained_site" in (getattr(record, "extra_data", None) or {})
    ]


@pytest.mark.parametrize(
    ("initializer", "exc_type", "raised"),
    [
        pytest.param(break_the_title_read_with_a_runtime_error, "RuntimeError", "RuntimeError", id="picklable"),
        pytest.param(break_the_title_read_with_an_unpicklable_error, "RuntimeError", "PickyError", id="unpicklable"),
    ],
)
async def test_a_failure_absorbed_in_a_worker_process_is_recorded_in_the_caller_s(
    caplog: pytest.LogCaptureFixture, initializer: Callable[[], None], exc_type: str, raised: str
) -> None:
    """A worker's own log and counters are not the host's: the host records what the worker absorbed."""
    page = f"{SITE}/article/42"
    transport = RecordedFetchTransport({ROBOTS: ALLOW, page: RecordedPage(body=ARTICLE)})
    pooled = InitializedPoolWorkers(initializer)
    workers: PageWorkers = pooled
    try:
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            result = await extract(candidate(page), transport=transport, workers=workers)
    finally:
        pooled.pool.shutdown(wait=True)

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_COMPLETE
    assert result.content is not None and "South America" in result.content.text
    assert result.title is None and result.published_at is None
    assert result.facets[EXTRACTION_NOTES_FACET] == [
        f"The page's own title and date could not be read ({raised}); it was read without them."
    ]
    [record] = contained_records(caplog)
    assert record.getMessage() == "a page's metadata could not be read; the page is read without it"
    extra = record.extra_data  # type: ignore[attr-defined]
    assert extra["exc_type"] == exc_type
    assert extra["stage_pid"] != os.getpid()
    assert raised in extra["stage_traceback"] and "the meta-tag reader broke" in extra["stage_traceback"]


@pytest.mark.expect_contained(AttributeError, why="a worker's built-in failure is recorded in the host as itself")
async def test_a_built_in_failure_absorbed_in_a_worker_is_recorded_in_the_caller_s_as_its_own_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The host's record counts a worker's AttributeError as an AttributeError, so a programming error reads as one."""
    page = f"{SITE}/article/42"
    transport = RecordedFetchTransport({ROBOTS: ALLOW, page: RecordedPage(body=ARTICLE)})
    pooled = InitializedPoolWorkers(break_the_title_read_with_an_attribute_error)
    try:
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            result = await extract(candidate(page), transport=transport, workers=pooled)
    finally:
        pooled.pool.shutdown(wait=True)

    assert result.facets[EXTRACTION_NOTES_FACET] == [
        "The page's own title and date could not be read (AttributeError); it was read without them."
    ]
    [record] = contained_records(caplog)
    assert record.extra_data["exc_type"] == "AttributeError"  # type: ignore[attr-defined]
    assert record.exc_info is not None and isinstance(record.exc_info[1], AttributeError)
    assert str(record.exc_info[1]) == "the meta-tag reader broke"


async def test_every_failure_a_worker_absorbed_reading_one_page_is_recorded_in_the_caller_s(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A JSON-LD failure the read survived is not lost when the date read then fails the title and date as a whole."""
    page = f"{SITE}/article/42"
    transport = RecordedFetchTransport({ROBOTS: ALLOW, page: RecordedPage(body=ARTICLE)})
    pooled = InitializedPoolWorkers(break_the_json_ld_and_then_the_date_read)
    try:
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            result = await extract(candidate(page), transport=transport, workers=pooled)
    finally:
        pooled.pool.shutdown(wait=True)

    assert result.content is not None and "South America" in result.content.text
    assert result.title is None and result.published_at is None
    records = contained_records(caplog)
    assert [record.getMessage() for record in records] == [
        "a page's JSON-LD could not be read; its title is read from its other markup",
        "a page's metadata could not be read; the page is read without it",
    ]
    traces = [record.extra_data["stage_traceback"] for record in records]  # type: ignore[attr-defined]
    assert "the JSON-LD reader broke" in traces[0] and "the date reader broke" in traces[1]
    assert all(record.extra_data["stage_host"] for record in records)  # type: ignore[attr-defined]


async def test_a_failure_absorbed_on_a_thread_is_recorded_once(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thread shares the caller's process, so the stage's own record is the host's, and is not repeated."""
    import trafilatura.metadata

    def broken(tree: object) -> None:
        raise RuntimeError("the meta-tag reader broke")

    monkeypatch.setattr(trafilatura.metadata, "examine_meta", broken)
    page = f"{SITE}/article/42"
    transport = RecordedFetchTransport({ROBOTS: ALLOW, page: RecordedPage(body=ARTICLE)})
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        result = await extract(candidate(page), transport=transport, workers=ThreadWorkers())

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_COMPLETE
    assert len(contained_records(caplog)) == 1


async def test_a_page_whose_json_ld_cannot_be_read_keeps_its_text_title_and_date(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """JSON-LD is the part of a page's metadata that breaks; the title comes from its other markup instead."""
    import trafilatura.metadata

    def broken(tree: object, metadata: object) -> None:
        raise RuntimeError("the JSON-LD reader broke")

    monkeypatch.setattr(trafilatura.metadata, "extract_meta_json", broken)
    page = f"{SITE}/article/42"
    transport = RecordedFetchTransport({ROBOTS: ALLOW, page: RecordedPage(body=ARTICLE)})
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        result = await extract(candidate(page), transport=transport)

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_COMPLETE
    assert result.content is not None and "South America" in result.content.text
    assert result.title == "Capybara habitats"
    assert result.published_at is not None and result.published_at.date().isoformat() == "2026-09-14"
    assert EXTRACTION_NOTES_FACET not in result.facets
    [record] = contained_records(caplog)
    assert record.getMessage() == "a page's JSON-LD could not be read; its title is read from its other markup"
