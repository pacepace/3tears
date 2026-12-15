"""The columns and index agent-tools' platform migrations add to the ``namespaces`` table, for a SQLAlchemy ``Table``.

The ``namespaces`` table is the access package's; this package's platform migrations (``platform_migrations``
v001-v004) ALTER it with the tool-eligibility flags, the four reach faces, the REST declaration, and the index the
tool surface lists flagged namespaces by. A consumer that holds its database to SQLAlchemy metadata registers the
access tables (``threetears.agent.acl.l3_tables.register_acl_tables``) and then hands ``namespaces`` to
:func:`add_tool_columns`, so the table carries both packages' columns as both packages' migrations leave it.
``tests/integration/test_namespace_columns_parity.py`` holds the result to the two migration chains.
"""

from __future__ import annotations

from sqlalchemy import Boolean, Column, Index, Table, text
from sqlalchemy.dialects.postgresql import JSONB

__all__ = ["add_tool_columns"]


def add_tool_columns(namespaces: Table) -> Table:
    """add this package's ``namespaces`` columns and index to ``namespaces``, as platform migrations v001-v004 do.

    Idempotent: a table that already carries them comes back unchanged.

    :param namespaces: the access package's ``namespaces`` table
    :ptype namespaces: Table
    :return: the same table
    :rtype: Table
    """
    if "tool_eligible" in namespaces.columns:
        return namespaces
    for column in (
        Column("tool_eligible", Boolean(), nullable=False, server_default=text("true")),
        Column("skill_eligible", Boolean(), nullable=False, server_default=text("false")),
        Column("face_platform_tool", Boolean(), nullable=False, server_default=text("true")),
        Column("face_api", Boolean(), nullable=False, server_default=text("false")),
        Column("face_mcp", Boolean(), nullable=False, server_default=text("false")),
        Column("face_rest", Boolean(), nullable=False, server_default=text("false")),
        Column("face_rest_declaration", JSONB()),
    ):
        namespaces.append_column(column)
    Index(
        "idx_namespaces_tool_flags",
        namespaces.c.namespace_type,
        postgresql_where=text("tool_eligible OR skill_eligible"),
        # v004's notes: the walk judges this declaration as it judges the migration's
        info={
            "purpose": (
                "packages/agent/acl/src/threetears/agent/acl/collections.py"
                "::NamespaceCollection._list_tool_namespaces_filtered"
            ),
            "plan_test": "packages/agent/acl/tests/integration/test_index_plans.py::test_namespaces_tool_flags",
            "reason": "the tool namespaces the default tool surface and the skills catalog list, by their flag",
        },
    )
    return namespaces
