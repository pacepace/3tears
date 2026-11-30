"""a test module's table declarations and collection classes reach its own tests alone, whether made at its import
or in a test, and a package's declarations reach every test (threetears.core.testing.declaration_isolation).

CI's integration step collects whole packages in one process: ``test_row_hash_live`` read its own bare ``results``
table by the keys four other test modules declared for theirs at import, and the read was refused (2026-11-30)."""

from __future__ import annotations

import pytest

from threetears.core.collections import generation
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


#: a module defining a collection class at import naming a table by a key of its own, as epoch's
#: test_generation_follow names role_assignments by ``id``
_DEFINES = """
from typing import ClassVar

from threetears.core.collections.base import BaseCollection
from threetears.core.collections.generation import WRITE_GENERATION, primary_key_of_table


class _Probe(BaseCollection):
    table: ClassVar[str] = "isolation_probe"
    primary_key_column = "probe_id"
    write_generation = WRITE_GENERATION

    @property
    def table_name(self):
        return self.table


def test_its_own_class_answers_for_the_table():
    assert primary_key_of_table("isolation_probe") == ("probe_id",)
"""

#: a module defining the real class of that table, as acl's RoleAssignmentCollection, read as the cascade reads it
_DEFINES_THE_REAL_ONE = """
from typing import ClassVar

from threetears.core.collections.base import BaseCollection
from threetears.core.collections.generation import WRITE_GENERATION, primary_key_of_table


class _Real(BaseCollection):
    table: ClassVar[str] = "isolation_probe"
    primary_key_column = ("row_scope", "probe_id")
    write_generation = WRITE_GENERATION

    @property
    def table_name(self):
        return self.table


def test_another_module_s_class_does_not_answer():
    assert primary_key_of_table("isolation_probe") == ("row_scope", "probe_id")
"""


def test_a_test_module_s_collection_classes_reach_its_own_tests_alone(pytester: pytest.Pytester) -> None:
    """Flips if a collection class one test module defines answers for its table in another module the same process
    collects (two classes disagreeing on its key, primary_key_of_table answers None), or no longer in its own."""
    before = generation.collection_classes()
    pytester.makeconftest('pytest_plugins = ["threetears.core.testing.declaration_isolation"]')
    pytester.makepyfile(test_a_defines=_DEFINES, test_b_defines_the_real_one=_DEFINES_THE_REAL_ONE)
    result = pytester.runpytest_inprocess("-p", "no:cacheprovider", "-p", "no:asyncio", "-rA")
    result.assert_outcomes(passed=2)
    assert generation.primary_key_of_table("isolation_probe") is None, "the inner session's classes outlived it"
    assert set(generation.collection_classes().generation) <= set(before.generation)
