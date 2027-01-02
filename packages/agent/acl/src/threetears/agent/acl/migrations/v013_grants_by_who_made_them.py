"""agent-acl v013: a person's grants are read by who made them.

A grant outlives the person who made it, so whoever removes a person is shown what they granted, to keep or take back
(:meth:`~threetears.agent.acl.collections.RoleAssignmentCollection.list_granted_by`). ``granted_by`` had no index, so that
read walked every grant there is.

- ``role_assignments_live_by_granter`` (granted_by, assignment_id) WHERE NOT gone: a page at a time in the grant's id order.
  Its predicate is live rows alone, which every such read states, so YugabyteDB is told to use it.

A deployment whose own migrations create the access tables (it runs no agent_acl migration) makes the same index, by
the same name, in a migration of its own before it calls the read. Idempotent; forward-only.
"""

from __future__ import annotations

from typing import Final

from threetears.core.data.store import DataStore
from threetears.observe import get_logger

__all__ = ["grants_by_who_made_them"]

log = get_logger(__name__)

#: the one statement, safe to run twice (FROZEN)
_LIVE_BY_GRANTER_DDL: Final[str] = (
    "-- purpose: packages/agent/acl/src/threetears/agent/acl/collections.py::RoleAssignmentCollection.list_granted_by\n"
    "-- plan_test: packages/agent/acl/tests/integration/test_index_plans.py::test_role_assignments_by_granter\n"
    "-- reason: the live grants one person made, read when they are removed; no other index leads with who made a grant\n"
    "CREATE INDEX IF NOT EXISTS role_assignments_live_by_granter ON role_assignments (granted_by, assignment_id)"
    " WHERE NOT gone"
)


async def grants_by_who_made_them(store: DataStore) -> None:
    """create the index a person's grants are read through (v013).

    :param store: DataStore bound to the platform schema via search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    await store.execute(_LIVE_BY_GRANTER_DDL)
    log.info("agent-acl v013: a person's grants are read by who made them")
