"""A test process's open-files limit, raised once, before any worker process starts.

A test that reads a night's delta files maps thousands of part files at once in a query worker (the 2,000 scopes of
``packages/core/tests/unit/collections/test_copy_follower_stage_speed.py`` are a part file each), past a pool runner's
default soft limit of 1,024 ("Too many open files"), as a pod is not: so the test process may open 65,536 files, or
as many as the host's hard limit allows when that is lower.

**Raised before the fork server starts, and never lowered.** Every pool's workers are forked by multiprocessing's fork
server (:func:`threetears.core.processes.start_worker_server`), started once a process. A worker inherits the server's
limit, which is the one this process had when the server started, not the one it has when the worker is made: raised
by a test after an earlier test of the same process had started the server, the workers kept 1,024 and the test failed;
lowered again after it, the later tests of that process that open many files failed too (three failures in one pool
runner's process, 2026-12-04). So the workspace's top-level ``conftest.py`` raises it as it is imported, before any test
can start the server, and nothing lowers it. A process-mode service start (:mod:`threetears.core.testing.services`)
raises it the same way, for the servers it starts.
"""

from __future__ import annotations

import resource
from typing import Final

__all__ = ["raise_open_files"]

#: the soft limit asked for, the one a process-mode service start has always asked for: far past the 2,000 part files
#: a night's scopes map at once, and finite, because macOS reports an unbounded hard limit yet caps a process at
#: ``kern.maxfilesperproc`` (122,880 on a laptop, 2026-12-04) and a Linux host's hard limit can be a billion, which
#: slows any program that walks every possible file number
_OPEN_FILES: Final = 65_536


def _open_files_wanted() -> int:
    """the soft open-files limit :func:`raise_open_files` raises to: :data:`_OPEN_FILES`, or the hard limit when that
    is lower.

    :return: the limit
    :rtype: int
    """
    _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    return _OPEN_FILES if hard == resource.RLIM_INFINITY else min(hard, _OPEN_FILES)


def raise_open_files() -> int:
    """raise this process's soft open-files limit to :func:`_open_files_wanted`; never lowers it.

    Call it before anything starts a worker process: a worker forked by a fork server already running keeps the limit
    the server started with.

    :return: the soft limit now held
    :rtype: int
    """
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = _open_files_wanted()
    if soft != resource.RLIM_INFINITY and soft < want:
        resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
        soft = want
    return soft
