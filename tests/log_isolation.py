"""pytest plugin: a test that configures the process's logging leaves its levels and its root handler to no later test.

``threetears.observe.logging.configure_logging`` sets the root logger's level, the ``threetears`` logger's and the noisy
libraries', and puts a handler on the root logger: a process's own choice at its start, and in a test process the
choice of every later test. A server's start under test calls it as its own tests do. Left at INFO, ``caplog`` then
records INFO lines a test never asked for: ``test_a_state_left_in_its_file_keeps_its_keys_heard_untaken_...`` (core)
raised its logger to INFO for its last pass and counted that pass's lines, and on two runners (2026-12-23) it counted
its first two passes' as well, ``[0, 4, 4]`` for ``[4]``. Which test ran before it in its process decided it.

Each logger's level is put back as the test found it, and a handler ``configure_logging`` added is taken off. The other
handlers are left alone: pytest puts its own on the root logger and takes them off each phase. A choice made for a
group of tests on purpose (a class- or module-scoped fixture) stands for each of them: it is made before the test begins.

Nothing else is put back: not a handler of its own a test took off, not ``configure_logging``'s settings of a line's text
(the process id, the path prefixes it strips), and not what ``configure_third_party_logging`` does to a logger it is
named (its handler, its level, its ``propagate``). A test that changes one of those undoes it itself.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from threetears.observe.logging import NOISY_LIBRARY_LOGGERS

#: every logger ``configure_logging`` sets a level on, by name (the root logger's is empty)
_CONFIGURED = ("", "threetears", *NOISY_LIBRARY_LOGGERS)


def _owned() -> list[logging.Handler]:
    """The root logger's handlers that ``configure_logging`` put there."""
    return [handler for handler in logging.getLogger().handlers if getattr(handler, "threetears_owned", False)]


@pytest.fixture(autouse=True)
def _log_isolation() -> Iterator[None]:
    """Put back, after each test, the levels it found, and take off the root handler its ``configure_logging`` added."""
    loggers = [logging.getLogger(name) for name in _CONFIGURED]
    levels = [logger.level for logger in loggers]
    before = _owned()
    yield
    for logger, level in zip(loggers, levels, strict=True):
        if logger.level != level:
            logger.setLevel(level)
    for handler in _owned():
        if handler not in before:
            logging.getLogger().removeHandler(handler)
