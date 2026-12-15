"""One fixed instant for the evals suite's own tests, and a clock frozen at it.

A stored document built without its timestamp stamps the wall clock (``utc_now_iso``), and a test that read the
clock is a fact about one moment, which the test pool cannot cache. So a helper that builds a document its test never
reads the stamp of states :data:`FIXED_AT`, and a test whose code under test stamps the clock itself, and that asserts
nothing about time, runs under :func:`frozen_clock`. A test whose subject is "now" keeps the real clock.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib import import_module

from freezegun import freeze_time

#: The instant every fixed stamp and frozen clock in the suite reads. A datetime, not an ISO string: freezegun parses
#: a string with dateutil, and that parse reads the wall clock. Its microsecond is set so it is spelled as a clock
#: reading is, fractional seconds and all.
FIXED_INSTANT = datetime(2026, 7, 20, 0, 0, 0, 1, tzinfo=UTC)

#: :data:`FIXED_INSTANT` as a stored document's stamp.
FIXED_AT = FIXED_INSTANT.isoformat()


@contextmanager
def frozen_clock(*, step_seconds: float = 0.0) -> Iterator[None]:
    """The wall clock held at :data:`FIXED_INSTANT` while the block runs.

    The event loop keeps its own clock, so a timeout or a sleep still ends. Reading the frozen clock reads no clock.
    The freeze imports nothing: a lazy package lists in ``dir()`` only the names it holds, so its start reads none it
    serves lazily (``tests/enforcement/test_lazy_names_unlisted.py``). A name the block itself reads first from a lazy
    package is imported under the fakes, so a block that needs one imports it before the freeze.

    :param step_seconds: How far each read moves the clock on, for a test that orders documents by their stamps;
        ``0`` holds it still.
    :ptype step_seconds: float
    :return: Nothing; the clock is frozen until the block ends.
    :rtype: Iterator[None]
    """
    # The quick path reads describe_failure, and Model where a file names one, from the providers root, which serves
    # both lazily, as it builds each run: read here, on the real clock, a block's first run imports nothing under the
    # fakes (Model's module brings negotiation and testing with it).
    providers = import_module("threetears.evals.providers")
    providers.describe_failure, providers.Model
    with freeze_time(FIXED_INSTANT, real_asyncio=True, auto_tick_seconds=step_seconds):
        yield
