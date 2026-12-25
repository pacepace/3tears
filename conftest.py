"""Top-level conftest for the 3tears workspace.

pytest 8+ requires ``pytest_plugins`` declarations to live in the
top-level conftest at the rootdir. cross-package + per-package runs
both resolve their rootdir to the workspace root (the parent
``pyproject.toml`` at this directory), so this file is the canonical
home for plugin registration.

re-exports the testcontainer + nats fixtures from
:mod:`threetears.core.testing.fixtures` (test-harness-task-01) so
every package's integration suite picks them up without redeclaring
``pytest_plugins`` in a nested conftest.

also installs a warnings filter for the upstream
``LangChainPendingDeprecationWarning`` raised by
``langgraph.checkpoint.serde.jsonplus``'s module-level
``LC_REVIVER = Reviver()``: that ``Reviver`` is constructed without
``allowed_objects`` because the module is library code we do not own,
and the warning is fired at import time -- before the
``[tool.pytest.ini_options].filterwarnings`` setting is applied. our
own ``threetears.langgraph.serde.UUIDSafeSerializer`` constructs a
``JsonPlusSerializer()`` (no ``Reviver`` kwargs are exposed on that
surface), so there is nothing for us to fix at the call site; revisit
when langchain-core flips the default in a future release.
"""

from __future__ import annotations

import importlib
import os
import sys
import warnings
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from hypothesis import HealthCheck, is_hypothesis_test, settings

# No test reaches the Hugging Face Hub. ``huggingface_hub`` (loaded through ``voyageai`` and ``tokenizers``) fetches
# its agent-harness registry from huggingface.co the first time ``huggingface_hub.cli`` is imported, unless a copy
# under a day old is cached in HF_HOME. Nothing here imports that module, but freezegun's ``start()`` reads every
# attribute of every loaded module, and reading the package's lazy ``cli`` attribute imports it. So a test that froze
# the clock behind the offline guard (``packages/evals/tests/offline_support.py``) failed on a connect to huggingface.co
# whenever its process was the first to walk that package on a runner whose cache had aged past a day. The package
# reads this variable once, at its own import, so it is set here, before anything below can import it; it is set
# outright rather than defaulted, since no test downloads from the Hub.
os.environ["HF_HUB_OFFLINE"] = "1"

# The process may open 65,536 files, or the hard limit when lower (a night's part files, which a query worker maps at once, past
# a pool runner's soft limit of 1,024), raised here, once, as the session starts: every worker is forked by a fork
# server started once a process, and keeps the limit the process had when the server started, so a raise inside a
# test came too late whenever an earlier test of the process had started it (threetears.core.testing.open_files).
from threetears.core.testing.open_files import raise_open_files  # noqa: E402

raise_open_files()

# Importing langchain_core re-enables LangChain's own deprecation warnings: its
# ``__init__`` calls ``surface_langchain_deprecation_warnings()``, which prepends a
# ``default``-action filter for its ``LangChainPendingDeprecationWarning`` and
# ``LangChainDeprecationWarning``. A filter installed BEFORE that import sits behind those
# and loses. So langchain_core is imported first, through its public package, and the
# ignores below are prepended after it, in front of its own. They match the stdlib bases
# the LangChain classes derive from (a filter's category matches subclasses), narrowed by
# the one message, so nothing here binds to ``langchain_core._api``, which is private.
import langchain_core  # noqa: E402, F401

warnings.filterwarnings(
    "ignore",
    message=r"The default value of .allowed_objects. will change in a future version",
    category=PendingDeprecationWarning,
)
warnings.filterwarnings(
    "ignore",
    message=r"The default value of .allowed_objects. will change in a future version",
    category=DeprecationWarning,
)

# Hypothesis bounds two things by wall clock: each example's run (``deadline``, 200 ms) and the time it takes to
# draw inputs (the ``too_slow`` health check). On the testament pool a test shares its runner with other batches, so
# both become bounds on the runner's load rather than the code: a property test failed "Input generation is slow"
# beside other work while its property held (#1278). Neither says anything about the behaviour under test, so the
# workspace's profile turns both off; every property and example a test states still runs.
#
# It also keeps no example database (``database=None``): Hypothesis would otherwise save the examples a run found under
# ``.hypothesis/`` and replay them in later runs, so a test's result would hang on what earlier runs left behind. A
# failing example worth keeping is pinned on its test with ``@example``, where review sees it.
# tests/test_hypothesis_profile.py holds every Hypothesis test to it.
settings.register_profile("workspace", deadline=None, suppress_health_check=[HealthCheck.too_slow], database=None)
settings.load_profile("workspace")

# ``tests.contain_tripwire`` fails a test whose code under test contained a programming error
# (see its docstring); ``tests.clock_isolation`` keeps a freeze from importing under the fake
# clock and fails a test that leaves the clock frozen; ``tests.log_isolation`` puts back the log levels a test's
# ``configure_logging`` set and takes off the root handler it added, only those; ``tests.require_services`` fails an integration
# test that skips at runtime under THREETEARS_REQUIRE_SERVICES=1 (the pool's integration suite);
# ``tests.timing_suite`` fails a test that times against the host's quiet without the ``loop_timing``
# marker that runs it apart; ``threetears.core.testing.loop_stall`` fails a test whose event loop ran one turn past its
# limit, naming what held it; ``pytester`` lets their own tests run a session with them installed.
pytest_plugins = [
    "threetears.core.testing.fixtures",
    "threetears.core.testing.loop_stall",
    "tests.contain_tripwire",
    "tests.clock_isolation",
    "tests.log_isolation",
    "tests.require_services",
    "tests.timing_suite",
    "threetears.core.testing.declaration_isolation",
    "pytester",
]

# What the session's start pays once (pytest_collection_finish, below), each imported only where installed: the
# workspace installs them all, a narrower environment skips what it lacks
import freezegun  # noqa: E402

try:
    import duckdb
except ImportError:  # NOSILENT: an extra this environment lacks; its first connect is then no test's to pay
    duckdb = None  # type: ignore[assignment]
try:
    import pyarrow
    import pyarrow.compute
except ImportError:  # NOSILENT: an extra this environment lacks; its first kernel call is then no test's to pay
    pyarrow = None  # type: ignore[assignment]
try:
    import PIL.Image
except ImportError:  # NOSILENT: Pillow absent; its plugin registry is then no test's to fill
    PIL = None  # type: ignore[assignment]


#: a page with a title, a heading and a short paragraph: enough for trafilatura's first read to take both of its paths
#: (its extractor, and the baseline it falls back to on a short article), so neither is first paid in a test's loop
_FIRST_PAGE = (
    "<html><head><title>Example Domain</title></head><body><div><h1>Example Domain</h1>"
    "<p>This domain is for use in illustrative examples in documents.</p></div></body></html>"
)


#: what a loaded library imports only at its first use, by that library: the HTTP clients' transports at the first client
#: made, and the server's protocols at its first start
_IMPORTED_AT_FIRST_USE: dict[str, tuple[str, ...]] = {
    "httpx": ("httpcore",),
    "httpx2": ("httpcore2",),
    "uvicorn": ("uvicorn.protocols.http.auto", "uvicorn.protocols.websockets.auto", "uvicorn.lifespan.on"),
}


def _import_what_first_use_would() -> None:
    """import what each loaded library of :data:`_IMPORTED_AT_FIRST_USE` would import at its first use."""
    for library, modules in _IMPORTED_AT_FIRST_USE.items():
        if library in sys.modules:
            for module in modules:
                importlib.import_module(module)


def pytest_collection_finish(session: pytest.Session) -> None:
    """pay the process's one-time costs before its first test, so no test's loop turn or time bound carries them.

    A cost paid once a process lands on whichever test reaches it first: in its event loop's turn (the loop-stall guard,
    ``threetears.core.testing.loop_stall``, fails a turn past 250 ms of CPU), inside a time bound, or not at all when an
    earlier test happened to pay it. Which test that is depends on the batch a runner was handed, so the same test was
    red on one runner and green on another. Paid here, after every test module is imported and before any test runs,
    in order:

    - one ``freeze_time`` start and stop: freezegun's first start reads every attribute of every loaded module and
      caches what it found a module, and a later start reads only modules new since. The first start measured ~115 ms on
      a laptop and stalled a pool runner's loop 1.9 s (2026-11-26); a later one, ~14 ms. It reads only what ``dir()``
      lists, and a workspace package serving names lazily lists only the names it holds, so the walk imports nothing
      and runs no workspace code: code run here, outside any test, is in the closure testament keys every test of the
      process on, with every module it imports (``tests/enforcement/test_lazy_names_unlisted.py``);
    - ``PIL.Image.init()``: Pillow imports every image plugin on the first open or save that needs one, ~29 ms
      (2026-11-26; 17 ms on a laptop's second run, 575 ms cold off disk);
    - one in-memory DuckDB connection: its first open, ~5 ms, ~1 ms over a later one (2026-11-26, a laptop);
    - one pyarrow compute call: its kernel registry, 0.1-0.4 ms the first call, nothing after (2026-11-26, a laptop);
    - one ``trafilatura.extract`` of a small page, in a process that imported trafilatura (a search or agent-tools
      test module did): its first read loads justext's stoplists and lxml's text path, 0.334 s on a pool runner
      (2026-11-26) and 1.07 s in a devcontainer whose venv is on the host's bind mount (2026-12-11), past the
      guard's limit for whichever test read a page first. A process that never imported it pays nothing.
    - what the loaded HTTP client and server libraries import at first use (:func:`_import_what_first_use_would`): ~40
      modules for the first ``httpx2.AsyncClient``, as many for uvicorn's first start, ~35 ms each on a laptop. The
      client's held an mcp test's loop 0.37 s on a pool runner at load 124 of 18 CPUs (2026-12-17).

    Nothing is paid on a collect-only run, which runs no test.

    :param session: the session, its tests collected
    :ptype session: pytest.Session
    :return: nothing
    :rtype: None
    """
    if session.config.option.collectonly:
        return
    _import_what_first_use_would()
    # a datetime, not a string: freezegun parses a string by reading the clock, which testament counts against every
    # test of the process as a clock read in a hook
    freezer = freezegun.freeze_time(datetime(2026, 1, 1, tzinfo=UTC))
    freezer.start()
    freezer.stop()
    if PIL is not None:
        PIL.Image.init()
    if duckdb is not None:
        duckdb.connect(":memory:").close()
    if pyarrow is not None:
        pyarrow.compute.sum(pyarrow.array([1]))
    trafilatura = sys.modules.get("trafilatura")
    if trafilatura is not None:
        trafilatura.extract(_FIRST_PAGE)


@pytest.fixture(autouse=True)
def _bind_test_subject_namespace(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """bind a subject namespace for every test, isolated from its neighbours.

    the production subject namespace has no default and must be configured
    explicitly (see :func:`threetears.nats.get_default_namespace`). tests get a
    convenience value here so subject-building code paths resolve without each
    test wiring it up. it is provided via the environment variable so it is
    visible across every event-loop task and thread.

    :func:`threetears.nats.set_default_namespace` now writes a process-wide
    module global (it used to write a ContextVar that did not propagate into the
    sibling tasks pytest-asyncio and uvicorn spawn -- the same defect that broke
    the hub's chat path in production). that global takes precedence over the env
    var and does NOT reset itself between tests, so a test (or a NatsClient it
    connects) that sets it would otherwise shadow this env value for every later
    test. clear it before and after each test so isolation holds. tests that
    assert the unconfigured behavior clear the env var + call
    :func:`threetears.nats.testing.reset_default_namespace` locally within the test body.
    """
    from threetears.nats.testing import reset_default_namespace

    reset_default_namespace()
    monkeypatch.setenv("THREETEARS_NATS_SUBJECT_NAMESPACE", "aibots")
    yield
    reset_default_namespace()


def _package_of(nodeid: str) -> str:
    """the workspace package a test belongs to, from its rootdir-relative node id.

    ``packages/core/tests/...`` is ``packages/core``, ``packages/agent/memory/tests/...`` is
    ``packages/agent/memory``, and the repo-level ``tests/...`` is ``tests``.

    :param nodeid: the test's node id
    :ptype nodeid: str
    :return: the package's directory, relative to the repo root
    :rtype: str
    """
    parts = nodeid.split("::", 1)[0].split("/")
    if parts[0] == "packages" and len(parts) > 2:
        return "/".join(parts[:3] if parts[1] == "agent" else parts[:2])
    return parts[0]


#: the longest test id the suite accepts (the longest in it today is about 650)
_MAX_TEST_ID_LENGTH = 1024

#: why no Hypothesis test's result is reused (testament's ``uncacheable`` mark; measured on the pool, 2026-12-03)
_HYPOTHESIS_UNCACHEABLE = (
    "Hypothesis reads the wall clock on every @given run (StateForActualGivenExecution's start timestamp, "
    "unconditional in 6.168), seeds random per example and reads its cache of the source's constants; no setting "
    "turns these off"
)


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """put every test of one package on one xdist worker, in its usual order, and declare every Hypothesis test
    uncacheable. A run naming YugabyteDB is the exception: there no test gets its package's group, and
    ``tests.require_services`` groups the tests that share a migrated schema instead.

    under ``--dist loadgroup`` a package's tests run in one process exactly as they do serially, so
    a test meets no neighbour from its own package it would not meet in a serial run, and two tests
    of one package never hold a shared resource at once. packages share nothing at runtime, so
    splitting the suite at that boundary is the conservative cut. it is also faster than spreading
    single tests, because each worker imports fewer packages. without xdist the marker is inert.

    a Hypothesis test reads the clock, seeds ``random`` and reads Hypothesis's constants cache on every run
    (:data:`_HYPOTHESIS_UNCACHEABLE`), so testament could never reuse its result; the ``uncacheable`` mark says so on
    purpose, with why, rather than leaving it a cause to fix.

    :param items: the collected tests
    :ptype items: list[pytest.Item]
    :return: nothing
    :rtype: None
    """
    too_long = [item.nodeid[:120] for item in items if len(item.nodeid) > _MAX_TEST_ID_LENGTH]
    if too_long:
        # a test id is printed whole on every `-v` line, and a 130,000-character one (a bytes
        # parameter named after its contents) stalled GitHub's log reader: the CI step froze
        # mid-run with no output and was killed minutes later, on whichever branch hit it.
        raise pytest.UsageError(
            f"test ids longer than {_MAX_TEST_ID_LENGTH} characters; give the parametrize `ids=`:\n  "
            + "\n  ".join(too_long)
        )
    # a run on YugabyteDB groups by what a test shares, not by package: a package there is an hour in one process, most
    # of it schema migrations (tests/require_services.py marks the tests that share one)
    by_package = os.environ.get("THREETEARS_TEST_ENGINE") != "yugabyte"
    for item in items:
        if by_package:
            item.add_marker(pytest.mark.xdist_group(_package_of(item.nodeid)))
        if isinstance(item, pytest.Function) and is_hypothesis_test(item.obj):
            item.add_marker(pytest.mark.uncacheable(_HYPOTHESIS_UNCACHEABLE))
