"""a cache route granted per item as well as per scope, and the every-scope part: the contract the hub and the edge share.

Every case in the shared vectors ``item_access_cases`` (shipped in the wheel, :mod:`threetears.core.testing.shared_vectors`)
runs here, through :mod:`threetears.core.http_cache` where 3tears answers the group; the hub and the edge Worker run the
same file, written out of the installed package.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from threetears.core.http_cache import (
    EVERY_SCOPE_PART,
    ITEM_SCOPES_CLAIM,
    ITEMS_CLAIM,
    SCOPE_GATE_MARKER,
    SCOPE_PART_SEPARATOR,
    SCOPE_QUALIFIER_SEPARATOR,
    every_scope_granted,
    gate_part,
    gated_scope,
    item_admitted,
    item_placeholder,
    items_claim,
    qualified_scope,
    split_gated_scope,
    template_item_param,
)
from threetears.core.testing.shared_vectors import load_vectors

_CASES: dict[str, Any] = load_vectors("item_access_cases")

#: the edge's scope check as the Worker's ``scopePermitted`` and the hub's ``scope_permitted`` spell it,
#: unchanged: the every-scope part must be enforced by it as it stands
_ALL_SCOPES = "*"


def _scope_permitted(scopes: object, scope: str) -> bool:
    admitted = False
    if isinstance(scopes, list):
        parts = scope.split(SCOPE_PART_SEPARATOR)
        admitted = _ALL_SCOPES in scopes or (bool(scope) and all(part and part in scopes for part in parts))
    return admitted


def _old_placeholder(segment: str) -> str | None:
    """today's hub ``rest_routes._placeholder_name``; the Worker's ``matchesRoute`` test is the same less the
    no-brace-inside check, which no case here turns on."""
    name: str | None = None
    if len(segment) > 2 and segment.startswith("{") and segment.endswith("}"):
        inner = segment[1:-1]
        if inner and "{" not in inner and "}" not in inner:
            name = inner
    return name


def _old_match(template: str, path: str) -> dict[str, str] | None:
    """today's hub ``rest_routes._match_segments`` (and the Worker's ``matchesRoute``, which binds nothing)."""
    wanted = [part for part in template.split("/") if part]
    actual = [part for part in path.split("/") if part]
    bound: dict[str, str] | None = None
    if len(wanted) == len(actual):
        bound = {}
        for part, segment in zip(wanted, actual, strict=True):
            name = _old_placeholder(part)
            if name is not None:
                bound[name] = segment
            elif part != segment:
                bound = None
                break
    return bound


def test_every_group_in_the_file_is_run_here() -> None:
    """a group added to the file without a test here would ship unchecked"""
    run = {
        "old_matcher_cases",
        "item_cases",
        "claim_cases",
        "claim_refusals",
        "grant_cases",
        "scope_cases",
        "item_scope_cases",
    }
    assert set(_CASES) == {
        "format",
        "about",
        "old_matcher",
        "items_claim",
        "item_scopes_claim",
        "every_scope_part",
        *run,
    }


def test_the_cases_name_the_constants_as_spelled() -> None:
    assert _CASES["items_claim"] == ITEMS_CLAIM
    assert _CASES["item_scopes_claim"] == ITEM_SCOPES_CLAIM
    assert _CASES["every_scope_part"] == EVERY_SCOPE_PART


@pytest.mark.parametrize("case", _CASES["old_matcher_cases"], ids=lambda case: case["about"])
def test_old_matcher_cases(case: dict[str, Any]) -> None:
    bound = _old_match(case["template"], case["path"])
    assert (bound is not None) is case["matches"]
    assert bound == case["bound"]


def test_today_s_matchers_read_the_reserved_spelling_as_a_literal() -> None:
    assert _old_placeholder(item_placeholder("item")) is None
    assert _old_placeholder("{item}") == "item"


@pytest.mark.parametrize("case", _CASES["item_cases"], ids=lambda case: case["about"])
def test_item_cases(case: dict[str, Any]) -> None:
    assert item_admitted(case["template"], case["path"], case.get("claim")) is case["admitted"]


@pytest.mark.parametrize("case", _CASES["claim_cases"], ids=lambda case: ",".join(case["granted"]) or "none")
def test_claim_cases(case: dict[str, Any]) -> None:
    assert items_claim(case["granted"]) == case["claim"]


@pytest.mark.parametrize("item", _CASES["claim_refusals"])
def test_an_id_no_address_can_carry_is_refused(item: str) -> None:
    with pytest.raises(ValueError, match="names no item"):
        items_claim(["a-1", item])


@pytest.mark.parametrize("case", _CASES["grant_cases"], ids=lambda case: case["about"])
def test_grant_cases(case: dict[str, Any]) -> None:
    assert every_scope_granted(case["scopes"], case["every"]) is case["granted"]


@pytest.mark.parametrize("case", _CASES["scope_cases"], ids=lambda case: case["about"])
def test_scope_cases(case: dict[str, Any]) -> None:
    assert _scope_permitted(case["scopes"], case["scope"]) is case["admitted"]


def _route_scopes(claims: Mapping[str, Any], template: str) -> object:
    """the list of a token's scopes a route reads, as the hub's ``cache_token.route_scopes`` and the Worker choose it:
    :data:`ITEM_SCOPES_CLAIM` alone for a route granted per item, ``scopes`` alone for every other route."""
    return claims.get(ITEM_SCOPES_CLAIM if template_item_param(template) is not None else "scopes")


@pytest.mark.parametrize("case", _CASES["item_scope_cases"], ids=lambda case: case["about"])
def test_item_scope_cases(case: dict[str, Any]) -> None:
    claims: dict[str, Any] = {name: case[name] for name in ("scopes", ITEM_SCOPES_CLAIM) if name in case}
    assert _scope_permitted(_route_scopes(claims, case["template"]), case["scope"]) is case["admitted"]


def test_a_minted_claim_admits_its_own_items() -> None:
    claim = items_claim(["a-1", "b-2"])
    template = f"/app/{{customer}}/{{scope}}/{item_placeholder('item')}/rows"
    assert item_admitted(template, "/app/c1/p1/a-1/rows", claim)
    assert not item_admitted(template, "/app/c1/p1/c-3/rows", claim)


class TestTheReservedSpelling:
    """the template alone says a route is granted per item."""

    def test_it_is_the_mark_then_the_placeholder(self) -> None:
        assert item_placeholder("item") == "~{item}"

    def test_a_template_names_its_item(self) -> None:
        assert template_item_param("/app/{customer}/{scope}/~{item}/rows") == "item"

    @pytest.mark.parametrize(
        "template", ["/app/{customer}/{scope}/{item}/rows", "/app/{customer}/{scope}/x~{item}/rows", "/app/~{}/rows"]
    )
    def test_anything_else_names_none(self, template: str) -> None:
        assert template_item_param(template) is None

    def test_two_items_are_refused(self) -> None:
        with pytest.raises(ValueError, match="at most one item"):
            template_item_param("/app/~{a}/~{b}")
        with pytest.raises(ValueError, match="at most one item"):
            item_admitted("/app/~{a}/~{b}", "/app/x/y", ["x"])


class TestTheEveryScopePart:
    """no scope part, qualified part or gate part can be spelled as the every-scope part."""

    def test_it_is_one_part(self) -> None:
        assert SCOPE_PART_SEPARATOR not in EVERY_SCOPE_PART

    def test_it_is_no_scope_part(self) -> None:
        # a scope part never carries the marker; a qualified part leads with its scope
        assert EVERY_SCOPE_PART.startswith(SCOPE_GATE_MARKER)
        with pytest.raises(ValueError, match=r"no \w+ part a scope can carry"):
            gated_scope(None, ["p1", f"{SCOPE_GATE_MARKER}x"])
        assert not qualified_scope("p1", "3f9a1c2b7e04").startswith(SCOPE_GATE_MARKER)
        assert SCOPE_QUALIFIER_SEPARATOR not in EVERY_SCOPE_PART

    @pytest.mark.parametrize("child", ["all", f"{SCOPE_GATE_MARKER}all", EVERY_SCOPE_PART, ""])
    def test_no_gate_part_is_it(self, child: str) -> None:
        try:
            spelled = gate_part(child)
        except ValueError:
            spelled = None
        assert spelled != EVERY_SCOPE_PART

    def test_it_is_not_the_name_every_token_already_refuses(self) -> None:
        assert EVERY_SCOPE_PART != "all"

    @pytest.mark.parametrize("gate", ["A", None])
    def test_an_every_scope_cut_round_trips(self, gate: str | None) -> None:
        scope = gated_scope(gate, [EVERY_SCOPE_PART])
        assert split_gated_scope(scope) == (gate, (EVERY_SCOPE_PART,))

    def test_the_every_scope_cut_is_spelled_after_its_gate(self) -> None:
        assert gated_scope("A", [EVERY_SCOPE_PART]) == f"{gate_part('A')}{SCOPE_PART_SEPARATOR}{EVERY_SCOPE_PART}"

    @pytest.mark.parametrize("parts", [["p1", EVERY_SCOPE_PART], [EVERY_SCOPE_PART, EVERY_SCOPE_PART]])
    def test_it_is_the_only_part_after_the_gate(self, parts: list[str]) -> None:
        with pytest.raises(ValueError, match="only part after the gate"):
            gated_scope("A", parts)
        with pytest.raises(ValueError, match="only part after the gate"):
            split_gated_scope(SCOPE_PART_SEPARATOR.join([gate_part("A"), *parts]))

    def test_it_is_never_read_as_a_gate(self) -> None:
        assert split_gated_scope(EVERY_SCOPE_PART)[0] is None

    @pytest.mark.parametrize("stray", [gate_part("A"), EVERY_SCOPE_PART])
    def test_the_full_set_is_scopes_alone(self, stray: str) -> None:
        with pytest.raises(ValueError, match="no scopes"):
            every_scope_granted(["p1", stray], ["p1", stray])
