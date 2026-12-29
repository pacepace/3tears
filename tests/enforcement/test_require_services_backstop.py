"""under THREETEARS_REQUIRE_SERVICES=1 an integration test's runtime skip fails; nothing else changes."""

from __future__ import annotations

from pathlib import Path

import pytest

_TESTS = """
import pytest

pytestmark = pytest.mark.integration


@pytest.fixture
def service():
    pytest.skip("Docker not available")


def test_a_skip_in_the_body():
    pytest.skip("no binary")


def test_a_skip_in_a_fixture(service):
    pass


@pytest.mark.skipif(True, reason="the environment lacks it")
def test_a_skipif():
    pass


@pytest.mark.skip(reason="a microbenchmark, run by hand")
def test_a_static_skip():
    pass


@pytest.mark.xfail(reason="known")
def test_an_xfail():
    assert False


def test_a_pass():
    pass
"""

_UNIT = """
import pytest


def test_a_unit_skip():
    pytest.skip("not an integration test")
"""


#: a module that skips while it is collected, as a module-level importorskip of a missing module does
_GONE = """
import pytest

pytest.importorskip("threetears_no_such_module")
"""


def _session(pytester: pytest.Pytester) -> pytest.RunResult:
    pytester.makeconftest('pytest_plugins = ["tests.require_services"]')
    pytester.makeini("[pytest]\nmarkers =\n    integration: needs a service\n")
    pytester.makepyfile(test_integration=_TESTS, test_unit=_UNIT)
    pytester.makepyfile(**{"pkg/tests/integration/test_gone_live": _GONE, "pkg/tests/unit/test_gone_unit": _GONE})
    # a failed collection stops a session by default; carry on, to count every outcome
    return pytester.runpytest_inprocess(
        "-p", "no:cacheprovider", "-p", "no:asyncio", "-rA", "--continue-on-collection-errors"
    )


def test_with_the_flag_every_runtime_skip_of_an_integration_test_fails(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("THREETEARS_REQUIRE_SERVICES", "1")
    result = _session(pytester)
    # the body fails; the fixture and the skipif skip in setup, so they error; so does the integration
    # module that skipped while collected; the static skip and the two unit skips stay skips
    result.assert_outcomes(passed=1, failed=1, errors=3, skipped=3, xfailed=1)
    result.stdout.fnmatch_lines(
        ["*test_a_skip_in_the_body skipped at runtime (no binary)*THREETEARS_REQUIRE_SERVICES=1*"],
        consecutive=False,
    )
    result.stdout.fnmatch_lines(["*test_gone_live.py skipped while it was collected*"], consecutive=False)


def test_without_the_flag_skips_are_skips(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("THREETEARS_REQUIRE_SERVICES", raising=False)
    result = _session(pytester)
    result.assert_outcomes(passed=1, skipped=7, xfailed=1)


_PROCESS_ONLY = """
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.process_only]


def test_a_process_mode_check():
    pass
"""


def _named_session(pytester: pytest.Pytester) -> pytest.RunResult:
    """a session that names the process-only module itself, as an off-pool run of the suite's paths does."""
    pytester.makeconftest('pytest_plugins = ["tests.require_services"]')
    pytester.makeini("[pytest]\nmarkers =\n    integration: needs a service\n    process_only: process mode only\n")
    pytester.makepyfile(test_two_nodes=_PROCESS_ONLY, test_other="def test_other():\n    pass\n")
    return pytester.runpytest_inprocess(
        "-p", "no:cacheprovider", "-p", "no:asyncio", "test_two_nodes.py", "test_other.py"
    )


def test_outside_process_mode_a_process_only_test_is_deselected_even_when_named(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("THREETEARS_TEST_SERVICES", raising=False)
    result = _named_session(pytester)
    # deselected, not skipped: nothing reads like a pass
    result.assert_outcomes(passed=1, deselected=1)


def test_in_process_mode_a_process_only_test_runs(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("THREETEARS_TEST_SERVICES", "process")
    result = _named_session(pytester)
    result.assert_outcomes(passed=2)


_YUGABYTE_ONLY = """
import pytest

pytestmark = pytest.mark.integration


@pytest.fixture
def db_container():
    return "postgresql://either"


@pytest.mark.yugabyte_only
def test_a_yugabyte_plan():
    pass


def test_either_engine(db_container):
    pass
"""


def _engine_session(pytester: pytest.Pytester) -> pytest.RunResult:
    """a session holding one YugabyteDB-only test beside one for either engine."""
    pytester.makeconftest('pytest_plugins = ["tests.require_services"]')
    pytester.makeini(
        "[pytest]\nmarkers =\n    integration: needs a service\n    yugabyte_only: YugabyteDB only\n"
        "    postgres_only: PostgreSQL only\n"
    )
    pytester.makepyfile(test_engines=_YUGABYTE_ONLY)
    return pytester.runpytest_inprocess("-p", "no:cacheprovider", "-p", "no:asyncio", "test_engines.py")


@pytest.mark.parametrize("engine", [None, "postgres"])
def test_a_run_not_naming_yugabyte_deselects_a_yugabyte_only_test(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, engine: str | None
) -> None:
    if engine is None:
        monkeypatch.delenv("THREETEARS_TEST_ENGINE", raising=False)
    else:
        monkeypatch.setenv("THREETEARS_TEST_ENGINE", engine)
    monkeypatch.setenv("THREETEARS_REQUIRE_SERVICES", "1")
    result = _engine_session(pytester)
    # deselected, not skipped: a skip would fail the pool's suite, and nothing reads like a pass
    result.assert_outcomes(passed=1, deselected=1)


def test_a_run_naming_yugabyte_runs_a_yugabyte_only_test(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("THREETEARS_TEST_ENGINE", "yugabyte")
    result = _engine_session(pytester)
    result.assert_outcomes(passed=2)


_DATABASE_OR_NOT = """
import pytest

pytestmark = pytest.mark.integration


@pytest.fixture
def db_container():
    return "postgresql://either"


@pytest.fixture
def pool(db_container):
    return db_container


def test_through_the_session_database(db_container):
    pass


def test_through_a_fixture_over_it(pool):
    pass


def test_a_bus_alone():
    pass


@pytest.mark.postgres_only
def test_what_only_postgres_does(db_container):
    pass


@pytest.mark.yugabyte_only
def test_a_yugabyte_server_check():
    pass

"""


def _database_session(pytester: pytest.Pytester) -> pytest.RunResult:
    """a session holding database tests, a test that reaches none, a PostgreSQL-only and a YugabyteDB-only one."""
    pytester.makeconftest('pytest_plugins = ["tests.require_services"]')
    pytester.makeini(
        "[pytest]\nmarkers =\n    integration: needs a service\n    yugabyte_only: YugabyteDB only\n"
        "    postgres_only: PostgreSQL only\n"
    )
    pytester.makepyfile(test_database=_DATABASE_OR_NOT)
    return pytester.runpytest_inprocess("-p", "no:cacheprovider", "-p", "no:asyncio", "-v", "test_database.py")


def test_a_yugabyte_run_holds_only_what_reaches_the_session_database(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a run naming YugabyteDB repeats a test that never reaches the session database (the integration
    suite on PostgreSQL already proves it, and its engine changes nothing), runs a PostgreSQL-only test, or drops a
    test that reaches the database through a fixture over ``db_container`` or a YugabyteDB-only one."""
    monkeypatch.setenv("THREETEARS_TEST_ENGINE", "yugabyte")
    monkeypatch.setenv("THREETEARS_REQUIRE_SERVICES", "1")
    result = _database_session(pytester)
    result.assert_outcomes(passed=3, deselected=2)
    ran = "\n".join(line for line in result.outlines if "PASSED" in line)
    for name in ("test_through_the_session_database", "test_through_a_fixture_over_it", "test_a_yugabyte_server_check"):
        assert name in ran


@pytest.mark.parametrize("engine", [None, "postgres"])
def test_a_postgres_run_holds_every_test_but_the_yugabyte_only_one(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, engine: str | None
) -> None:
    """Flips if a run on PostgreSQL loses a test for not reaching the database, or its PostgreSQL-only test."""
    if engine is None:
        monkeypatch.delenv("THREETEARS_TEST_ENGINE", raising=False)
    else:
        monkeypatch.setenv("THREETEARS_TEST_ENGINE", engine)
    result = _database_session(pytester)
    result.assert_outcomes(passed=4, deselected=1)


_SHARED_OR_NOT = """
import pytest

pytestmark = pytest.mark.integration


@pytest.fixture
def db_container():
    return "postgresql://either"


@pytest.fixture
def applied_schema(db_container):
    return db_container


@pytest.fixture
def pool(applied_schema):
    return applied_schema


def test_takes_the_shared_schema(applied_schema):
    pass


def test_through_a_fixture_over_it(pool):
    pass


def test_migrates_its_own(db_container):
    pass
"""

_SAY_THE_GROUPS = '''
pytest_plugins = ["tests.require_services"]


class Pool:
    """reads the groups where testament does: a plugin registered as pytest configures, in this same hook"""

    def pytest_collection_modifyitems(self, items):
        for item in items:
            print("GROUPS", item.name, [mark.args[0] for mark in item.iter_markers("xdist_group")])


def pytest_configure(config):
    config.pluginmanager.register(Pool(), "pool")
'''


def _groups(pytester: pytest.Pytester) -> dict[str, str]:
    """each test's ``xdist_group`` marks as testament reads them, in a session of tests that share a migrated schema and
    one that does not. A mark added after testament's plugin has read them groups nothing on the pool."""
    pytester.makeconftest(_SAY_THE_GROUPS)
    pytester.makeini("[pytest]\nmarkers =\n    integration: needs a service\n    xdist_group: one batch\n")
    pytester.makepyfile(test_sharing=_SHARED_OR_NOT)
    result = pytester.runpytest_inprocess("-p", "no:cacheprovider", "-p", "no:asyncio", "-s", "test_sharing.py")
    result.assert_outcomes(passed=3)
    said = [line.split(" ", 2) for line in result.outlines if line.startswith("GROUPS ")]
    return {name: groups for _, name, groups in said}


def test_on_yugabyte_the_tests_sharing_a_schema_are_one_group_and_the_others_none(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a test taking the shared schema, directly or through a fixture over it, loses its group (the pool then
    migrates a schema for it alone), or if a test that migrates its own is held to one."""
    monkeypatch.setenv("THREETEARS_TEST_ENGINE", "yugabyte")
    groups = _groups(pytester)
    assert groups["test_takes_the_shared_schema"] == groups["test_through_a_fixture_over_it"] != "[]"
    assert groups["test_migrates_its_own"] == "[]"


def test_on_postgres_no_test_is_grouped_by_its_schema(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a PostgreSQL run, where each test's copy of a schema costs a fraction of a second, is held to groups."""
    monkeypatch.delenv("THREETEARS_TEST_ENGINE", raising=False)
    assert set(_groups(pytester).values()) == {"[]"}


def _groups_after_both_hooks(pytester: pytest.Pytester, session: pytest.Config) -> dict[str, list[str]]:
    """each test's ``xdist_group`` marks once the root conftest's hook and this plugin's have both run, in the order
    pytest runs them: what the pool reads for a real session, where both are loaded. The root conftest is taken from
    the running session's plugins, which is where pytest loaded it."""
    from tests import require_services

    root_conftest = str(Path(__file__).resolve().parents[2] / "conftest.py")
    loaded = session.pluginmanager.get_plugins()
    (root,) = [plugin for plugin in loaded if getattr(plugin, "__file__", "") == root_conftest]

    pytester.makeini("[pytest]\nmarkers =\n    integration: needs a service\n    xdist_group: one batch\n")
    items = pytester.getitems(_SHARED_OR_NOT)
    require_services.pytest_collection_modifyitems(items[0].config, items)
    root.pytest_collection_modifyitems(items)
    return {item.name: [mark.args[0] for mark in item.iter_markers("xdist_group")] for item in items}


def test_on_yugabyte_the_root_conftest_adds_no_package_group_over_the_schema_groups(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config
) -> None:
    """Flips if the root conftest gives a test its package's group in a run naming YugabyteDB: under the suite's
    ``--dist loadgroup`` a whole package would then be one batch, and a test that migrates its own schema would stop
    spreading."""
    monkeypatch.setenv("THREETEARS_TEST_ENGINE", "yugabyte")
    groups = _groups_after_both_hooks(pytester, pytestconfig)
    shared = groups["test_takes_the_shared_schema"]
    assert len(shared) == 1 and shared == groups["test_through_a_fixture_over_it"]
    assert groups["test_migrates_its_own"] == []


def test_on_postgres_every_test_carries_its_package_s_group_and_no_other(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config
) -> None:
    """Flips if the per-package group is lost off YugabyteDB (the unit suite's workers would then share a package's
    tests), or if a schema group is added beside it."""
    monkeypatch.delenv("THREETEARS_TEST_ENGINE", raising=False)
    groups = _groups_after_both_hooks(pytester, pytestconfig)
    assert len(groups) == 3
    assert all(len(marks) == 1 for marks in groups.values())
    assert len({marks[0] for marks in groups.values()}) == 1, "one module's tests are one package's"
