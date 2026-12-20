"""the gate part the hub puts in an edge token and a tool writes in a cache URL, spelled by one rule."""

from __future__ import annotations

import pytest

from threetears.core.http_cache import (
    SCOPE_GATE_MARKER,
    SCOPE_PART_SEPARATOR,
    SCOPE_QUALIFIER_SEPARATOR,
    gate_part,
    gated_scope,
    qualified_scope,
    split_gated_scope,
)

_QUALIFIED = qualified_scope("va", "3f9a1c2b7e04")


def test_a_gate_part_is_the_marker_then_the_child() -> None:
    assert gate_part("s1") == f"{SCOPE_GATE_MARKER}s1"


def test_the_marker_is_neither_separator() -> None:
    assert SCOPE_GATE_MARKER not in (SCOPE_PART_SEPARATOR, SCOPE_QUALIFIER_SEPARATOR)


@pytest.mark.parametrize(
    ("gate", "parts"),
    [
        ("s1", ("va",)),
        ("s1", ("tn", "va")),
        ("set_2", ("tn.3f9a1c2b7e04", _QUALIFIED)),
        ("s1", ()),
        (None, ("tn", "va")),
        (None, (_QUALIFIED,)),
    ],
)
def test_the_spelling_round_trips(gate: str | None, parts: tuple[str, ...]) -> None:
    assert split_gated_scope(gated_scope(gate, parts)) == (gate, parts)


def test_a_gated_scope_leads_with_its_gate_part() -> None:
    assert gated_scope("s1", ["tn", _QUALIFIED]) == f"{gate_part('s1')}-tn-{_QUALIFIED}"


def test_without_a_gate_the_scope_is_spelled_as_before() -> None:
    assert gated_scope(None, ["tn", "va"]) == "tn-va"


def test_a_gate_part_never_parses_as_a_state_part() -> None:
    gate, parts = split_gated_scope(gated_scope("s1", ["tn", "va"]))
    assert gate == "s1"
    assert all(SCOPE_GATE_MARKER not in part for part in parts)
    assert gate_part("s1") not in parts


def test_a_gate_part_never_parses_as_a_qualifier_part() -> None:
    spelled = gate_part("s1")
    # one URL part, and one piece at the qualifier's separator: nothing in it reads as <scope>.<qualifier>
    assert spelled.split(SCOPE_PART_SEPARATOR) == [spelled]
    assert spelled.split(SCOPE_QUALIFIER_SEPARATOR) == [spelled]


@pytest.mark.parametrize("child", ["", "a-b", "a.b", f"a{SCOPE_GATE_MARKER}b", "a/b", "a b", " a"])
def test_a_child_no_url_part_can_carry_is_refused(child: str) -> None:
    with pytest.raises(ValueError, match="gate"):
        gate_part(child)
    with pytest.raises(ValueError, match="gate"):
        gated_scope(child, ["va"])


@pytest.mark.parametrize("part", ["", "tn-va", f"{SCOPE_GATE_MARKER}s1", f"v{SCOPE_GATE_MARKER}a"])
def test_a_state_part_that_could_be_misread_is_refused(part: str) -> None:
    with pytest.raises(ValueError, match="state part"):
        gated_scope("s1", [part])


def test_a_scope_with_nothing_in_it_is_refused() -> None:
    with pytest.raises(ValueError, match="names nothing"):
        gated_scope(None, [])


@pytest.mark.parametrize(
    "scope",
    [
        "",
        "va-",
        "-va",
        f"va-{SCOPE_GATE_MARKER}s1",
        f"{SCOPE_GATE_MARKER}s1-{SCOPE_GATE_MARKER}s2-va",
        f"{SCOPE_GATE_MARKER}-va",
        f"{SCOPE_GATE_MARKER}a.b-va",
    ],
)
def test_a_scope_that_is_not_spelled_by_the_rule_is_refused(scope: str) -> None:
    with pytest.raises(ValueError):
        split_gated_scope(scope)
