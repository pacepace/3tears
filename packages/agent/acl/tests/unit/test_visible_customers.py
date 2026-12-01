"""unit tests for the caller's visible-customer set and the visible listing read on it.

:func:`visible_customers` reads the set once (the caller's groups, then their grants, by key, for one namespace type);
:func:`visible_rows` reads a whole listing a page a statement on that set. These pin what each statement binds and
admits: a platform-wide grant adds no customer condition, a set of customers admits platform rows beside them, a
user column keeps another user's rows out whatever the grant, and the pages run until one comes back short. The
rows a real database returns for each caller are proven equal to the per-row clauses' by the consumers' equivalence
tests (the hub's knowledge listings).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from threetears.core.keyed import Sort

from threetears.agent.acl import VisibleCustomers, visible_customers, visible_rows
from threetears.agent.acl.types import decode_role_permissions, permissions_act_on

_ORDER = (Sort("date_created", cast="timestamptz"), Sort("id", cast="uuid"))


#: the one group the double's caller is a member of
_GROUP = UUID(int=99)

#: the role the double's grants bind
_ROLE = UUID(int=98)


class _Conn:
    """a connection double: the caller in one group (nested in none) holding the grants it is given, and pages of
    rows it hands out in turn."""

    def __init__(self, grants: dict[str, Any], pages: list[list[dict[str, Any]]]) -> None:
        """record what the reads answer.

        :param grants: what the group's grants cover: ``is_all``, and ``customer_ids`` (each a ``type_customer``
            grant on the ``knowledge`` type), each through a role reading ``knowledge``; ``role`` the permissions of
            the role every grant binds instead; ``group_absent`` the group has no row (the walk's lookup finds none);
            ``ids_as_text`` the walk answers each id as its text, as the NATS proxy an agent pod reads through does;
            ``customer`` the caller's membership edge, the group and the role each name that customer (a
            customer-scoped chain, the wall's input); ``namespace_grants`` each a grant on a ``customer`` namespace of
            that customer (the customer-admin path), through the role
        :ptype grants: dict[str, Any]
        :param pages: each page read's rows, in turn
        :ptype pages: list[list[dict[str, Any]]]
        """
        self.grants = grants
        self.pages = list(pages)
        self.grant_reads: list[tuple[str, tuple[Any, ...]]] = []
        self.page_reads: list[tuple[str, tuple[Any, ...]]] = []

    def _grant_rows(self) -> list[dict[str, Any]]:
        role = self.grants.get("role", {"knowledge": ["knowledge.read"]})
        rows = [
            {
                "scope_type": "type_customer",
                "scope_customer_id": customer,
                "scope_namespace_type": "knowledge",
                "scope_namespace_id": None,
                "role_id": _ROLE,
                "role_permissions": role,
                "role_customer_id": self.grants.get("customer"),
                "namespace_type": None,
            }
            for customer in self.grants["customer_ids"]
        ]
        rows.extend(
            {
                "scope_type": "namespace",
                "scope_customer_id": None,
                "scope_namespace_type": None,
                "scope_namespace_id": UUID(int=97),
                "role_id": _ROLE,
                "role_permissions": role,
                "role_customer_id": self.grants.get("customer"),
                "namespace_customer_id": customer,
                "namespace_type": "customer",
            }
            for customer in self.grants.get("namespace_grants", [])
        )
        if self.grants["is_all"]:
            rows.append(
                {
                    "scope_type": "all",
                    "scope_customer_id": None,
                    "scope_namespace_type": None,
                    "scope_namespace_id": None,
                    "role_id": _ROLE,
                    "role_permissions": role,
                    "role_customer_id": None,
                    "namespace_type": None,
                }
            )
        return rows

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        """answer the grants' read (the caller's group, nested in none, beside its grants), else the next page.

        :param sql: the statement
        :ptype sql: str
        :param params: its parameters
        :ptype params: Any
        :return: the rows
        :rtype: list[dict[str, Any]]
        """
        if sql.startswith("SELECT version()"):
            # the pager asks once which database it pages, as a pool is asked: a PostgreSQL one
            return [{"v": "PostgreSQL 16.15"}]
        if sql.startswith("WITH RECURSIVE reached"):
            self.grant_reads.append((sql, params))
            # the caller's one membership edge, a platform row, beside each grant of its platform group
            (caller,) = [param for param in params if isinstance(param, UUID)]
            group_row_id = None if self.grants.get("group_absent") else _GROUP
            edge = {
                "member_id": caller,
                "group_id": _GROUP,
                "customer_id": self.grants.get("customer"),
                "group_customer_id": self.grants.get("customer"),
                "group_row_id": group_row_id,
            }
            rows = [{**edge, "namespace_customer_id": None, **grant} for grant in self._grant_rows()]
            if self.grants.get("ids_as_text"):
                # the NATS proxy (an agent pod's L3 pool) answers every uuid column as its text: JSON has no uuid
                rows = [
                    {name: str(value) if isinstance(value, UUID) else value for name, value in row.items()}
                    for row in rows
                ]
            return rows
        self.page_reads.append((sql, params))
        return self.pages.pop(0) if self.pages else []


def _rows(count: int, start: int = 0) -> list[dict[str, Any]]:
    """rows a page returns, each with the sort's columns.

    :param count: how many
    :ptype count: int
    :param start: the first row's number
    :ptype start: int
    :return: the rows
    :rtype: list[dict[str, Any]]
    """
    return [
        {"id": UUID(int=start + index), "date_created": f"2026-11-10T00:00:{start + index:02d}+00:00"}
        for index in range(count)
    ]


def test_the_set_binds_its_customers_and_none_for_every_customer() -> None:
    """``bound`` is the customers, or None for a platform-wide grant; ``sees_none`` only for no customer at all."""
    customer = uuid4()
    assert VisibleCustomers(is_all=False, customer_ids=(customer,)).bound == [customer]
    assert VisibleCustomers(is_all=True, customer_ids=()).bound is None
    assert VisibleCustomers(is_all=False, customer_ids=()).sees_none
    assert not VisibleCustomers(is_all=True, customer_ids=()).sees_none


def test_the_fragment_admits_platform_rows_only_when_asked() -> None:
    """a set's fragment is ``= ANY`` its customers, with ``IS NULL OR`` for platform rows; every customer has none."""
    customer = uuid4()
    visible = VisibleCustomers(is_all=False, customer_ids=(customer,))
    plain = visible.fragment('t."customer_id"')
    shared = visible.fragment('t."customer_id"', platform_rows=True)
    assert plain is not None and plain.sql == 't."customer_id" = ANY($1::uuid[])'
    assert plain.params == ([customer],)
    assert shared is not None and shared.sql == '(t."customer_id" IS NULL OR t."customer_id" = ANY($1::uuid[]))'
    assert VisibleCustomers(is_all=True, customer_ids=()).fragment('t."customer_id"').sql == "TRUE"


def test_the_fragment_is_total_every_row_no_row_or_the_set() -> None:
    """Flips if a fragment is ever None (a literal ``visible=[...]`` could not hold it): a platform-wide grant is
    ``TRUE`` with no parameter, grants covering no customer ``FALSE`` -- or, platform rows seen by all, only those."""
    every = VisibleCustomers(is_all=True, customer_ids=()).fragment('t."customer_id"', platform_rows=True)
    assert (every.sql, every.params) == ("TRUE", ())
    none = VisibleCustomers(is_all=False, customer_ids=())
    assert (none.fragment('t."customer_id"').sql, none.fragment('t."customer_id"').params) == ("FALSE", ())
    shared = none.fragment('t."customer_id"', platform_rows=True)
    assert shared.sql == '(t."customer_id" IS NULL OR t."customer_id" = ANY($1::uuid[]))'
    assert shared.params == ([],)


async def test_the_set_is_read_once_for_the_namespace_type() -> None:
    """the grants are read in one statement from the caller's memberships (bound by the caller), up the groups they
    nest in, beside those groups' grants; a type grant on the listing's namespace type adds its customer, and the
    customers come back sorted."""
    caller = uuid4()
    first, second = UUID(int=2), UUID(int=1)
    conn = _Conn({"is_all": False, "customer_ids": [first, second]}, [])

    visible = await visible_customers(conn, user_id=caller, namespace_type="knowledge")

    assert visible == VisibleCustomers(is_all=False, customer_ids=(second, first))
    ((sql, params),) = conn.grant_reads
    assert '"group_members"' in sql and '"role_assignments"' in sql and '"roles"' in sql and caller in params
    # the caller's own memberships, by the code's literal (Const), not a bound text
    assert "t.\"member_type\" = 'user'" in sql and "user" not in params, (sql, params)


async def test_a_platform_wide_grant_reads_every_customer_but_not_another_users_rows() -> None:
    """every customer: no customer condition; the user column still binds the caller."""
    caller = uuid4()
    conn = _Conn({"is_all": True, "customer_ids": []}, [_rows(2)])

    rows = await visible_rows(
        conn,
        "eval_sets",
        columns=["id", "date_created"],
        user_id=caller,
        namespace_type="knowledge",
        customer_column="customer_id",
        user_column="user_id",
        order=_ORDER,
        page=5,
    )

    assert rows == _rows(2)
    [(sql, params)] = conn.page_reads
    assert "ANY(" not in sql
    assert '(t."user_id" IS NULL OR t."user_id" = $1)' in sql
    assert params == (caller,)
    assert sql.endswith("LIMIT 6")


async def test_a_set_of_customers_admits_platform_rows_and_pages_to_a_short_page() -> None:
    """the customers bind beside platform rows; a full page (page + 1 rows) reads on past its last row until a page
    comes back short."""
    caller, customer = uuid4(), uuid4()
    conn = _Conn({"is_all": False, "customer_ids": [customer]}, [_rows(3), _rows(1, start=3)])

    rows = await visible_rows(
        conn,
        "promotion_requests",
        columns=["id", "date_created"],
        user_id=caller,
        namespace_type="knowledge",
        customer_column="source_customer_id",
        order=_ORDER,
        page=2,
    )

    assert rows == [*_rows(3), *_rows(1, start=3)]
    first_sql, first_params = conn.page_reads[0]
    assert '(t."source_customer_id" IS NULL OR t."source_customer_id" = ANY($1::uuid[]))' in first_sql
    assert "user_id" not in first_sql
    assert first_params == ([customer],)
    second_sql, second_params = conn.page_reads[1]
    assert len(conn.page_reads) == 2
    assert len(second_params) == 3, "the second page binds the last row's two sort values and the customers"
    assert second_params[-1] == [customer]
    assert "ANY($3::uuid[])" in second_sql


async def test_a_grant_through_a_role_acting_nowhere_on_the_type_covers_nothing() -> None:
    """Flips if the set counts a grant whose role grants no action on the listed type: a fleet-wide grant of a narrow
    system role, or of a role with no action at all, made every admin listing fleet-wide (3tears #1276's leak)."""
    roles: list[dict[str, Any]] = [{"system": ["group.read"]}, {}, {"knowledge": []}, {"knowledge": "read"}]
    for role in roles:
        conn = _Conn({"is_all": True, "customer_ids": [uuid4()], "role": role}, [])
        visible = await visible_customers(conn, user_id=uuid4(), namespace_type="knowledge")
        assert visible == VisibleCustomers(is_all=False, customer_ids=()), role


async def test_a_grant_whose_group_has_no_row_covers_nothing() -> None:
    """Flips if the set counts a grant whose group row is absent: the evaluator skips that grant (an unresolved
    group, ``evaluator._walk_assignments``), so a fleet-wide or a type grant held there opens no customer. The left
    join that reads the group answers its customer as None for an absent row and a platform group alike, so the set
    tells them apart by the group's own id."""
    customer = uuid4()
    conn = _Conn({"is_all": True, "customer_ids": [customer], "group_absent": True}, [])
    visible = await visible_customers(conn, user_id=uuid4(), namespace_type="knowledge")
    assert visible == VisibleCustomers(is_all=False, customer_ids=())
    ((sql, _),) = conn.grant_reads
    assert '"group_id" AS "group_row_id"' in sql, sql


async def test_a_wildcard_role_or_one_double_encoded_counts_as_the_evaluator_reads_it() -> None:
    customer = uuid4()
    stored: list[Any] = [{"*": ["read"]}, '{"knowledge": ["knowledge.read"]}', '"{\\"knowledge\\": [\\"read\\"]}"']
    for role in stored:
        conn = _Conn({"is_all": True, "customer_ids": [customer], "role": role}, [])
        visible = await visible_customers(conn, user_id=uuid4(), namespace_type="knowledge")
        assert visible == VisibleCustomers(is_all=True, customer_ids=(customer,)), role


def test_the_role_rule_is_permissions_act_on_narrower_than_the_evaluators() -> None:
    """``permissions_act_on`` reads :meth:`Role.actions_for`'s buckets as the evaluator decodes them, counting an
    action only on its own type (``test_action_types.py`` pins which); for no one type, an action of its own type
    anywhere."""
    reader = decode_role_permissions({"knowledge": ["read"], "tool": [], "skill": "x"})
    assert reader == {"knowledge": frozenset({"read"}), "tool": frozenset()}
    assert permissions_act_on(reader, "knowledge")
    assert not permissions_act_on(reader, "tool")
    assert not permissions_act_on(reader, "skill")
    assert permissions_act_on(reader, None)
    assert permissions_act_on(decode_role_permissions({"*": ["read"]}), "anything")
    assert not permissions_act_on(decode_role_permissions({}), None)
    assert not permissions_act_on(decode_role_permissions({"tool": []}), None)
    assert decode_role_permissions('"{\\"knowledge\\": [\\"read\\"]}"') == {"knowledge": frozenset({"read"})}
    assert decode_role_permissions(None) == {}


async def test_a_walk_answered_through_the_nats_proxy_covers_what_a_direct_pool_does() -> None:
    """Flips if the set compares the walk's ids by type: the NATS proxy an agent pod reads L3 through answers every
    uuid column as its text, while the caller is bound as a :class:`UUID`. Read so, the wall reached no group from
    the caller, every grant counted for nothing, and every agent's knowledge listing saw platform rows alone (3tears
    0.95.0 on cobalt dev and prod: no customer playbook entry or concept reached any agent turn)."""
    caller, first, second = uuid4(), UUID(int=2), UUID(int=1)
    direct = await visible_customers(
        _Conn({"is_all": False, "customer_ids": [first, second]}, []), user_id=caller, namespace_type="knowledge"
    )
    proxied = await visible_customers(
        _Conn({"is_all": False, "customer_ids": [first, second], "ids_as_text": True}, []),
        user_id=caller,
        namespace_type="knowledge",
    )
    assert direct == VisibleCustomers(is_all=False, customer_ids=(second, first))
    assert proxied == direct
    every = await visible_customers(
        _Conn({"is_all": True, "customer_ids": [], "ids_as_text": True}, []), user_id=caller, namespace_type="knowledge"
    )
    assert every == VisibleCustomers(is_all=True, customer_ids=())


async def test_a_customer_scoped_chain_and_a_namespace_grant_read_through_the_proxy_count_as_through_a_direct_pool() -> (
    None
):
    """Flips if any id the wall or the namespace grant compares stays text through the NATS proxy: a membership edge,
    a group and a role each naming the customer (``_CustomerWall``'s inputs), and a grant on the customer's namespace
    through a role acting on it (the customer-admin path) each cover the customer read through the proxy as through
    a direct pool. Each id is the one its own column answers, so leaving any of ``customer_id``,
    ``group_customer_id``, ``role_customer_id`` or ``namespace_customer_id`` text loses the customer."""
    caller, customer = UUID(int=5), UUID(int=7)
    worlds: list[dict[str, Any]] = [
        {"is_all": False, "customer_ids": [customer], "customer": customer},
        {"is_all": False, "customer_ids": [], "namespace_grants": [customer], "role": {"customer": ["customer.read"]}},
        {
            "is_all": False,
            "customer_ids": [],
            "namespace_grants": [customer],
            "role": {"customer": ["customer.read"]},
            "customer": customer,
        },
    ]
    for world in worlds:
        direct = await visible_customers(_Conn(world, []), user_id=caller, namespace_type="knowledge")
        proxied = await visible_customers(
            _Conn({**world, "ids_as_text": True}, []), user_id=caller, namespace_type="knowledge"
        )
        assert direct == VisibleCustomers(is_all=False, customer_ids=(customer,)), world
        assert proxied == direct, world
