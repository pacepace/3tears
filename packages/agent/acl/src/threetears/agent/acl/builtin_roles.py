"""bootstrap helpers for 3tears-shipped builtin roles.

agent-tools-eligibility shard 01 (TE-12) ships one builtin role
that grants the ``tool.call`` action on the three pre-check tools
the ``3tears-agent-wake`` foundation depends on
(``http_get``, ``loki_query``, ``postgres_query``). The role lives
in the platform-managed ``roles`` table and is named
:data:`PLATFORM_BUILTIN_TOOL_USER_ROLE_NAME` so the deploying app
can bind it to its canonical "every user belongs here" group
(e.g. a ``platform-users`` group) via the normal
``role_assignments`` machinery.

The role definition is intentionally minimal: it grants
``tool.call`` on a ``tool``-type namespace. The actual
per-tool assignment rows
(``scope_type='namespace'``, ``scope_namespace_id=<tool-ns-uuid>``)
are created by the deploying app at tool-registration time -- the
3tears side does not write into ``role_assignments`` because the
target namespace ids are only known once the tool's
``namespaces`` row exists, and that row is materialized
hub-side (see
:class:`3tears.hub.tools.namespace_emitter.ToolNamespaceEmitter`).

This module exposes:

- :data:`PLATFORM_BUILTIN_TOOL_USER_ROLE_NAME` -- canonical role
  name; deploying apps reference this constant when looking the
  role up (do NOT hard-code the string).
- :data:`PLATFORM_BUILTIN_TOOL_USER_ROLE_PERMISSIONS` -- the
  permission map persisted into ``roles.permissions`` as JSONB
  (``{"tool": ["call"]}``); kept here so the deploying app's seed
  path and 3tears' own tests reference the same source of truth.
- :data:`PLATFORM_BUILTIN_PRE_CHECK_TOOL_NAMES` -- the three
  pre-check tool ``mcp_name`` values the role's grants must cover
  once each tool registers.
- :func:`ensure_platform_builtin_tool_user_role` -- idempotent
  helper that inserts the role row if it isn't already present and
  returns its UUID. callers run this once per platform bootstrap.
- :func:`ensure_platform_role` -- the same for any role an application
  ships as one of its own built-ins.

Per-customer overrides (revoke for one customer's users) are out
of scope here -- they happen at the assignment layer via the
normal admin grant API. The role itself is platform-wide.
"""

from __future__ import annotations

import json as _json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid7

from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.keyed import read_row
from threetears.observe import get_logger

__all__ = [
    "PLATFORM_BUILTIN_PRE_CHECK_TOOL_NAMES",
    "PLATFORM_BUILTIN_TOOL_USER_ROLE_DESCRIPTION",
    "PLATFORM_BUILTIN_TOOL_USER_ROLE_NAME",
    "PLATFORM_BUILTIN_TOOL_USER_ROLE_PERMISSIONS",
    "ensure_platform_builtin_tool_user_role",
    "ensure_platform_role",
]

log = get_logger(__name__)


PLATFORM_BUILTIN_TOOL_USER_ROLE_NAME: str = "PlatformBuiltinToolUser"
"""canonical name of the role that grants ``tool.call`` on the
3tears-shipped pre-check tools (``http_get``, ``loki_query``,
``postgres_query``). The deploying app binds this role to its
"every user belongs here" group so every user can include the
pre-check tools in a skill's ``tool_additions`` list without an
admin grant for each tool."""


PLATFORM_BUILTIN_TOOL_USER_ROLE_DESCRIPTION: str = (
    "Default access to the 3tears-shipped pre-check tools "
    "(http_get, loki_query, postgres_query). Bound to the "
    "platform-users group by deploying-app bootstrap; revocable "
    "per-customer at the assignment layer."
)
"""human-readable description persisted into ``roles.description``;
written once at insert time and never updated by the helper so a
deploying app may rewrite it without the next bootstrap reverting
the edit."""


PLATFORM_BUILTIN_TOOL_USER_ROLE_PERMISSIONS: dict[str, list[str]] = {
    "tool": ["call"],
}
"""permission map persisted into ``roles.permissions``. Single
``tool.call`` action because pre-check tools only need invocation
(not introspection / mutation of the namespace itself). Kept as a
plain ``dict[str, list[str]]`` so the JSONB encode/decode path is
symmetrical with every other role row in the table."""


PLATFORM_BUILTIN_PRE_CHECK_TOOL_NAMES: tuple[str, ...] = (
    "http_get",
    "loki_query",
    "postgres_query",
)
"""``mcp_name`` values of the three pre-check tools the role's
assignments must cover once each tool registers. The 3tears side
does not seed assignment rows -- the deploying app does, once it
knows the per-version namespace ids -- but the list is published
here so the deploying app's seed code and the shard's
documentation reference the same source of truth."""


async def ensure_platform_role(
    role_collection: Any, *, name: str, description: str, permissions: Mapping[str, Sequence[str]]
) -> UUID:
    """idempotently ensure the platform-owned role ``name`` exists.

    looks the role up by name and returns the existing row's id when present, whatever it holds: an operator may
    have rewritten its description, and a caller that depends on its permissions reads them. otherwise a row with
    ``is_builtin=TRUE`` is inserted. of two callers inserting at once, the platform name's unique index refuses one,
    which answers the other's row.

    :param role_collection: instance of :class:`RoleCollection`
        (typed ``Any`` to keep this module free of an import on the
        collections module, which would close a small import cycle
        through the entity stack)
    :ptype role_collection: Any
    :param name: the role's name, unique among platform roles
    :ptype name: str
    :param description: its description, written at insert only
    :ptype description: str
    :param permissions: its permissions, ``{resource_type: [action, ...]}``, written at insert only
    :ptype permissions: Mapping[str, Sequence[str]]
    :return: UUID of the existing-or-newly-inserted role row
    :rtype: UUID
    :raises RuntimeError: if the collection has no L3 pool bound
        (every production bootstrap path has one; this is a fail-
        fast guard for tests that wire the collection without a
        pool), or the insert was absorbed while no role holds the name
    """
    pool = getattr(role_collection, "l3_pool", None)
    if pool is None:
        raise RuntimeError(
            f"ensure_platform_role({name!r}): role_collection has no l3_pool bound; cannot resolve or create the role",
        )
    found = await _platform_role_id(pool, name)
    if found is not None:
        return found
    new_id = uuid7()
    now = datetime.now(UTC)
    # JSONB encoding is the pool's responsibility (asyncpg or the NATS-proxy L3 backend register a JSONB codec).
    # cache-bypass: a row no tier holds yet, written once at platform bootstrap; a later read by id pulls it through
    # the Collection's tiers.
    # stamped (ROW_STAMPED): the row carries its write's epoch, a fresh stamp of its own statement
    status = await pool.execute(
        "INSERT INTO roles ("
        "role_id, name, description, permissions, is_builtin, "
        "date_created, date_updated, epoch"
        ") VALUES ($1, $2, $3, $4::jsonb, TRUE, $5, $5, $6) ON CONFLICT DO NOTHING",
        new_id,
        name,
        description,
        _json.dumps({bucket: list(actions) for bucket, actions in permissions.items()}),
        now,
        CallerTransaction.stamp_for(None, "roles"),
    )
    held = new_id if f"{status}" != "INSERT 0 0" else await _platform_role_id(pool, name)
    if held is None:
        raise RuntimeError(f"platform role {name!r} was not inserted, and no row holds that name")
    # the table carries a write generation: announce the row that holds the name, in one advance, so a pod following
    # ``roles`` hears the insert rather than finding an advance with no row and dropping the table
    await role_collection.invalidate_cache(held)
    if held != new_id:
        return held
    log.info(
        "platform builtin role inserted",
        extra={"extra_data": {"role_id": str(new_id), "role_name": name}},
    )
    return new_id


async def _platform_role_id(pool: Any, name: str) -> UUID | None:
    """the platform role named ``name``, by its own keyed read (``uq_roles_platform_name``).

    :param pool: the L3 pool
    :ptype pool: Any
    :param name: the role's name
    :ptype name: str
    :return: its id, or ``None`` when there is none
    :rtype: UUID | None
    """
    # cache-bypass: a lookup by name, which no cache tier is keyed on, made once at platform bootstrap
    row = await read_row(pool, "roles", by={"name": name, "customer_id": None}, records=True)
    if row is None:
        return None
    return row["role_id"] if isinstance(row["role_id"], UUID) else UUID(str(row["role_id"]))


async def ensure_platform_builtin_tool_user_role(
    role_collection: Any,
) -> UUID:
    """idempotently ensure the ``PlatformBuiltinToolUser`` row exists (:func:`ensure_platform_role`).

    :param role_collection: instance of :class:`RoleCollection`
    :ptype role_collection: Any
    :return: UUID of the existing-or-newly-inserted role row
    :rtype: UUID
    :raises RuntimeError: if the collection has no L3 pool bound
    """
    return await ensure_platform_role(
        role_collection,
        name=PLATFORM_BUILTIN_TOOL_USER_ROLE_NAME,
        description=PLATFORM_BUILTIN_TOOL_USER_ROLE_DESCRIPTION,
        permissions=PLATFORM_BUILTIN_TOOL_USER_ROLE_PERMISSIONS,
    )
