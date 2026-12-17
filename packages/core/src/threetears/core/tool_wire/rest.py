"""path-template binding, shared by the outbound and inbound HTTP faces.

one tool, one set of code, reachable over whichever faces its author
declares. three of those faces are booleans on
:class:`~threetears.agent.tools.base_tool.TearsTool` because their address is
derived: the mesh subject, the API operation and the MCP tool name all fall
out of ``mcp_name()``. a REST face cannot be a boolean -- an inbound HTTP
address has to come from somewhere -- so it is declared as a
:class:`RestAffordance`.

**this module ships INERT.** it declares; nothing here serves. no routing, no
OpenAPI document, no cache headers, no dispatch. the Hub builds the serving
half against this published declaration.

REUSE, and what "inbound differs" actually means. the outbound half of this
idea already ships in agent-tools, in
:class:`~threetears.agent.tools.builtin.http_api_tool.HttpOperationDescriptor`:
a frozen dataclass of method + path template whose ``{name}`` placeholders are
derived from the template at construction. that derivation, the placeholder
regex and the query-versus-body method split are lifted here into
:class:`PathTemplateBinding` and both faces now inherit them, so an inbound
declaration cannot drift from the outbound descriptor that already works.

what the inbound half deliberately does NOT inherit, and why:

- **no ``credentials_ref``.** outbound resolves an upstream secret to
  authenticate ITSELF to a third party. inbound is authorized per caller by
  the platform's own ACL; there is no secret to hold, and a field for one
  would invite an inbound tool to carry a bearer token.
- **no ``param_schema``.** outbound carries the schema because the imported
  operation IS the only place it exists. inbound already has one --
  ``mcp_schema().input_schema`` -- and restating it beside the declaration
  would be a second place to say the same thing.
- **no ``name`` / ``version`` / ``description``.** the tool declares those
  through ``mcp_name()`` / ``mcp_version()`` / ``mcp_schema()``.
- **a closed method vocabulary.** outbound must accept whatever verb a
  third-party spec carries (``PROPFIND`` and worse), so
  :class:`HttpOperationDescriptor` stays permissive. inbound is authored in
  this codebase, so an unknown verb is a typo and fails at declaration time.

**location, not just path.** ``mcp_schema().input_schema`` is one flat
object; binding some of its properties to path segments leaves the rest
needing a home, and a GET has no body to put them in. :meth:`RestAffordance.bind`
resolves that with the same constant the outbound tool already uses --
:data:`QUERY_METHODS` -- so the two faces agree on where an argument lives.
header and cookie binding are deliberately absent inbound: inbound headers
carry the platform's own concerns (authorization, correlation), not tool
arguments.

**what is validated here, and what is NOT.** 3tears can check *intra*-tool
coherence and does: the method is in the vocabulary, every ``{name}`` in the
template is a property of the tool's own schema, a declared cache version
parameter actually rides in the URL, and shared cacheability is only claimed
for a method that has a shared-cache story. those fail at class definition or
at registration -- the posture
:class:`~threetears.core.collections.schema_backed.PartitionEnforcementError`
takes, and for the same reason.

3tears CANNOT check *inter*-tool coherence: template collision across pods,
prefix ownership within a customer, or whether a resolved tool has an ingress
principal at all. those need the full ``namespaces`` view, so they
belong to the Hub-side serving shard, which refuses on collision.

**scalar coercion is a known, open gap, and it is NOT closed here.**
:mod:`threetears.agent.tools.coercion` engages only for declared types
``object`` and ``array``; every other field passes through untouched, and
``run`` performs no schema validation. URL segments are always strings, so a
tool declaring ``{"page": {"type": "integer"}}`` would receive ``"5"`` over
REST and ``5`` over a JSON body -- a per-face divergence inside one tool,
which is precisely what "one tool, one set of code" exists to prevent.

The gap is assigned to the SERVING shard, not to this one, deliberately:
widening ``coercion`` to scalars changes the arguments every existing tool
receives on every existing face, and a declaration-only shard that ships
inert must not carry a behaviour change for code nothing has called yet. The
serving shard parses path and query segments against the declared schema
BEFORE dispatch, so the tool's ``execute`` sees the same Python types
whichever face the call arrived on. :meth:`RestAffordance.bind` gives it the
property names to parse; the schema it parses against is
``mcp_schema().input_schema``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from threetears.core.http_cache import (
    CacheClass,
    item_placeholder,
    narrow_cache_class,
    split_gated_scope,
    template_item_param,
)

__all__ = [
    "CACHEABLE_METHODS",
    "MAX_POINTER_AGE_SECONDS",
    "QUERY_METHODS",
    "HttpMethod",
    "ParameterBinding",
    "PathTemplateBinding",
    "RestAffordance",
    "RestAffordanceError",
]

#: a ``{name}`` placeholder inside a path template.
_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")

#: HTTP verbs that carry their non-path arguments as query params rather than
#: a request body. everything else (POST / PUT / PATCH) uses a body. this is
#: the constant the outbound :class:`HttpApiTool` has always split on; the
#: inbound face reuses it rather than inventing a second rule.
QUERY_METHODS: frozenset[str] = frozenset({"GET", "DELETE", "HEAD", "OPTIONS"})

#: verbs whose responses a shared cache may hold. a declaration may only claim
#: something wider than ``PRIVATE`` for one of these -- there is no shared-cache
#: story for a POST, and claiming one is how a mutation gets replayed from an
#: edge.
CACHEABLE_METHODS: frozenset[str] = frozenset({"GET", "HEAD"})

#: the longest a short-lived pointer may be held (:attr:`RestAffordance.cache_max_age`). a pointer is
#: the one unversioned read a shared cache may hold, so it must be short: what it says is wrong for at
#: most this long after the version it names moves on, and nothing purges it sooner.
MAX_POINTER_AGE_SECONDS = 60


class HttpMethod(StrEnum):
    """the closed vocabulary an inbound tool face may declare.

    spelled once, validated at the producer -- the same posture the audit
    vocabulary takes. it covers every member of :data:`QUERY_METHODS`: a
    five-verb list of GET/POST/PUT/PATCH/DELETE would leave HEAD and OPTIONS
    undeclarable while the binding rule still branched on them, making half
    that constant unreachable.

    HEAD and OPTIONS are admitted rather than refused because the serving
    shard has to answer them anyway -- HEAD is a GET without a body and
    OPTIONS is what a browser preflight asks -- and a face that cannot
    declare them forces the server to synthesise an address the author never
    wrote. an OPTIONS declaration does NOT replace CORS preflight handling,
    which is the server's concern and not a tool's.
    """

    GET = "GET"
    POST = "POST"
    PUT = "PUT"
    PATCH = "PATCH"
    DELETE = "DELETE"
    HEAD = "HEAD"
    OPTIONS = "OPTIONS"


class RestAffordanceError(TypeError):
    """raised when a REST declaration is incoherent with its own tool.

    a ``TypeError`` subclass raised at class-definition or registration time,
    mirroring
    :class:`~threetears.core.collections.schema_backed.PartitionEnforcementError`:
    an authored declaration that cannot be served is a programming error, and
    the cheapest place to learn that is where it was written -- not on the
    first request from outside.

    resolution: name only declared schema properties in the path template,
    pick a method from :class:`HttpMethod`, and claim shared cacheability
    only for a method a shared cache may hold.
    """


@dataclass(frozen=True)
class PathTemplateBinding:
    """method plus path template, with ``{name}`` placeholders derived.

    the structure both HTTP faces share. subclasses add what their own
    direction needs and inherit the placeholder derivation, so an inbound
    declaration and an outbound descriptor can never disagree about which
    segments of a template are parameters.

    :ivar method: HTTP verb; subclasses decide how strictly it is policed
    :ivar path_template: request path with ``{name}`` placeholders (e.g.
        ``/surveys/{survey_id}``)
    :ivar path_params: placeholder names extracted from ``path_template``;
        always derived at construction. accepted as a keyword argument for
        compatibility and then ignored, exactly as it was before this base
        class existed -- ``HttpOperationDescriptor`` has declared it since it
        was introduced and has always overwritten whatever was passed. it
        stays accepted rather than becoming ``init=False`` so no existing
        construction site raises ``TypeError``; supplying it has never had an
        effect and still has none
    """

    method: str
    path_template: str
    # keyword-only so subclasses may keep declaring REQUIRED fields after it:
    # a plain defaulted field here would put a default ahead of them and
    # dataclass construction would refuse the subclass outright.
    path_params: frozenset[str] = field(default=frozenset(), kw_only=True)

    def __post_init__(self) -> None:
        """derive ``path_params`` from ``path_template``, discarding any passed value.

        :return: nothing
        :rtype: None
        """
        derived = frozenset(_PLACEHOLDER_RE.findall(self.path_template))
        object.__setattr__(self, "path_params", derived)

    @property
    def binds_remainder_to_query(self) -> bool:
        """whether non-path arguments ride in the query string.

        :return: True when the method carries arguments as query params
        :rtype: bool
        """
        return self.method.upper() in QUERY_METHODS


@dataclass(frozen=True)
class ParameterBinding:
    """where each of a tool's declared properties rides in an HTTP request.

    the three sets partition the tool's ``input_schema`` properties. header
    and cookie locations are deliberately unrepresented inbound: those carry
    the platform's own concerns, not tool arguments.

    :ivar path: properties bound to ``{name}`` segments of the template
    :ivar query: properties bound to the query string
    :ivar body: properties bound to the JSON request body
    """

    path: frozenset[str]
    query: frozenset[str]
    body: frozenset[str]


@dataclass(frozen=True)
class RestAffordance(PathTemplateBinding):
    """a tool's authored declaration that it may be served as a REST resource.

    off by default -- ``TearsTool.face_rest`` is ``None`` until a tool
    authors one, because every face is surface to defend. like the three
    boolean faces it governs *reach* only: ACL still governs authorization,
    and a declared REST resource is per-caller authorized exactly as the mesh
    call to the same tool is.

    :ivar method: HTTP verb; must be a :class:`HttpMethod` member, normalized
        to upper case at construction
    :ivar path_template: request path with ``{name}`` placeholders, each of
        which must name a property of the tool's own ``mcp_schema()``
    :ivar path_params: placeholder names derived from ``path_template``
    :ivar cache: how far a response may travel, as a NARROWING of whatever
        the resolved resource already is. defaults to
        :attr:`~threetears.core.http_cache.CacheClass.INHERIT`; see
        :meth:`resolve_cache_class`
    :ivar cache_version_param: the path placeholder carrying the resource's
        version, when the resource is immutable under that version. naming
        one says "a rebuild is a NEW address, not a purge", which is the only
        cache-invalidation scheme a shared edge honours without a purge API.
        must be one of ``path_params``: an HTTP shared cache keys on URL, so
        a version outside the URL cannot key anything
    :ivar cache_max_age: seconds a shared cache may hold an UNVERSIONED read, for the small pointer
        a client reads to learn the current version (an index naming each scope's epoch). from one
        to :data:`MAX_POINTER_AGE_SECONDS`; never with ``cache_version_param`` (a versioned address
        is immutable, not short-lived), never on a ``PRIVATE`` declaration, and only for a method a
        shared cache may hold. ``None``: an unversioned read stays origin-only
    :ivar scope_node: for an address a shared cache may hold, the namespace node whose child tool
        nodes name the scopes a reader may read (``tools.enr.state``: a reader who can see
        ``tools.enr.state.va.1-0`` may read scope ``va``). The hub issues each reader an edge token
        naming the scopes discovery lists under it, every scope (``*``) when the reader sees every
        node there; ``None`` keeps a token at every scope. A dotted namespace name, no empty segment
    :ivar scope_qualifier_node: with ``scope_node``, a second namespace node whose child tool nodes
        narrow what a reader of a scope may see (``tools.enr.report``: the reports a reader may read in
        the states ``scope_node`` names). A reader who sees every child of it keeps the scopes
        ``scope_node`` names (``va``); any other reader's scopes are qualified by the children it
        sees, ``<scope>.<fingerprint>`` (:func:`threetears.core.http_cache.qualified_scope`), so two
        readers of the same scopes and different children never share a cached answer. ``None``:
        scopes are not qualified. A dotted namespace name, no empty segment; only with ``scope_node``
    :ivar scope_gate_node: with ``scope_node``, a further namespace node whose child tool nodes are gates
        a reader must hold beside its scopes (``tools.app.gate``: a reader who can see
        ``tools.app.gate.s1.1-0`` holds gate ``s1``). The hub puts each gate child the reader sees in its
        edge token as its own part, ``~s1`` (:func:`threetears.core.http_cache.gate_part`), from the same
        discovery listing it reads ``scope_node``'s children from; a tool writes the gate first in a
        URL's scope, ``~s1-va`` (:func:`threetears.core.http_cache.gated_scope`), so the edge admits the
        URL only to a reader of that gate. ``None``: no gate. A dotted namespace name, no empty segment,
        neither of the other two nodes; only with ``scope_node``
    :ivar gate_scope_max_age: with ``scope_gate_node`` and ``cache_max_age``, the seconds a shared cache
        may hold the answer read at a gate's part ALONE (scope ``~s1``, no state part), where the serving
        side purges that address whenever the answer moves. One route serves both a gate's own answer
        (purged) and every scope's (``~s1-va``, which nothing purges and which keep ``cache_max_age``),
        so the hold is per answer, not per route. Honoured only when the serving side says it purges the
        gate's address (:meth:`resolve_cache_max_age`): a serving side that does not, or predates the
        field, holds the gate's answer ``cache_max_age`` like every other, the safe direction. From one
        to :data:`MAX_POINTER_AGE_SECONDS`. ``None``: the gate's answer is held as every other
    :ivar item_param: with ``item_node``, the path placeholder carrying the item a URL reads, so a route
        can be granted per item as well as per scope. Written ``{item}`` in the template as authored; the
        declaration spells that segment ``~{item}`` (:func:`threetears.core.http_cache.item_placeholder`), the
        reserved spelling that marks the route as granted per item wherever its template is read, and which
        a matcher that predates it reads as a literal, never a placeholder, so it serves no item. The edge
        admits the URL only when the reader's token names the item in its ``items`` claim
        (:func:`threetears.core.http_cache.item_admitted`): one address serves every reader of the item and
        nothing of the reader rides in it. One whole segment, not ``cache_version_param``. ``None`` (with
        ``item_node``): no item, exactly as before the field existed; the reserved spelling is then refused
    :ivar item_node: with ``item_param``, the namespace node whose child tool nodes are the items a reader
        may be granted (``tools.app.item``: a reader who can see ``tools.app.item.a-1.1-0`` is granted
        ``a-1``); the hub lists them into the token's claim (:func:`threetears.core.http_cache.items_claim`).
        A dotted namespace name, no empty segment, none of the scope nodes; declared with ``item_param`` or
        not at all
    """

    cache: CacheClass = CacheClass.INHERIT
    cache_version_param: str | None = None
    cache_max_age: int | None = None
    scope_node: str | None = None
    scope_qualifier_node: str | None = None
    scope_gate_node: str | None = None
    item_param: str | None = None
    item_node: str | None = None
    # last, so every positional or keyword construction from before it reads as it did
    gate_scope_max_age: int | None = None

    def __post_init__(self) -> None:
        """normalize the method, then check everything knowable without a schema.

        the schema-dependent half (template placeholders naming real
        properties) needs the tool instance and runs at registration; see
        :meth:`validate_for_schema`.

        :return: nothing
        :rtype: None
        :raises RestAffordanceError: when the method is outside
            :class:`HttpMethod`, when shared cacheability is claimed for a
            method a shared cache may not hold, or when
            ``cache_version_param`` names something absent from the path
        """
        object.__setattr__(self, "method", self.method.upper())
        # before the placeholders are derived: the item segment is spelled reserved first
        self._spell_item()
        super().__post_init__()
        if self.method not in {member.value for member in HttpMethod}:
            msg = (
                f"REST affordance declares method {self.method!r}, which is not in the "
                f"closed vocabulary {sorted(member.value for member in HttpMethod)}"
            )
            raise RestAffordanceError(msg)
        if self.cache is not CacheClass.INHERIT and self.cache is not CacheClass.PRIVATE:
            if self.method not in CACHEABLE_METHODS:
                msg = (
                    f"REST affordance declares cache class {self.cache.value!r} on method "
                    f"{self.method!r}; only {sorted(CACHEABLE_METHODS)} have a shared-cache story"
                )
                raise RestAffordanceError(msg)
        if self.cache_version_param is not None and self.cache_version_param not in self.path_params:
            msg = (
                f"REST affordance names cache_version_param {self.cache_version_param!r}, which is "
                f"not a placeholder in path template {self.path_template!r}; a shared cache keys on "
                "URL, so a version outside the URL cannot key it"
            )
            raise RestAffordanceError(msg)
        self._check_max_age()
        self._check_scope_nodes()
        self._check_gate_scope_max_age()
        self._check_item()

    def _spell_item(self) -> None:
        """write the item placeholder in its reserved spelling, ``~{item}``, and refuse it anywhere else.

        The spelling is built here from ``item_param``, never trusted from the template alone: a route
        declaring ``item_node`` therefore always carries it, and a template carrying it always declares
        ``item_param``. Idempotent, so a declaration read back from its own manifest spells the same.

        :return: nothing
        :rtype: None
        :raises RestAffordanceError: when only one of ``item_param`` and ``item_node`` is declared, the
            placeholder is not exactly one whole segment of the template, or the template carries the
            reserved spelling for anything but ``item_param``
        """
        param, node = self.item_param, self.item_node
        try:
            spelled = template_item_param(self.path_template)
        except ValueError as exc:
            raise RestAffordanceError(f"REST affordance on {self.path_template!r}: {exc}") from exc
        problem: str | None = None
        if (param is None) != (node is None):
            problem = (
                "item_param and item_node are declared together or not at all: the placeholder says where the "
                "item rides in the URL, the node which items a reader may be granted"
            )
        elif spelled is not None and spelled != param:
            problem = (
                f"the template spells {item_placeholder(spelled)!r}, which only a declared item_param may be; "
                f"item_param is {param!r}"
            )
        elif param is not None:
            segments = self.path_template.split("/")
            whole = {f"{{{param}}}", item_placeholder(param)}
            if sum(segment in whole for segment in segments) != 1 or self.path_template.count(f"{{{param}}}") != 1:
                problem = (
                    f"item_param {param!r} is not one whole segment of the path template; the edge reads the "
                    "item from the URL, so it rides in exactly one segment of it"
                )
            else:
                spelled_template = "/".join(item_placeholder(param) if part in whole else part for part in segments)
                object.__setattr__(self, "path_template", spelled_template)
        if problem is not None:
            raise RestAffordanceError(f"REST affordance on {self.path_template!r}: {problem}")

    def _check_item(self) -> None:
        """refuse an item declaration that repeats the version placeholder or a scope node.

        :return: nothing
        :rtype: None
        :raises RestAffordanceError: when the placeholder is the version placeholder, or the node is no
            namespace name or repeats a scope node
        """
        param, node = self.item_param, self.item_node
        problem: str | None = None
        if param is None or node is None:
            problem = None
        elif param == self.cache_version_param:
            problem = f"item_param {param!r} is already the cache_version_param; an item is not a version"
        elif not node or any(not part or part != part.strip() for part in node.split(".")):
            problem = f"item_node {node!r} is not a namespace name (dotted segments, none empty or padded)"
        elif node in (self.scope_node, self.scope_qualifier_node, self.scope_gate_node):
            # one node in two roles would make each child both an item and a scope part (or a gate)
            problem = f"item_node {node!r} is already declared as a scope node; an item node is a node of its own"
        if problem is not None:
            raise RestAffordanceError(f"REST affordance on {self.path_template!r}: {problem}")

    def _check_scope_nodes(self) -> None:
        """refuse a scope, qualifier or gate node that is no namespace name or lacks the scope node it needs.

        :return: nothing
        :rtype: None
        :raises RestAffordanceError: when a node is not a dotted namespace name, the qualifier or gate node
            is declared without ``scope_node``, or the gate node repeats another node
        """
        nodes = (
            ("scope_node", self.scope_node),
            ("scope_qualifier_node", self.scope_qualifier_node),
            ("scope_gate_node", self.scope_gate_node),
        )
        for label, node in nodes:
            if node is not None and (not node or any(not part or part != part.strip() for part in node.split("."))):
                raise RestAffordanceError(
                    f"REST affordance on {self.path_template!r}: {label} {node!r} is not a namespace name "
                    "(dotted segments, none empty or padded)"
                )
        if self.scope_qualifier_node is not None and self.scope_node is None:
            raise RestAffordanceError(
                f"REST affordance on {self.path_template!r}: scope_qualifier_node qualifies the scopes "
                "scope_node names, so it needs a scope_node"
            )
        if self.scope_gate_node is not None and self.scope_node is None:
            raise RestAffordanceError(
                f"REST affordance on {self.path_template!r}: scope_gate_node gates the scopes scope_node "
                "names, so it needs a scope_node"
            )
        # one node in two roles would make each of its children both a state part and a gate part (or a
        # qualifier child): the token could not say which a reader holds it as
        if self.scope_gate_node is not None and self.scope_gate_node in (self.scope_node, self.scope_qualifier_node):
            raise RestAffordanceError(
                f"REST affordance on {self.path_template!r}: scope_gate_node {self.scope_gate_node!r} is already "
                "declared as its scope_node or scope_qualifier_node; a gate node is a node of its own"
            )

    def _check_max_age(self) -> None:
        """refuse a short-lived declaration that contradicts the rest of the declaration.

        :return: nothing
        :rtype: None
        :raises RestAffordanceError: when ``cache_max_age`` is out of range, on a versioned or
            private declaration, or on a method a shared cache may not hold
        """
        age = self.cache_max_age
        problem: str | None = None
        if age is None:
            problem = None
        elif isinstance(age, bool) or not isinstance(age, int) or not 1 <= age <= MAX_POINTER_AGE_SECONDS:
            problem = (
                f"cache_max_age must be whole seconds from 1 to {MAX_POINTER_AGE_SECONDS}, not {age!r}; a "
                "longer-held unversioned copy is one only a purge could correct"
            )
        elif self.cache_version_param is not None:
            problem = (
                f"cache_max_age is declared beside cache_version_param {self.cache_version_param!r}; a "
                "versioned address is immutable, never short-lived"
            )
        elif self.cache is CacheClass.PRIVATE:
            problem = "cache_max_age is declared on a private read, which no shared cache holds at all"
        elif self.method not in CACHEABLE_METHODS:
            problem = (
                f"cache_max_age is declared on method {self.method!r}; only {sorted(CACHEABLE_METHODS)} have a "
                "shared-cache story"
            )
        if problem is not None:
            raise RestAffordanceError(f"REST affordance on {self.path_template!r}: {problem}")

    def _check_gate_scope_max_age(self) -> None:
        """refuse a gate's own hold out of range, or without the gate and the route hold it differs from.

        ``cache_max_age`` is required beside it: it is the hold of every other answer on the route and
        the hold of the gate's own answer wherever the serving side does not purge it, so a route with
        none would hold the gate's answer only where purged and every other answer nowhere, two rules on
        one address. Its own checks (versioned, private, method) then cover this field too.

        :return: nothing
        :rtype: None
        :raises RestAffordanceError: when ``gate_scope_max_age`` is out of range, or declared without
            ``scope_gate_node`` or ``cache_max_age``
        """
        age = self.gate_scope_max_age
        problem: str | None = None
        if age is None:
            problem = None
        elif isinstance(age, bool) or not isinstance(age, int) or not 1 <= age <= MAX_POINTER_AGE_SECONDS:
            problem = f"gate_scope_max_age must be whole seconds from 1 to {MAX_POINTER_AGE_SECONDS}, not {age!r}"
        elif self.scope_gate_node is None:
            problem = "gate_scope_max_age holds the answer at a gate's part alone, so it needs a scope_gate_node"
        elif self.cache_max_age is None:
            problem = (
                "gate_scope_max_age needs cache_max_age: the hold of every other answer on the route, and of "
                "the gate's own wherever the serving side does not purge it"
            )
        if problem is not None:
            raise RestAffordanceError(f"REST affordance on {self.path_template!r}: {problem}")

    def bind(self, input_schema: dict[str, Any]) -> ParameterBinding:
        """split a tool's declared properties into path, query and body.

        placeholders in the template bind to path segments; everything else
        rides in the query string for a :data:`QUERY_METHODS` verb and in the
        JSON body otherwise -- the same split the outbound
        :class:`HttpApiTool` performs, read from the same constant.

        :param input_schema: the tool's ``mcp_schema().input_schema``
        :ptype input_schema: dict[str, Any]
        :return: which properties ride where
        :rtype: ParameterBinding
        """
        properties = frozenset(input_schema.get("properties", {}))
        remainder = properties - self.path_params
        if self.binds_remainder_to_query:
            binding = ParameterBinding(path=self.path_params, query=remainder, body=frozenset())
        else:
            binding = ParameterBinding(path=self.path_params, query=frozenset(), body=remainder)
        return binding

    def validate_for_schema(self, input_schema: dict[str, Any], *, tool_name: str) -> None:
        """check the template against the tool's own declared properties.

        the half of intra-tool coherence that needs the tool: a ``{name}``
        naming a property the tool never declares is an address that can be
        parsed and never dispatched.

        :param input_schema: the tool's ``mcp_schema().input_schema``
        :ptype input_schema: dict[str, Any]
        :param tool_name: namespaced tool name, for the failure message
        :ptype tool_name: str
        :return: nothing
        :rtype: None
        :raises RestAffordanceError: when a placeholder names a property the
            tool's input schema does not declare
        """
        properties = frozenset(input_schema.get("properties", {}))
        missing = self.path_params - properties
        if missing:
            msg = (
                f"tool {tool_name!r} declares REST path template {self.path_template!r} whose "
                f"placeholder(s) {sorted(missing)} are not properties of its own mcp_schema(); "
                f"declared properties are {sorted(properties)}"
            )
            raise RestAffordanceError(msg)

    def resolve_cache_class(self, inherited: CacheClass) -> CacheClass:
        """narrow the resource's own classification by this declaration.

        the ONLY sanctioned way to turn a declaration into an effective cache
        class. a declaration wider than the resource is clamped rather than
        honoured, because a tool REST read is per-caller authorized by
        construction and a class attribute must not be able to publish one to
        a shared edge.

        the caller supplies ``inherited`` because 3tears cannot derive it: it
        comes from the resolved resource namespace and its customer scope,
        which only the serving side holds.

        :param inherited: the resolved resource's own classification
        :ptype inherited: CacheClass
        :return: effective class, never more exposed than ``inherited``
        :rtype: CacheClass
        :raises ValueError: when ``inherited`` is
            :attr:`~threetears.core.http_cache.CacheClass.INHERIT`
        """
        return narrow_cache_class(inherited, self.cache)

    def resolve_cache_max_age(
        self, inherited: CacheClass, *, scope: str | None = None, gate_scope_purged: bool = False
    ) -> int | None:
        """the seconds a shared cache may hold this short-lived pointer, given the resource's own class.

        The sanctioned way to read ``cache_max_age`` and ``gate_scope_max_age``, beside
        :meth:`resolve_cache_class`: a max age is honoured only where the effective class may reach a
        shared cache at all, so a pointer declared ``INHERIT`` over a resource that resolves ``PRIVATE``
        is held nowhere. The answer at a gate's part alone is held ``gate_scope_max_age`` only when the
        caller names that scope and says it purges that address; called as before (no scope), every
        answer is held ``cache_max_age``, exactly as before the field.

        :param inherited: the resolved resource's own classification
        :ptype inherited: CacheClass
        :param scope: the scope the URL reads (its scope segment), or ``None`` when not known
        :ptype scope: str | None
        :param gate_scope_purged: whether the serving side purges the address of the answer at a gate's
            part alone whenever that answer moves
        :ptype gate_scope_purged: bool
        :return: the max age, or ``None`` when the read is not a short-lived shared one
        :rtype: int | None
        """
        effective = self.resolve_cache_class(inherited)
        shared = effective in (CacheClass.PUBLIC, CacheClass.AUTHENTICATED)
        age = self.cache_max_age
        if self.gate_scope_max_age is not None and gate_scope_purged and _gate_part_alone(scope):
            age = self.gate_scope_max_age
        return age if shared else None


def _gate_part_alone(scope: str | None) -> bool:
    """whether a URL's scope is a gate's part and nothing more (``~s1``, never ``~s1-va`` nor ``va``).

    Read by :func:`~threetears.core.http_cache.split_gated_scope`, the one reading of a gated scope;
    a scope it refuses is no gate's part alone.

    :param scope: the URL's scope, or ``None``
    :ptype scope: str | None
    :return: True for a gate's part alone
    :rtype: bool
    """
    alone = False
    if scope is not None:
        try:
            gate, parts = split_gated_scope(scope)
        except ValueError:
            gate, parts = None, ()
        alone = gate is not None and not parts
    return alone
