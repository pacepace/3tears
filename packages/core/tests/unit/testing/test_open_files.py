"""the test process's open-files limit (``threetears.core.testing.open_files``) reaches the workers its pools fork.

A worker forked by the fork server keeps the limit the process had when the server started. A pool runner's soft limit
is 1,024; a test that raised it inside the test, after an earlier test of the same process had started the server, left
its workers at 1,024, and a query worker mapping the night's 2,000 part files at once failed ("Too many open files",
``test_copy_follower_stage_speed.py``, three failures in one pool runner's process, 2026-12-04). So the workspace's
top-level conftest raises it as the session starts. Here a fresh process starts as that runner did, at 1,024, imports
the conftest as a session does, has the server started (as an earlier test would), raises its limit as a test did, and
asks a worker of a :class:`~threetears.core.process_workers.ProcessWorkers` pool what it holds: the conftest's raise
must already be the one the worker holds.
"""

from __future__ import annotations

import json
import resource
import subprocess
import sys
from pathlib import Path

import pytest

from threetears.core.testing.open_files import raise_open_files

#: the workspace root, where the top-level conftest every package's tests load lives
_ROOT = Path(__file__).resolve().parents[5]

#: the part files a query worker maps at once in the night's stage (``_NIGHT_SCOPES`` of
#: ``test_copy_follower_stage_speed.py``: a part file a scope); a worker's soft limit must be above it
_NIGHT_PART_FILES = 2_000

#: a pool runner's soft limit, the one a session there starts with
_RUNNER_SOFT_LIMIT = 1_024

_CHILD = """
import asyncio, importlib.util, json, resource, sys

from threetears.core.process_workers import ProcessWorkers
from threetears.core.processes import start_worker_server

soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
resource.setrlimit(resource.RLIMIT_NOFILE, ({low}, hard))
started_at = resource.getrlimit(resource.RLIMIT_NOFILE)[0]

# the session starts: the top-level conftest is imported, as pytest imports it
spec = importlib.util.spec_from_file_location("conftest", {conftest!r})
conftest = importlib.util.module_from_spec(spec)
sys.modules["conftest"] = conftest
spec.loader.exec_module(conftest)

# an earlier test of the process starts the fork server
start_worker_server()

# a later test raises the limit itself, as the stage-speed test's own fixture did
soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
want = hard if hard != resource.RLIM_INFINITY else max(soft, 65_536)
resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))


async def ask() -> int:
    workers = ProcessWorkers(workers=1, name="open-files")
    try:
        held, _ = await workers.run(resource.getrlimit, resource.RLIMIT_NOFILE)
    finally:
        await workers.close()
    return held


print(json.dumps({{"started": started_at, "parent": resource.getrlimit(resource.RLIMIT_NOFILE)[0],
                  "worker": asyncio.run(ask())}}))
"""


@pytest.mark.uncacheable("a fresh process started at a runner's limit is the point: this one's is raised already")
def test_a_worker_forked_after_the_session_starts_holds_the_raised_limit() -> None:
    _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    low = _RUNNER_SOFT_LIMIT if hard == resource.RLIM_INFINITY else min(_RUNNER_SOFT_LIMIT, hard)
    code = _CHILD.format(low=low, conftest=str(_ROOT / "conftest.py"))
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, cwd=_ROOT, timeout=120, check=False
    )
    assert done.returncode == 0, done.stderr[-4000:]
    held = json.loads(done.stdout.strip().splitlines()[-1])
    assert held["started"] == low, held
    assert held["worker"] == held["parent"], held
    assert held["worker"] > _NIGHT_PART_FILES, held


def test_the_session_raised_it_to_the_hard_limit_or_the_unbounded_ask_and_a_raise_again_never_lowers() -> None:
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY:
        assert soft == hard
    else:
        # the ask under an unbounded hard limit (macOS): 65,536, or the soft limit when already higher
        assert soft == resource.RLIM_INFINITY or soft >= 65_536
    assert raise_open_files() == soft
    assert resource.getrlimit(resource.RLIMIT_NOFILE)[0] == soft
