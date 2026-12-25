"""a test that configures the process's logging leaves none of it to the test after it (``tests.log_isolation``)."""

from __future__ import annotations

from pathlib import Path

import pytest

#: The repository's root, where ``tests.log_isolation`` imports from.
_REPO_ROOT = Path(__file__).resolve().parents[2]

_TESTS = """
import logging

import pytest

from threetears.observe.logging import configure_logging, get_logger

_LOGGERS = ("", "threetears", "urllib3")


def _state():
    owned = [handler for handler in logging.getLogger().handlers if getattr(handler, "threetears_owned", False)]
    return [logging.getLogger(name).level for name in _LOGGERS], len(owned)


FOUND = _state()


def test_a_configures_the_process():
    configure_logging("DEBUG")
    assert _state() != FOUND


def test_b_records_only_the_lines_it_raised_its_logger_for(caplog):
    log = get_logger("threetears.log_isolation_probe")
    log.info("before")
    caplog.set_level(logging.INFO, logger=log.name)
    log.info("after")
    assert [record.getMessage() for record in caplog.records] == ["after"]
    assert _state() == FOUND


@pytest.fixture(scope="module")
def configured_for_the_module():
    configure_logging("INFO")


def test_c_runs_under_its_modules_choice(configured_for_the_module):
    assert logging.getLogger().level == logging.INFO


def test_d_does_too(configured_for_the_module):
    assert logging.getLogger().level == logging.INFO
"""


@pytest.mark.parametrize("isolated", [True, False], ids=["with the plugin", "without it"])
def test_a_test_that_configures_logging_leaves_the_next_one_the_levels_it_found(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, isolated: bool
) -> None:
    """Flips if a level or the root handler ``configure_logging`` set outlives the test that called it: the next test's
    ``caplog`` then holds lines from before it raised its logger's level (without the plugin, the control, it does); or
    if a choice a module's fixture made is undone after its first test. A process of its own: it configures logging."""
    monkeypatch.setenv("PYTHONPATH", str(_REPO_ROOT))
    if isolated:
        pytester.makeconftest('pytest_plugins = ["tests.log_isolation"]\n')
    pytester.makepyfile(test_logging=_TESTS)

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-p", "no:asyncio")

    result.assert_outcomes(**({"passed": 4} if isolated else {"passed": 3, "failed": 1}))
