"""a test module's table declarations reach its own tests alone, whether made at its import or in a test, and a
package's declarations reach every test (threetears.core.testing.declaration_isolation).

CI's integration step collects whole packages in one process: ``test_row_hash_live`` read its own bare ``results``
table by the keys four other test modules declared for theirs at import, and the read was refused (2026-11-30)."""

from __future__ import annotations

import pytest

from threetears.interfaces.keyed import keys

#: a module declaring a table at import, as test_keyset_scales_live declares ``results``, and one in a test
_DECLARES = """
import pytest

from threetears.interfaces.keyed.keys import TableKey, refuse_non_unique_order, register_table_keys
from threetears.interfaces.keyed.page import Sort

register_table_keys("isolation_results", (TableKey(("office_key", "geo_id")),))


def test_its_own_declaration_is_seen():
    with pytest.raises(ValueError, match="holds none of its keys"):
        refuse_non_unique_order("isolation_results", {}, [Sort("id")], l3=True)


def test_a_test_s_own_declaration_is_seen_by_the_next():
    register_table_keys("isolation_runtime", (TableKey(("race",)),))
    with pytest.raises(ValueError, match="holds none of its keys"):
        refuse_non_unique_order("isolation_runtime", {}, [Sort("id")], l3=True)


def test_still_seen_after_a_test_of_the_module_declared_another():
    with pytest.raises(ValueError, match="holds none of its keys"):
        refuse_non_unique_order("isolation_results", {}, [Sort("id")], l3=True)
    with pytest.raises(ValueError, match="holds none of its keys"):
        refuse_non_unique_order("isolation_runtime", {}, [Sort("id")], l3=True)
"""

#: a module with its own bare table of the same name, undeclared, read by its own key: as test_row_hash_live
_READS = """
from threetears.interfaces.keyed.keys import refuse_non_unique_order
from threetears.interfaces.keyed.page import Sort


def test_another_module_s_declarations_are_not_seen():
    refuse_non_unique_order("isolation_results", {}, [Sort("id")], l3=True)
    refuse_non_unique_order("isolation_runtime", {}, [Sort("id")], l3=True)
"""


def test_a_test_module_s_declarations_reach_its_own_tests_alone(pytester: pytest.Pytester) -> None:
    """Flips if a table one test module declares (at import or in a test) is judged in another module the same
    process collects, or is not seen by its own module's tests, later ones included."""
    before = keys.declarations()
    pytester.makeconftest('pytest_plugins = ["threetears.core.testing.declaration_isolation"]')
    # the reader sorts after the declarer: collected after it, run after it
    pytester.makepyfile(test_a_declares=_DECLARES, test_b_reads=_READS)
    result = pytester.runpytest_inprocess("-p", "no:cacheprovider", "-p", "no:asyncio", "-rA")
    result.assert_outcomes(passed=4)
    assert keys.declarations() == before, "the inner session's declarations outlived it"


def test_a_package_s_declarations_reach_every_test(pytester: pytest.Pytester) -> None:
    """Flips if a declaration a non-test module makes at its import (a package's collections, a helper module) is
    dropped for the tests of a module other than the one whose import loaded it."""
    pytester.makeconftest('pytest_plugins = ["threetears.core.testing.declaration_isolation"]')
    pytester.makepyfile(
        isolation_declared="""
from threetears.interfaces.keyed.keys import TableKey, register_table_keys

register_table_keys("isolation_shared", (TableKey(("race",)),))
""",
        test_a_imports="""
import isolation_declared  # noqa: F401


def test_loads_it():
    pass
""",
        test_b_reads="""
import pytest

from threetears.interfaces.keyed.keys import refuse_non_unique_order
from threetears.interfaces.keyed.page import Sort


def test_it_is_seen():
    with pytest.raises(ValueError, match="holds none of its keys"):
        refuse_non_unique_order("isolation_shared", {}, [Sort("id")], l3=True)
""",
    )
    result = pytester.runpytest_inprocess("-p", "no:cacheprovider", "-p", "no:asyncio", "-rA")
    result.assert_outcomes(passed=2)
