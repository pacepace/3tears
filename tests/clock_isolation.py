"""pytest plugin: no test leaves the clock frozen, and a leaked freeze blames only the test that leaked it.

freezegun's ``start()`` swaps ``datetime.date`` and ``datetime.datetime`` for its fakes and only then reads every name
``dir()`` lists of every loaded module, to repoint the ones bound to the real clock. Reading a name a package serves
lazily (a module ``__getattr__``) imports the module that defines it, under the fakes, and a pydantic model there
declaring a ``date`` field cannot build on ``FakeDate``: ``start()`` raises partway, after it froze the clock and before
``with`` had entered, so nothing ever calls ``stop()`` and the clock stays frozen for every later test in the process.
The workspace's lazy packages list in ``dir()`` only the names they hold, so a freeze reads none they serve lazily and
imports nothing (``tests/enforcement/test_lazy_names_unlisted.py``). Nothing resolves lazy names ahead of a freeze: a
pass reading every one records, for testament, an import edge from each package to every module it serves, and every
test reaching the package is then keyed on all of them.

A test's own code reading a lazily served name for the first time inside a freeze still imports its module under
the fakes, and a pydantic model there fails to build (``PydanticSchemaGenerationError`` naming ``FakeDatetime`` or
``FakeDate``). That fails the test that did it, and only when nothing earlier in its process read the name. The
failure's report then carries a "frozen clock" section saying so and what to do: read the name, or import its module,
before the freeze starts (owner ruling 2026-12-15, lazy __dir__).

What this plugin still guards is the leak, whatever made it: after each test the freezes running must be the ones that
ran before it. A test that leaves a freeze running fails at teardown; every test after it that would run on that freeze
fails at setup, naming the test that leaked it, so a leak blames only the test that made it. A freeze enclosing a group
of tests on purpose (a class decorator, a class- or module-scoped fixture) is not a leak: each test in it starts and
ends inside it.
"""

from __future__ import annotations

from collections.abc import Generator, Iterator

import freezegun
import freezegun.api
import pytest

# A freeze's walk reads every attribute of every loaded module. huggingface_hub serves names lazily (``cli`` among
# them), and importing ``huggingface_hub.cli`` asks the Hub over the network which agent harness is running
# (huggingface_hub 1.33 ``utils._detect_agent``): a test that froze the clock in a process an embedding test had
# loaded huggingface_hub into made a connect to huggingface.co, which evals' offline guard failed (tests/burndown CI,
# 2026-11-14, test_three_arms_each_candidate_stops_at_its_own_stop...). Its modules bind no clock a test here freezes,
# so the walk leaves them alone. Proven by tests/enforcement/test_clock_isolation.py's huggingface test.
freezegun.configure(extend_ignore_list=["huggingface_hub"])


#: What a failing test's report says when its error names a freezegun fake: what ran under the freeze, and the fix.
_UNDER_A_FREEZE = (
    "This test's error names freezegun's fake clock types: a module was imported while a freeze ran, and something "
    "there (a pydantic model with a date or datetime field) was built on the fakes. Most likely the test read a name a "
    "threetears package serves lazily for the first time inside the freeze, which imports the module serving it. "
    "Nothing resolves lazy names ahead of a freeze (tests/clock_isolation.py): read the name, or import its module, "
    "before the freeze starts. Whether an earlier test in the same process read it decides whether this fails, so "
    "the same test can pass alone and fail in a batch."
)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Add the ``frozen clock`` section to the report of a test whose error names a freezegun fake.

    :param item: The test.
    :ptype item: pytest.Item
    :param call: The phase that ran, with its error if it raised.
    :ptype call: pytest.CallInfo[None]
    :return: The phase's report.
    :rtype: pytest.TestReport
    """
    report = yield
    if report.failed and call.excinfo is not None and "FakeDate" in str(call.excinfo.value):
        report.sections.append(("frozen clock", _UNDER_A_FREEZE))
    return report


#: Each freeze a test left running, by the test that left it, so a later test's setup can name it while it runs.
_LEAKS: list[tuple[str, object]] = []


def _running() -> list[object]:
    """The freezes running now, outermost first: freezegun's stack of clock factories, one per started freeze."""
    return list(freezegun.api.freeze_factories)


@pytest.fixture(autouse=True)
def _clock_isolation(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fail a test that leaves a freeze it started running, and each test after it that would run on that freeze.

    A freeze running at setup is not by itself a leak: a class decorator or a class- or module-scoped fixture freezes
    for a group of tests on purpose, and each of them starts and ends inside it. A test leaked a freeze when one is
    running at its teardown that was not at its setup. A test that starts on a freeze an earlier test leaked fails
    at setup, naming that test, rather than being blamed at teardown for a freeze it did not start.
    """
    before = _running()
    live = [test for test, leaked in _LEAKS if any(running is leaked for running in before)]
    if live:
        pytest.fail(
            f"the clock was frozen before this test began, by a freeze an earlier test in this process leaked, not "
            f"this one. Leaked by: {live[-1]}.",
            pytrace=False,
        )
    yield
    started = [running for running in _running() if not any(running is held for held in before)]
    if started:
        _LEAKS.extend((request.node.nodeid, leaked) for leaked in started)
        pytest.fail(
            f"the clock is still frozen after this test, by {len(started)} freeze(s) it started: one was never "
            "stopped, or its start() raised, and every later test in the process reads a frozen clock. Freeze in a "
            "`with` block or a decorator, and look for the error its start() raised.",
            pytrace=False,
        )
