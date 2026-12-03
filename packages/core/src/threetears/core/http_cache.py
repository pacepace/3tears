"""how far out an HTTP response may travel, as ONE vocabulary.

this enum was born in ``threetears.datasources.geo_config`` under the name
``CacheClassConfig``, serving map tiles only. it is promoted here because a
second consumer arrived -- the inbound REST affordance a tool may declare
(:mod:`threetears.agent.tools.http_operation`) -- and neither package may
import the other. ``threetears.datasources`` re-exports the name it used to
own, so the geo declaration surface is unchanged; there is one enum object
with two names, not two vocabularies.

the rule the vocabulary exists to encode, restated:

**cacheability is derived from the resource's own classification and may be
narrowed by a declaration, never widened.** a free-standing "this is
cacheable" flag beside an already-recorded sensitivity is a second place to
say the same thing, and the two drift; widening is how a per-caller
authorized response reaches a shared edge cache it was never cleared for.
:func:`narrow_cache_class` is that rule as a function, and it is the only
sanctioned way to turn an inherited class plus a declaration into an
effective one.

what the three resolved classes mean at an HTTP shared cache, which keys on
URL plus ``Vary`` and CANNOT key on a bearer token:

- ``PUBLIC`` -- the response genuinely does not vary by caller. shared-edge
  cacheable with no check on the way in.
- ``AUTHENTICATED`` -- shared-edge cacheable, but the edge verifies a token
  before serving. the directives match ``public``; the difference is the
  check, not the headers.
- ``PRIVATE`` -- origin only. renders ``private, no-store``, and is what an
  unrecognised classification falls back to.

a resource that varies by tenant is therefore either origin-only or carries
its tenant in the path -- there is no third option, because the tenant is
not in the cache key otherwise.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from enum import StrEnum
from typing import Final

from threetears.observe import get_logger

__all__ = [
    "EVERY_SCOPE_PART",
    "ITEMS_CLAIM",
    "ITEM_SCOPES_CLAIM",
    "SCOPE_GATE_MARKER",
    "SCOPE_PART_SEPARATOR",
    "SCOPE_QUALIFIER_SEPARATOR",
    "CacheClass",
    "every_scope_granted",
    "gate_part",
    "gated_scope",
    "item_admitted",
    "item_placeholder",
    "items_claim",
    "narrow_cache_class",
    "qualified_scope",
    "scope_qualifier",
    "split_gated_scope",
    "template_item_param",
]

#: what joins a URL's scope parts (``tn-va``). The edge admits a URL only when every part is one of
#: its token's scopes, so a part may never carry it
SCOPE_PART_SEPARATOR: Final = "-"

#: what joins a scope to its qualifier in a URL and an edge token (``va.3f9a1c2b7e04``): never the
#: ``-`` that joins a URL's scopes, and never a character a namespace segment carries
SCOPE_QUALIFIER_SEPARATOR: Final = "."

#: what leads a gate part (``~s1``): a child of a REST affordance's ``scope_gate_node``, as one part of a
#: scope. ``~`` because it is unreserved in a URL (RFC 3986), so it reaches the edge as written, never
#: percent-encoded; it is neither separator; and no state part (a namespace segment) nor qualifier (hex)
#: ever starts with it, so a gate part cannot be read as either
SCOPE_GATE_MARKER: Final = "~"

#: what a gate child may be spelled with: it rides in a URL as one part, so never either separator, the
#: marker, a ``/`` or a space. Narrower than a namespace segment on purpose: a child outside it names no
#: gate, which the hub skips, rather than a part the edge would split wrong
_GATE_CHILD: Final = re.compile(r"[A-Za-z0-9_]+")

#: hex characters of the qualifier's digest: 48 bits, far past any count of distinct child sets
_QUALIFIER_HEX: Final = 12

#: the scope part standing for EVERY child of a route's ``scope_node``: the every-scope cut's address part
#: (``~A-~~all``). The hub grants it only to a reader whose scopes cover every child
#: (:func:`every_scope_granted`). Why this spelling is safe with no change to the edge's scope check (every
#: ``-``-joined part of a URL's scope must be one of the token's scopes, ``*`` admitting any):
#:
#: - it is one part: no :data:`SCOPE_PART_SEPARATOR`, so the edge looks it up whole, and only a token that
#:   holds it (or ``*``, which a reader of every scope already holds) admits it;
#: - no scope part can be it: it leads with :data:`SCOPE_GATE_MARKER`, which no scope part carries (the
#:   hub's ``scopes_under`` drops a namespace child that starts with it, and :func:`gated_scope` refuses one);
#:   a qualified part (``va.<hex>``) leads with its scope;
#: - no gate part can be it: a gate part is the marker then ``[A-Za-z0-9_]+`` (:func:`gate_part`), and its
#:   second character is the marker again;
#: - it is not ``all``, the name every token but ``*`` already refuses: a namespace child could be named
#:   ``all``, and the hub would then grant it as an ordinary scope;
#: - every character is unreserved in a URL (RFC 3986), so it reaches the edge as written, never
#:   percent-encoded.
EVERY_SCOPE_PART: Final = f"{SCOPE_GATE_MARKER}{SCOPE_GATE_MARKER}all"

#: the edge token claim naming the items a reader is granted, so a route can be granted per item as well as
#: per scope: a sorted JSON list of item ids, each as the hub's discovery lists it beneath a route's
#: ``item_node`` (:func:`items_claim`). A claim of its own, never scope parts, because item ids may carry
#: ``-`` (``a-1``), the very :data:`SCOPE_PART_SEPARATOR` the edge splits a scope on
ITEMS_CLAIM: Final = "items"

#: the edge token claim holding the reader's second list of scopes, beside ``scopes``: a route granted per item
#: (its template spells :func:`item_placeholder`) reads the URL's scope from this list alone, beside the
#: :data:`ITEMS_CLAIM` check (:func:`item_admitted`), and every other route reads ``scopes`` alone. A token without
#: it is refused on such a route at any scope (fail closed: a token minted before the list existed). Two lists
#: because one flat list, intersected over both kinds of route, opened other items' answers on the routes that
#: qualify their scopes by item instead (the hub's ``cache_token.ITEM_SCOPES_CLAIM``, owner 2026-12-03). Held to the
#: shared vectors' ``item_scope_cases`` (``item_access_cases``)
ITEM_SCOPES_CLAIM: Final = "item_scopes"

#: what an item id may be spelled with: one URL segment, every character unreserved (RFC 3986), so the
#: segment the edge reads is the id as granted, never a percent-encoding of it. ``-`` is allowed, unlike in
#: a scope part, because an item is compared whole, never split
_ITEM_ID: Final = re.compile(r"[A-Za-z0-9_-]+")

#: what leads the item placeholder's reserved spelling in a route template: ``~{item}``. Today's matchers
#: (the hub's ``rest_routes._placeholder_name`` and the cache Worker's ``matchesRoute``) take a segment as a
#: placeholder only when it starts with ``{`` and ends with ``}``, so to them this segment is a literal
#: and binds no item; and a literal holding ``{`` never equals a segment of a URL the edge reads, which
#: percent-encodes ``{`` (WHATWG URL path percent-encode set)
_ITEM_MARK: Final = "~"

#: one template segment in the reserved spelling, capturing the placeholder's name
_ITEM_SEGMENT: Final = re.compile(re.escape(_ITEM_MARK) + r"\{([^{}]+)\}")


def scope_qualifier(children: Iterable[str]) -> str:
    """the fingerprint of a reader's children beneath a REST affordance's ``scope_qualifier_node``.

    The hub, filling an edge token, and a tool, building a cache URL, each compute it from the
    children the same discovery lists, so the two name one scope. Order and repeats do not change it.

    :param children: the child segments the reader sees (report ids)
    :ptype children: Iterable[str]
    :return: twelve lower-case hex characters
    :rtype: str
    """
    joined = ",".join(sorted(set(children)))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:_QUALIFIER_HEX]


def qualified_scope(scope: str, qualifier: str | None) -> str:
    """a scope as a reader with ``qualifier`` reads it: unchanged when the reader sees every child.

    :param scope: the scope ``scope_node`` names (``va``)
    :ptype scope: str
    :param qualifier: :func:`scope_qualifier` of the reader's children, or ``None`` when the reader sees
        every child of the qualifier node
    :ptype qualifier: str | None
    :return: ``va``, or ``va.3f9a1c2b7e04``
    :rtype: str
    """
    return scope if qualifier is None else f"{scope}{SCOPE_QUALIFIER_SEPARATOR}{qualifier}"


def gate_part(child: str) -> str:
    """the scope part naming ``child`` beneath a REST affordance's ``scope_gate_node``: ``~s1``.

    The hub puts it in a reader's edge token for each gate child the reader sees, and a tool writes it
    as the first part of a gated scope (:func:`gated_scope`), so the edge admits the URL only to a
    reader of that child.

    :param child: the child segment beneath the gate node (``s1``)
    :ptype child: str
    :return: the marker, then the child
    :rtype: str
    :raises ValueError: when ``child`` cannot ride in a URL as one part (empty, or carrying a
        separator, the marker, a ``/`` or a space)
    """
    if not _GATE_CHILD.fullmatch(child):
        raise ValueError(
            f"{child!r} names no gate a scope can carry: a gate child is letters, digits and '_' only, "
            f"never {SCOPE_PART_SEPARATOR!r}, {SCOPE_QUALIFIER_SEPARATOR!r} or {SCOPE_GATE_MARKER!r}"
        )
    return f"{SCOPE_GATE_MARKER}{child}"


def gated_scope(gate: str | None, parts: Iterable[str]) -> str:
    """a URL's scope: the gate part first, when there is a gate, then the state parts.

    ``gated_scope("s1", ["tn", "va.3f9a1c2b7e04"])`` is ``~s1-tn-va.3f9a1c2b7e04``;
    ``gated_scope(None, ["tn", "va"])`` is ``tn-va``, the scope as spelled before gates.
    :func:`split_gated_scope` reads it back. The every-scope cut's one part is :data:`EVERY_SCOPE_PART`:
    ``gated_scope("s1", [EVERY_SCOPE_PART])`` is ``~s1-~~all``.

    :param gate: the gate child (``s1``), or ``None`` for an ungated scope
    :ptype gate: str | None
    :param parts: the state parts, each as :func:`qualified_scope` spells it
    :ptype parts: Iterable[str]
    :return: the scope
    :rtype: str
    :raises ValueError: when ``gate`` names no gate (:func:`gate_part`), a state part is empty, carries
        :data:`SCOPE_PART_SEPARATOR` or :data:`SCOPE_GATE_MARKER` (other than :data:`EVERY_SCOPE_PART`), the
        every-scope part is not the only part after the gate, or the scope names nothing
    """
    spelled = [] if gate is None else [gate_part(gate)]
    listed = list(parts)
    for part in listed:
        if part == EVERY_SCOPE_PART:
            # the every-scope cut: one part standing for every scope, never beside a scope it already covers
            if len(listed) != 1:
                raise ValueError(f"{EVERY_SCOPE_PART!r} stands for every scope, so it is the only part after the gate")
        # a marker anywhere in a state part would let it pass for, or hide, a gate part
        elif not part or SCOPE_PART_SEPARATOR in part or SCOPE_GATE_MARKER in part:
            raise ValueError(
                f"{part!r} is no state part a scope can carry: empty, or carrying {SCOPE_PART_SEPARATOR!r} "
                f"or {SCOPE_GATE_MARKER!r}"
            )
        spelled.append(part)
    if not spelled:
        raise ValueError("a scope with no gate and no state part names nothing")
    return SCOPE_PART_SEPARATOR.join(spelled)


def split_gated_scope(scope: str) -> tuple[str | None, tuple[str, ...]]:
    """a URL's scope read back into its gate child and its state parts: :func:`gated_scope` undone.

    Only the first part may be a gate part, so a scope names at most one gate. ``~s1-tn-va`` is
    ``("s1", ("tn", "va"))``; ``tn-va`` is ``(None, ("tn", "va"))``; the every-scope cut ``~s1-~~all`` is
    ``("s1", ("~~all",))`` and ``~~all`` alone is ``(None, ("~~all",))`` (:data:`EVERY_SCOPE_PART`).

    :param scope: the scope a URL names
    :ptype scope: str
    :return: the gate child, or ``None``, and the state parts in URL order
    :rtype: tuple[str | None, tuple[str, ...]]
    :raises ValueError: when the scope is not spelled by :func:`gated_scope`: an empty part, a gate
        part after the first, or a gate part naming no gate
    """
    pieces = scope.split(SCOPE_PART_SEPARATOR)
    gate: str | None = None
    if pieces[0].startswith(SCOPE_GATE_MARKER) and pieces[0] != EVERY_SCOPE_PART:
        gate = pieces[0][len(SCOPE_GATE_MARKER) :]
        pieces = pieces[1:]
    parts = tuple(pieces)
    # spelling it again checks the gate and every state part by the one rule gated_scope holds, so the
    # two never disagree on what a well-spelled scope is; it raises on any part that rule refuses
    gated_scope(gate, parts)
    return gate, parts


def every_scope_granted(scopes: Iterable[str], every: Iterable[str]) -> bool:
    """whether a reader of ``scopes`` is granted :data:`EVERY_SCOPE_PART`: it holds every child of the scope node.

    The hub decides the grant by it when it fills an edge token, from the same discovery that names the
    reader's scopes: ``scopes`` the children it lists for the reader, ``every`` the children registered
    beneath the route's ``scope_node``. A node with no child yet grants nothing, so the every-scope cut is
    never opened by an empty comparison.

    :param scopes: the scope parts the reader holds (``va``, ``tn``)
    :ptype scopes: Iterable[str]
    :param every: every scope part beneath the node
    :ptype every: Iterable[str]
    :return: whether the reader holds every one of them
    :rtype: bool
    :raises ValueError: when ``every`` names a part that leads with :data:`SCOPE_GATE_MARKER` (a gate part,
        or the every-scope part itself): no scope is spelled so, and the full set must be scopes alone
    """
    full = frozenset(every)
    stray = sorted(part for part in full if part.startswith(SCOPE_GATE_MARKER))
    if stray:
        raise ValueError(
            f"{stray!r} are no scopes: a scope part never leads with {SCOPE_GATE_MARKER!r}, which gate parts "
            f"and {EVERY_SCOPE_PART!r} do"
        )
    return bool(full) and full <= frozenset(scopes)


def item_placeholder(param: str) -> str:
    """the reserved spelling of an item placeholder in a route template: ``~{item}`` for ``item``.

    :class:`~threetears.core.tool_wire.rest.RestAffordance` writes it from its ``item_param``, so a route is
    granted per item exactly when its template says so, whichever hub minted the token that reads it.

    :param param: the placeholder's name
    :ptype param: str
    :return: the segment
    :rtype: str
    """
    return f"{_ITEM_MARK}{{{param}}}"


def template_item_param(path_template: str) -> str | None:
    """the item placeholder a route template declares in the reserved spelling, or ``None``.

    ``/x/{customer}/{scope}/~{item}/rows`` declares ``item``; ``/x/{customer}/{scope}/{item}/rows`` declares
    none: a plain placeholder is never an item, whatever it is named.

    :param path_template: the route's template
    :ptype path_template: str
    :return: the placeholder's name, or ``None``
    :rtype: str | None
    :raises ValueError: when the template spells more than one item segment
    """
    names = [found[1] for part in path_template.split("/") if (found := _ITEM_SEGMENT.fullmatch(part))]
    if len(names) > 1:
        raise ValueError(f"{path_template!r} spells {len(names)} item segments; a route names at most one item")
    return names[0] if names else None


def items_claim(item_ids: Iterable[str]) -> list[str]:
    """the value of a reader's :data:`ITEMS_CLAIM`: the item ids it is granted, sorted, each once.

    The contract the hub (minting) and the edge (checking, :func:`item_admitted`) share:

    - the claim is a JSON list of strings, sorted, without repeats, so one reader's grant spells one
      claim whatever order discovery listed it in;
    - each id is a child segment beneath a route's ``item_node`` as granted, compared whole with the URL's
      item segment, raw (not percent-decoded); an id is letters, digits, ``_`` and ``-`` only, so the raw
      segment and the id agree;
    - ids may carry ``-``, which is why they ride in a claim of their own and never as scope parts: the
      edge splits a scope on ``-``;
    - an empty list is a reader granted no item: every item route refuses it. A token without the claim
      at all (one minted before the hub learned to write it) is refused by every item route too.

    :param item_ids: the items the reader may read
    :ptype item_ids: Iterable[str]
    :return: the claim's value
    :rtype: list[str]
    :raises ValueError: when an id is empty or carries a character outside letters, digits, ``_`` and
        ``-``; the hub skips such a child as it skips a gate that cannot ride in a URL
    """
    ids = sorted(set(item_ids))
    for item in ids:
        if not _ITEM_ID.fullmatch(item):
            raise ValueError(
                f"{item!r} names no item an address can carry: an item id is letters, digits, '_' and '-' only"
            )
    return ids


def item_admitted(path_template: str, path: str, claim: object) -> bool:
    """whether a token's :data:`ITEMS_CLAIM` admits the item a request path names, read from the template alone.

    The edge runs it on every request, a cache hit included, and the hub again on a miss, so the two
    agree by construction. The route says it is granted per item by its own template
    (:func:`item_placeholder`, ``~{item}``), so nothing depends on which hub minted the token:

    - a template without the reserved spelling never reads the claim: admitted, exactly the check before
      items existed (a plain ``{item}`` is an ordinary placeholder, whatever it is named);
    - otherwise the claim must be a list (a token without the claim, minted before the hub upgrade, is
      REFUSED: it never opens an item route), the path must match the template segment for segment
      (``{name}`` and ``~{name}`` match any one non-empty segment, a literal only itself; empty segments
      are dropped, as the route matchers drop them), and the segment at the item placeholder must be one
      of the claim's strings, compared raw;
    - an empty claim admits no item.

    Upgrade order. A matcher that predates the reserved spelling reads ``~{item}`` as a literal, so an
    un-upgraded Worker or hub never matches an item route and refuses it (fails closed), in any order. Item
    routes are served once the cache Worker (this check, and the reserved spelling in its matcher) AND
    every hub replica (the claim minted, the reserved spelling matched and bound) are upgraded, in either
    order between them; then pods register item routes (an older pod registers none); then pages move to
    the item addresses. Existing routes, tokens and addresses are unchanged throughout.

    :param path_template: the route's template as declared (``/x/{customer}/{scope}/~{item}/rows``)
    :ptype path_template: str
    :param path: the request path, below any prefix the face is served under
    :ptype path: str
    :param claim: the token's ``items`` claim as decoded, or ``None`` when the token has none
    :ptype claim: object
    :return: whether the read is admitted
    :rtype: bool
    :raises ValueError: when the template spells more than one item segment (:func:`template_item_param`)
    """
    param = template_item_param(path_template)
    if param is None:
        return True
    template = [part for part in path_template.split("/") if part]
    segments = [part for part in path.split("/") if part]
    admitted = False
    if isinstance(claim, list) and len(segments) == len(template):
        matches = all(
            part == segment
            or (len(part) > 2 and part.startswith("{") and part.endswith("}"))
            or _ITEM_SEGMENT.fullmatch(part) is not None
            for part, segment in zip(template, segments, strict=True)
        )
        item = segments[template.index(item_placeholder(param))]
        admitted = matches and any(isinstance(granted, str) and granted == item for granted in claim)
    return admitted


log = get_logger(__name__)


class CacheClass(StrEnum):
    """how far out a response may travel.

    a declaration may narrow what its resource's own classification implies
    and may never widen it. widening would let a declaration overrule the
    resource's classification, which is exactly how data reaches an edge
    cache it was never cleared for.
    """

    #: take the resource's own classification. the default and the
    #: overwhelmingly common case.
    INHERIT = "inherit"
    #: shared across customers. cacheable at a shared edge with no check on
    #: the way in, so the widest reach of the three.
    PUBLIC = "public"
    #: cacheable at a shared edge, but the edge verifies a token first. the
    #: cache directives match ``public``; the difference is the check, not
    #: the headers.
    AUTHENTICATED = "authenticated"
    #: never reaches a shared cache at all. the narrowest reach, and what an
    #: unrecognised resource classification falls back to.
    PRIVATE = "private"


#: increasing exposure. narrowing means moving toward index 0. ``INHERIT`` is
#: deliberately absent: it is a declaration-side sentinel, not an exposure.
_EXPOSURE_ORDER: tuple[CacheClass, ...] = (
    CacheClass.PRIVATE,
    CacheClass.AUTHENTICATED,
    CacheClass.PUBLIC,
)


def narrow_cache_class(inherited: CacheClass, declared: CacheClass) -> CacheClass:
    """apply a declaration to an inherited class, narrowing only.

    :param inherited: the resource's own resolved classification; must not
        be :attr:`CacheClass.INHERIT`, which is a declaration-side sentinel
    :ptype inherited: CacheClass
    :param declared: the declaration's own class, or
        :attr:`CacheClass.INHERIT` to take the resource's
    :ptype declared: CacheClass
    :return: effective class, never more exposed than ``inherited``
    :rtype: CacheClass
    :raises ValueError: when ``inherited`` is :attr:`CacheClass.INHERIT`
    """
    if inherited is CacheClass.INHERIT:
        msg = "inherited cache class must be a resolved class, not INHERIT"
        raise ValueError(msg)
    if declared is CacheClass.INHERIT:
        effective = inherited
    elif _EXPOSURE_ORDER.index(declared) > _EXPOSURE_ORDER.index(inherited):
        log.warning(
            "cache class declaration is wider than its resource; using the resource's",
            extra={"extra_data": {"declared": declared.value, "inherited": inherited.value}},
        )
        effective = inherited
    else:
        effective = declared
    return effective
