"""the customers a caller's grants cover, read once: what a listing pages within, instead of an EXISTS a row.

A listing of one entity type used to admit each row through a correlated EXISTS over the caller's grants
(:func:`threetears.agent.acl.caller_visible_customer_clause`), run for every row the page scanned. The customers the
caller can see are resolved once instead, by one statement of keyed lookups: the caller's memberships, the groups
they nest in and those groups' grants (:func:`visible_customers` for the listing's namespace type, the same set the per-row clause
admits), and the page reads its rows by key with ``customer_id = ANY(<those customers>)`` and its
``LIMIT``. A platform-wide grant (``scope_type='all'``) whose role acts on the listed type narrows nothing (its
fragment is ``TRUE``).

**A grant counts only through its role**, by :func:`threetears.agent.acl.types.permissions_act_on`'s rule: the role
binding a grant is read beside it, decoded as the evaluator decodes it (:meth:`threetears.agent.acl.Role.actions_for`),
and a grant whose role grants no action of the type's own where its scope needs one is no grant -- narrower than the
evaluator, which authorizes any action a bucket holds. Read without its role, any assignment at scope
``all`` -- a one-action system role, or a role with no action at all -- made every admin listing fleet-wide (the leak
3tears #1276 closed in :func:`~threetears.agent.acl.caller_visible_customer_clause`, which this set must equal).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from threetears.core.backends.schema_sql import coerce_uuid
from threetears.core.frozen_state import EMPTY, with_entry
from threetears.observe import BuildOnce
from threetears.core.keyed import AnyOf, Const, Fragment, Joined, Sort, keyset_rows, read_reached
from threetears.core.sql_fragments import quote_identifier
from threetears.observe import get_logger

from threetears.agent.acl.rail_paging import GRANTS_OF_GROUP_ORDER, RAIL_PAGE
from threetears.agent.acl.types import MAX_GROUP_MEMBERSHIP_DEPTH, decode_role_permissions, permissions_act_on

__all__ = ["VISIBLE_LIST_PAGE", "VisibleCustomers", "visible_customers", "visible_rows"]

log = get_logger(__name__)

#: the rows one statement of a whole visible listing reads (:func:`visible_rows`)
VISIBLE_LIST_PAGE: Final[int] = 500


@dataclass(frozen=True, slots=True)
class VisibleCustomers:
    """the customers a caller's grants cover for one namespace type: every customer, or these.

    :ivar is_all: a platform-wide grant covers every customer
    :ivar customer_ids: the customers covered, when not every one
    """

    is_all: bool
    customer_ids: tuple[UUID, ...]

    @property
    def bound(self) -> list[UUID] | None:
        """the customers as a statement binds them beside a ``$n::uuid[] IS NULL OR col = ANY($n::uuid[])`` literal:
        None (every row) for a platform-wide grant.

        :return: the customers, or None for every customer
        :rtype: list[UUID] | None
        """
        return None if self.is_all else list(self.customer_ids)

    @property
    def sees_none(self) -> bool:
        """whether the grants cover no customer at all: a listing of customers' rows is empty, unread.

        :return: True when no grant covers any customer
        :rtype: bool
        """
        return not self.is_all and not self.customer_ids

    def fragment(self, column: str, *, platform_rows: bool = False) -> Fragment:
        """the visibility fragment a 3tears keyed read takes for ``column`` (``keyset_page(visible=[...])``).

        Always a fragment, so a listing writes its ``visible=`` as a literal list the no-whole-reads walk reads:
        ``TRUE`` for a platform-wide grant (every row), the customers bound as ``ANY``, or, for grants that cover no
        customer, ``FALSE`` (no row; PostgreSQL plans the constant as a one-time filter and reads nothing) -- unless
        platform-shared rows are seen by every caller, when only those pass.

        :param column: the row's customer column, a TRUSTED identifier as the read aliases it (``t."customer_id"``)
        :ptype column: str
        :param platform_rows: a row with no customer (platform-shared) is seen by every caller
        :ptype platform_rows: bool
        :return: the fragment
        :rtype: Fragment
        """
        if self.is_all:
            return _EVERY_ROW
        if not self.customer_ids and not platform_rows:
            return _NO_ROW
        return Fragment(_within(column, "$1", platform_rows=platform_rows), (list(self.customer_ids),))


#: the fragment every row passes: a platform-wide grant narrows nothing
_EVERY_ROW: Final[Fragment] = Fragment("TRUE", ())

#: the fragment no row passes: grants that cover no customer, where platform rows are not seen by all
_NO_ROW: Final[Fragment] = Fragment("FALSE", ())


def _within(column: str, placeholder: str, *, platform_rows: bool) -> str:
    """``column`` is one of the customers bound at ``placeholder``, or, with ``platform_rows``, no customer.

    :param column: the TRUSTED customer column
    :ptype column: str
    :param placeholder: the customers' placeholder
    :ptype placeholder: str
    :param platform_rows: admit a row with no customer
    :ptype platform_rows: bool
    :return: the condition
    :rtype: str
    """
    within = f"{column} = ANY({placeholder}::uuid[])"
    return f"({column} IS NULL OR {within})" if platform_rows else within


#: the walk's discriminators, fixed by this code and written into its statement as literals (:class:`Const`): bound,
#: PostgreSQL never cached the walk's generic plan (costed 510 against the custom 391) and re-planned it every call,
#: ~75-100 us each, 2.3x the hand-written statement on the exclusive runner (Pace's ruling 2026-11-16).
#: As literals (2026-11-16, local, the speed test 20 runs alone): PostgreSQL 0.99-1.29x the old statement (was
#: 1.43-1.54x locally), YugabyteDB 0.87-0.91x; the plan test test_the_visible_set_caches_its_generic_plan holds it
_USER: Final[Const] = Const("user")
_GROUP: Final[Const] = Const("group")

#: the columns the walk reads off each membership edge: who is in which group, and the customer the row names (the
#: wall's input)
_WALK_COLUMNS: Final[tuple[str, ...]] = ("member_id", "group_id", "customer_id")


def _as_uuid(value: Any) -> Any:
    """``value`` as a :class:`UUID`: one the pool already answered as a UUID (asyncpg's pgproto subclass compares and
    hashes as the stdlib one) or None kept as it is, an id answered as its text read as one (core's ``coerce_uuid``).

    WHY the UUID kept, not handed to ``coerce_uuid``: that copies a pgproto UUID into a stdlib one, which only
    SQLite's binder needs, and the hub's direct pool would pay it on every id of every walk row for a fix only the
    proxy's text needs; the walk is held to twice the old statement by ``test_visible_customers_speed_live``.

    :param value: an id as the pool answered it
    :ptype value: Any
    :return: the id as a UUID, or None
    :rtype: Any
    """
    return value if value is None or isinstance(value, UUID) else coerce_uuid(value)


#: the partitions a group is written in: a grant's group is read by its id in either
_GROUP_SCOPES: Final[tuple[str, ...]] = ("platform", "customer")


#: what each reached group is joined to: its grants, each grant's role and group, and a namespace grant's namespace,
#: each by its key. Built once: the walk's statement is written once a call shape (threetears.core.keyed.read_reached)
_WALK_JOINS: Final[tuple[Joined, ...]] = (
    Joined(
        "role_assignments",
        on={"group_id": "group_id"},
        columns={
            "scope_type": "scope_type",
            "scope_customer_id": "scope_customer_id",
            "scope_namespace_type": "scope_namespace_type",
            "scope_namespace_id": "scope_namespace_id",
            "role_id": "role_id",
        },
        left=True,
    ),
    # the role each grant binds, by its key: a grant counts only where its role acts, and a customer-authored
    # role only on its own customer
    Joined(
        "roles",
        on={"role_id": "role_id"},
        columns={"role_permissions": "permissions", "role_customer_id": "customer_id"},
        left=True,
    ),
    # the granting group, by its key: a customer's group counts only on its own customer, and a grant whose
    # group has no row not at all (its id, beside the customer a platform group and an absent one both leave
    # None). Left, not inner: the edge into a group with no row still carries the walk, as the evaluator's
    # membership walk reads no group row
    Joined(
        "groups",
        on={"group_id": "group_id"},
        by={"row_scope": AnyOf(_GROUP_SCOPES, cast=None)},
        columns={"group_customer_id": "customer_id", "group_row_id": "group_id"},
        left=True,
    ),
    # the grant's namespace, by its key (agent_acl v007: namespace_id alone)
    Joined(
        "namespaces",
        on={"namespace_id": "scope_namespace_id"},
        columns={"namespace_customer_id": "customer_id", "namespace_type": "namespace_type"},
        left=True,
    ),
)


#: whether a role's permissions, as their stored text, act on a type: a pure function of the two, answered once a
#: process rather than once a call. WHY (2026-11-26): decoding the role's JSON and asking it on every call was a fixed
#: cost of Python beside a statement the bar measures against (the reached-CTE it replaced, ~75 us on the pool's
#: PostgreSQL runners), and with the walk's own Python it put the set at 1.63-1.75x of a 2x bar there, 2.0x on a
#: busy run (test_visible_customers_speed_live). A role whose permissions change is new text, so a new key; bounded
#: at 1,024 (role, type) pairs, past which a pair is answered for its call
_ACTS: BuildOnce[tuple[str, str | None], bool] = BuildOnce(cost=lambda _: 1, max_cost=1024)


#: every column of the walk's rows that holds an id, each read as a :class:`UUID` before it is compared
#: (:func:`_ids_as_uuids`): derived from the walk's own columns and each join's, every name ending ``_id``, so a column
#: added to either is read as a UUID with no list to keep in step
_WALK_ID_COLUMNS: Final[tuple[str, ...]] = tuple(
    name
    for name in (*_WALK_COLUMNS, *(alias for join in _WALK_JOINS for alias in join.columns))
    if name.endswith("_id")
)


#: the rows the walk's one statement answers (it asks one more, ``LIMIT``) before the set is read a page at a time
#: instead (:func:`_walk_a_page_at_a_time`): under the L3 rail's row cap, which the NATS proxy an agent pod reads L3
#: through refuses an answer past (``L3AnswerCutError``). WHY: the walk answers a row a grant reached, and a caller
#: reaching more grants than the cap through nested groups (cobalt prod 2026-11-30: ``reports-bundle:14th`` nesting 51
#: ``reports-state:*`` groups of 18 grants each) had their set refused, so every agent knowledge listing of theirs
#: failed (3tears 0.95.0). A caller under it is read in the one statement still (one round trip, the speed test's bar)
_WALK_PAGE: Final[int] = RAIL_PAGE

#: the columns a grant is read with a page at a time: the first join's (role_assignments), its group and its key
_GRANT_COLUMNS: Final[tuple[str, ...]] = ("group_id", "assignment_id", *dict.fromkeys(_WALK_JOINS[0].columns.values()))


def _ids_as_uuids(row: Mapping[str, Any]) -> Mapping[str, Any]:
    """the walk's row with each id read as a :class:`UUID`, whatever pool answered it.

    WHY: the set compares ids -- the caller against each membership edge, each group against the groups the caller
    reaches, each customer against the ones the chain names -- and the caller arrives as a :class:`UUID`. A direct
    asyncpg pool answers a uuid column as one, but the NATS proxy an agent pod reads L3 through answers it as its text
    (JSON has no uuid). Compared as they came, the wall reached no group from the caller, so every grant counted for
    nothing and every agent's knowledge listing saw platform rows alone (3tears 0.95.0, cobalt dev and prod
    2026-11-30: no customer playbook entry or concept reached an agent turn, the hub's own listings unaffected).
    A row whose ids are all UUIDs already (the direct pool's) is returned as it came, uncopied.

    :param row: one row of the walk
    :ptype row: Mapping[str, Any]
    :return: the row, its ids as UUIDs (None kept)
    :rtype: Mapping[str, Any]
    """
    texts = {
        column: _as_uuid(value)
        for column in _WALK_ID_COLUMNS
        if not ((value := row.get(column)) is None or isinstance(value, UUID))
    }
    return {**row, **texts} if texts else row


async def visible_customers(pool: Any, *, user_id: UUID, namespace_type: str | None) -> VisibleCustomers:
    """the customers ``user_id``'s grants cover for ``namespace_type``: the caller's groups and their grants, by key, in
    one statement.

    The same set :func:`threetears.agent.acl.caller_visible_customer_clause` admits a row of for that type, each
    grant through the role it binds (:func:`~threetears.agent.acl.types.permissions_act_on`: an action of the type's
    own, each counted only on its own type): a platform-wide grant whose role acts on the type, a
    ``type_customer`` grant on the type whose role acts on it, or a grant on a namespace of the customer whose role
    acts on that namespace's own type (a customer admin's grant on the customer namespace opens every list of that
    customer; ``{"customer": ["group.read"]}`` there holds an action on groups, and opens nothing). ``namespace_type``
    None (a listing of no one type): a platform-wide grant counts when its role holds an action of its own type
    anywhere, a ``type_customer`` grant when its role acts on the grant's own type; a role with none is no grant
    anywhere. Every grant passes the evaluator's cross-customer wall first (:class:`_CustomerWall`): a membership edge,
    the granting group or the role naming another customer counts for nothing on a customer's namespaces, so a
    customer-B group's grant on customer A's namespace opens nothing, and a fleet-wide grant reached through a
    customer's rows opens that customer alone. The groups
    are the caller's own (its memberships, ``idx_group_members_reverse``) and those they nest in, a level each, to
    :data:`MAX_GROUP_MEMBERSHIP_DEPTH` groups from the caller (the evaluator's walk); each reached group's grants are
    looked up by its key (``idx_role_assignments_group_scope``), and a namespace grant's namespace by its id
    (:func:`~threetears.core.keyed.read_reached` with ``depth`` and ``joins``: the walk capped at the nesting and the
    lookups beside it, one round trip). That statement answers at most :data:`_WALK_PAGE` rows (a row a membership
    edge and grant; the NATS proxy refuses an answer past its cap); a caller reaching more is read a page at a time
    instead, each read keyed and under the cap (:func:`_walk_a_page_at_a_time`), to the same set.

    WHY one statement (2026-11-15, D5): read a level a read and the grants a read more, the set cost 3 round trips
    where the hand-written reached-CTE it replaced cost one: PostgreSQL, 5,000 groups / 20,000 members / 10,000
    grants, a caller in two groups (one nested), best of 30 interleaved: 1.18-1.26 ms against 0.38-0.42 ms
    (scratchpad d5/lat/pg.log). As one capped walk with its lookups, the same world: PostgreSQL 0.55-0.69 ms against
    the old statement's 0.44-0.51 ms (1.23-1.36x), YugabyteDB 1.64-2.09 ms against 1.44-1.82 ms (1.14-1.15x)
    (scratchpad d5/speed2.log, 2026-11-15). The bar is twice the old statement, held by
    ``packages/agent/acl/tests/integration/test_visible_customers_speed_live.py``.

    :param pool: anything with an asyncpg-shaped ``fetch``
    :ptype pool: Any
    :param user_id: the caller
    :ptype user_id: UUID
    :param namespace_type: the namespace type that governs the listed entity: a ``type_customer`` grant adds its
        customer only on that type; None admits one on any type
    :ptype namespace_type: str | None
    :return: the customers
    :rtype: VisibleCustomers
    """
    # cache-bypass: the caller's memberships, the groups they nest in, and every reached group's grants, by key, in one
    # statement while its answer stays under the rail's cap (_WALK_PAGE: the why)
    walked = await read_reached(
        pool,
        "group_members",
        start={"member_type": _USER, "member_id": user_id},
        on="member_id",
        to="group_id",
        by={"member_type": _GROUP},
        columns=_WALK_COLUMNS,
        depth=MAX_GROUP_MEMBERSHIP_DEPTH,
        joins=_WALK_JOINS,
        limit=_WALK_PAGE + 1,
    )
    edges: Sequence[Mapping[str, Any]]
    grants: Sequence[Mapping[str, Any]]
    if len(walked) <= _WALK_PAGE:
        # one caller's grants, function-local: each id read as a UUID, as the caller is (_ids_as_uuids says why); each
        # row is a membership edge (the wall's input) beside a grant of its group
        edges = grants = [_ids_as_uuids(row) for row in walked]
    else:
        # the answer was cut at the LIMIT: the same edges and grants, read a page at a time
        log.info(
            "visible customers: the caller's walk passed the L3 rail's cap; reading it a page at a time",
            extra={"extra_data": {"user_id": f"{user_id}", "page": _WALK_PAGE}},
        )
        edges, grants = await _walk_a_page_at_a_time(pool, user_id)
    wall = _CustomerWall(_as_uuid(user_id), edges)

    def acts(raw: Any, on_type: str | None) -> bool:
        if not isinstance(raw, str):
            return permissions_act_on(decode_role_permissions(raw), on_type)
        return _ACTS.get((raw, on_type), lambda: permissions_act_on(decode_role_permissions(raw), on_type))

    is_all = False
    customers: set[UUID] = set()
    for row in grants:
        scope = row["scope_type"]
        if scope is None:
            continue
        permissions = row["role_permissions"]
        if scope == "all":
            if acts(permissions, namespace_type):
                if wall.passes(row, None):
                    is_all = True
                else:
                    customers.update(c for c in wall.named(row) if wall.passes(row, c))
        elif scope == "type_customer":
            granted = row["scope_namespace_type"]
            if (
                row["scope_customer_id"] is not None
                and granted is not None
                and (namespace_type is None or granted == namespace_type)
                and acts(permissions, granted)
                and wall.passes(row, row["scope_customer_id"])
            ):
                customers.add(row["scope_customer_id"])
        elif scope == "namespace":
            if (
                row["namespace_customer_id"] is not None
                and acts(permissions, row["namespace_type"])
                and wall.passes(row, row["namespace_customer_id"])
            ):
                customers.add(row["namespace_customer_id"])
    return VisibleCustomers(is_all=is_all, customer_ids=tuple(sorted(customers, key=str)))


async def _walk_a_page_at_a_time(pool: Any, user_id: UUID) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    """the walk :func:`visible_customers` reads in one statement, for a caller whose answer passes the rail's cap
    (:data:`_WALK_PAGE`): the caller's membership edges alone (groups, never grants: the recursive part, small), then
    the reached groups' grants a page at a time by key (:func:`~threetears.core.keyed.keyset_rows`,
    idx_role_assignments_group_scope), then each grant's role, granting group and namespace by id, a page at a time:
    every statement's answer under the cap, each read keyed, none re-walking the tree.

    The grants answer as the one statement's rows do, less the edge: each grant beside its group's id, its role's
    permissions and customer, the granting group's customer and id (None when the group has no row: in either
    partition) and a namespace grant's namespace's customer and type, each id read as a :class:`UUID`
    (:func:`_ids_as_uuids`). A group with no grant answers no row here (the one statement's ``LEFT`` join answers it
    once, every grant column None, which the set skips alike).

    WHY a page at a time and not the one statement paged (2026-11-30): the statement's answer is one row an edge and
    grant, and a page past a place in it re-runs the walk and every grant lookup past that place, sorted, each page:
    the reads grow with the square of the grants. Here each grant is read once.

    :param pool: anything with an asyncpg-shaped ``fetch``
    :ptype pool: Any
    :param user_id: the caller
    :ptype user_id: UUID
    :return: the membership edges, and the grants
    :rtype: tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]
    """
    # cache-bypass: the caller's memberships and the groups they nest in, by key, to the configured nesting: one row
    # an edge, no grant beside it
    edges = [
        _ids_as_uuids(row)
        for row in await read_reached(
            pool,
            "group_members",
            start={"member_type": _USER, "member_id": user_id},
            on="member_id",
            to="group_id",
            by={"member_type": _GROUP},
            columns=_WALK_COLUMNS,
            depth=MAX_GROUP_MEMBERSHIP_DEPTH,
        )
    ]
    groups = sorted({edge["group_id"] for edge in edges}, key=str)
    if not groups:
        return edges, []
    # cache-bypass: every reached group's grants, a page at a time in idx_role_assignments_group_scope's order
    assigned = [
        _ids_as_uuids(row)
        for row in await keyset_rows(
            pool,
            "role_assignments",
            columns=_GRANT_COLUMNS,
            by={"group_id": AnyOf(groups, cast="uuid")},
            order=GRANTS_OF_GROUP_ORDER,
            page=_WALK_PAGE,
        )
    ]
    role_ids = sorted({row["role_id"] for row in assigned if row["role_id"] is not None}, key=str)
    namespace_ids = sorted(
        {row["scope_namespace_id"] for row in assigned if row["scope_namespace_id"] is not None}, key=str
    )
    # function-local lookups, each id read as a UUID: what the one statement's lateral joins find by key
    roles: dict[UUID, Mapping[str, Any]] = {}
    if role_ids:
        # cache-bypass: each grant's role, by its key, a page at a time
        for row in await keyset_rows(
            pool,
            "roles",
            columns=("role_id", "permissions", "customer_id"),
            by={"role_id": AnyOf(role_ids, cast="uuid")},
            order=(Sort("role_id", "uuid"),),
            page=_WALK_PAGE,
        ):
            roles[_as_uuid(row["role_id"])] = row
    granting: dict[UUID, list[Mapping[str, Any]]] = {}
    # cache-bypass: each granting group, by its key in either partition, a page at a time
    for row in await keyset_rows(
        pool,
        "groups",
        columns=("group_id", "customer_id", "row_scope"),
        by={"row_scope": AnyOf(_GROUP_SCOPES, cast=None), "group_id": AnyOf(groups, cast="uuid")},
        order=(Sort("group_id", "uuid"), Sort("row_scope")),
        page=_WALK_PAGE,
    ):
        granting.setdefault(_as_uuid(row["group_id"]), []).append(row)
    namespaces: dict[UUID, Mapping[str, Any]] = {}
    if namespace_ids:
        # cache-bypass: each namespace grant's namespace, by its key, a page at a time
        for row in await keyset_rows(
            pool,
            "namespaces",
            columns=("namespace_id", "customer_id", "namespace_type"),
            by={"namespace_id": AnyOf(namespace_ids, cast="uuid")},
            order=(Sort("namespace_id", "uuid"),),
            page=_WALK_PAGE,
        ):
            namespaces[_as_uuid(row["namespace_id"])] = row
    grants: list[Mapping[str, Any]] = []
    for grant in assigned:
        role = roles.get(grant["role_id"]) if grant["role_id"] is not None else None
        namespace = namespaces.get(grant["scope_namespace_id"]) if grant["scope_namespace_id"] is not None else None
        joined = {
            "group_id": grant["group_id"],
            **{name: grant[column] for name, column in _WALK_JOINS[0].columns.items()},
            "role_permissions": None if role is None else role["permissions"],
            "role_customer_id": None if role is None else role["customer_id"],
            "namespace_customer_id": None if namespace is None else namespace["customer_id"],
            "namespace_type": None if namespace is None else namespace["namespace_type"],
        }
        # a group in both partitions answers once for each, as the one statement's lookup does; none: no group row
        found: Sequence[Mapping[str, Any] | None] = granting.get(grant["group_id"]) or (None,)
        for group in found:
            grants.append(
                _ids_as_uuids(
                    {
                        **joined,
                        "group_customer_id": None if group is None else group["customer_id"],
                        "group_row_id": None if group is None else group["group_id"],
                    }
                )
            )
    return edges, grants


class _CustomerWall:
    """the evaluator's cross-customer wall over the walk's rows: which customers' namespaces a reached grant counts on.

    The evaluator drops, against a namespace of customer X, every membership edge naming a customer other than X (on
    the caller's own row and each nesting edge: ``evaluator._filter_memberships``), a granting group naming one, and a
    customer-authored role naming one (``evaluator._walk_assignments``); a row naming no customer passes everywhere.
    A grant counts on X when its group is reached from the caller through edges X admits, at most
    :data:`MAX_GROUP_MEMBERSHIP_DEPTH` groups up as the evaluator walks, and its group and role X admits too. Checked
    for X None (a platform namespace: every row a platform row), a grant counts on every customer.

    A grant whose group row is absent counts nowhere, as the evaluator skips a grant whose group it cannot resolve;
    the schema's foreign key from ``role_assignments`` to ``groups`` forbids the state, and the wall does not lean on
    it. The edges into such a group still carry the walk: the evaluator's membership walk reads no group row.
    """

    def __init__(self, user_id: UUID, rows: Sequence[Mapping[str, Any]]) -> None:
        """index the walk's membership edges by member.

        :param user_id: the caller, the walk's first member
        :ptype user_id: UUID
        :param rows: the walk's rows, each a membership edge beside a grant of its group
        :ptype rows: Sequence[Mapping[str, Any]]
        """
        self._user_id = user_id
        self._edges: dict[UUID, set[tuple[UUID, UUID | None]]] = {}
        for row in rows:
            self._edges.setdefault(row["member_id"], set()).add((row["group_id"], row["customer_id"]))
        #: the customers some edge names: an edge naming none admits every customer, so a customer no edge names is
        #: reached as a platform namespace is (None), and its walk is shared rather than walked again a customer
        self._named: frozenset[UUID] = frozenset(
            named for links in self._edges.values() for _, named in links if named is not None
        )
        # one per customer the call meets: a small snapshot, replaced whole
        self._reached: Mapping[UUID | None, frozenset[UUID]] = EMPTY

    def _reached_for(self, customer: UUID | None) -> frozenset[UUID]:
        """the groups the caller reaches through edges that admit ``customer``.

        :param customer: the namespace's customer, or None for a platform namespace
        :ptype customer: UUID | None
        :return: the groups
        :rtype: frozenset[UUID]
        """
        if customer not in self._named:
            customer = None
        if customer not in self._reached:
            reached: set[UUID] = set()
            frontier: set[UUID] = {self._user_id}
            for _ in range(MAX_GROUP_MEMBERSHIP_DEPTH):
                admitted = {
                    group
                    for member in frontier
                    for group, named in self._edges.get(member, ())
                    if named is None or named == customer
                }
                frontier = admitted - reached
                reached |= frontier
            self._reached = with_entry(self._reached, customer, frozenset(reached))
        return self._reached[customer]

    def passes(self, row: Mapping[str, Any], customer: UUID | None) -> bool:
        """whether the grant on ``row`` counts on a namespace of ``customer``.

        :param row: a walk row holding a grant
        :ptype row: Mapping[str, Any]
        :param customer: the namespace's customer, or None for a platform namespace
        :ptype customer: UUID | None
        :return: whether the wall lets it through
        :rtype: bool
        """
        return (
            row["group_row_id"] is not None
            and row["group_id"] in self._reached_for(customer)
            and row["group_customer_id"] in (None, customer)
            and row["role_customer_id"] in (None, customer)
        )

    def named(self, row: Mapping[str, Any]) -> set[UUID]:
        """every customer a fleet-wide grant on ``row`` can count on short of every customer: one some row of its chain
        names (a customer no row names is refused by the row naming another).

        :param row: a walk row holding a grant
        :ptype row: Mapping[str, Any]
        :return: the customers
        :rtype: set[UUID]
        """
        own = {row["group_customer_id"], row["role_customer_id"]} - {None}
        return set(self._named) | own


async def visible_rows(
    conn: Any,
    table: str,
    *,
    columns: Sequence[str],
    user_id: UUID,
    namespace_type: str,
    customer_column: str,
    order: Sequence[Sort],
    user_column: str | None = None,
    where: Sequence[Fragment] = (),
    page: int = VISIBLE_LIST_PAGE,
) -> list[dict[str, Any]]:
    """every row of ``table`` the caller sees, in ``order``: a whole listing read a page at a time, by key.

    The caller's customers are read once (:func:`visible_customers`); the rows are then read page after page through
    :func:`threetears.core.keyed.keyset_rows`, each statement one page of ``page`` rows past the last one's row,
    filtered on those customers. A platform row (no customer) is seen by every caller, as
    :func:`threetears.agent.acl.customer_scope_visibility_clause` admits it. With ``user_column``, a row owned by
    another user is not seen, whatever the grant (:func:`threetears.agent.acl.three_scope_visibility_clause`'s
    privacy half).

    :param conn: anything with an asyncpg-shaped ``fetch`` and ``fetchrow``
    :ptype conn: Any
    :param table: the table, a TRUSTED identifier
    :ptype table: str
    :param columns: the columns read, TRUSTED identifiers, each sort column among them
    :ptype columns: Sequence[str]
    :param user_id: the caller
    :ptype user_id: UUID
    :param namespace_type: the namespace type that governs the listed entity
    :ptype namespace_type: str
    :param customer_column: the row's customer column, a TRUSTED identifier
    :ptype customer_column: str
    :param order: the sort, its last column the key (unique), as :func:`~threetears.core.keyed.keyset_page` takes it
    :ptype order: Sequence[Sort]
    :param user_column: the row's owning-user column, when a user's own rows are private to them
    :ptype user_column: str | None
    :param where: the listing's own filters, as :func:`~threetears.core.keyed.keyset_page` takes them
    :ptype where: Sequence[Fragment]
    :param page: the rows a statement reads
    :ptype page: int
    :return: the rows, in ``order``
    :rtype: list[dict[str, Any]]
    """
    visible = await visible_customers(conn, user_id=user_id, namespace_type=namespace_type)
    clauses: list[Fragment] = [visible.fragment(f"t.{quote_identifier(customer_column)}", platform_rows=True)]
    if user_column is not None:
        owner = f"t.{quote_identifier(user_column)}"
        clauses.append(Fragment(f"({owner} IS NULL OR {owner} = $1)", (user_id,)))
    return await keyset_rows(
        conn,
        table,
        columns=columns,
        by={},
        order=order,
        page=page,
        visible=clauses,
        where=where,
    )
