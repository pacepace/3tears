"""a cache route that names its report, and the every-state part: the contract the hub and the edge share.

Every case in ``report_access_cases.json`` runs here; the hub and the edge Worker are to run the same file.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from threetears.core.http_cache import (
    EVERY_STATE_PART,
    REPORTS_CLAIM,
    SCOPE_GATE_MARKER,
    SCOPE_PART_SEPARATOR,
    SCOPE_QUALIFIER_SEPARATOR,
    every_state_granted,
    gate_part,
    gated_scope,
    qualified_scope,
    report_admitted,
    reports_claim,
    split_gated_scope,
)

_CASES: dict[str, Any] = json.loads((Path(__file__).parent / "report_access_cases.json").read_text(encoding="utf-8"))

#: the edge's scope check as the Worker's ``scopePermitted`` and the hub's ``scope_permitted`` spell it,
#: unchanged: the every-state part must be enforced by it as it stands
_ALL_SCOPES = "*"


def _scope_permitted(scopes: object, scope: str) -> bool:
    admitted = False
    if isinstance(scopes, list):
        parts = scope.split(SCOPE_PART_SEPARATOR)
        admitted = _ALL_SCOPES in scopes or (bool(scope) and all(part and part in scopes for part in parts))
    return admitted


def test_the_cases_name_the_constants_as_spelled() -> None:
    assert _CASES["reports_claim"] == REPORTS_CLAIM
    assert _CASES["every_state_part"] == EVERY_STATE_PART


@pytest.mark.parametrize("case", _CASES["report_cases"], ids=lambda case: case["about"])
def test_report_cases(case: dict[str, Any]) -> None:
    admitted = report_admitted(case["template"], case["report_param"], case["path"], case.get("claim"))
    assert admitted is case["admitted"]


@pytest.mark.parametrize("case", _CASES["claim_cases"], ids=lambda case: ",".join(case["granted"]) or "none")
def test_claim_cases(case: dict[str, Any]) -> None:
    assert reports_claim(case["granted"]) == case["claim"]


@pytest.mark.parametrize("report", _CASES["claim_refusals"])
def test_an_id_no_address_can_carry_is_refused(report: str) -> None:
    with pytest.raises(ValueError, match="names no report"):
        reports_claim(["summary", report])


@pytest.mark.parametrize("case", _CASES["grant_cases"], ids=lambda case: case["about"])
def test_grant_cases(case: dict[str, Any]) -> None:
    assert every_state_granted(case["states"], case["every"]) is case["granted"]


@pytest.mark.parametrize("case", _CASES["scope_cases"], ids=lambda case: case["about"])
def test_scope_cases(case: dict[str, Any]) -> None:
    assert _scope_permitted(case["scopes"], case["scope"]) is case["admitted"]


def test_a_minted_claim_admits_its_own_reports() -> None:
    claim = reports_claim(["race-detail", "summary"])
    template = "/enr/{customer}/{scope}/{report}/rows"
    assert report_admitted(template, "report", "/enr/c1/va/race-detail/rows", claim)
    assert not report_admitted(template, "report", "/enr/c1/va/turnout/rows", claim)


def test_a_placeholder_the_template_lacks_is_refused() -> None:
    with pytest.raises(ValueError, match="no placeholder"):
        report_admitted("/enr/{customer}/{scope}/rows", "report", "/enr/c1/va/rows", ["race-detail"])


class TestTheEveryStatePart:
    """no state part, qualified part or gate part can be spelled as the every-state part."""

    def test_it_is_one_part(self) -> None:
        assert SCOPE_PART_SEPARATOR not in EVERY_STATE_PART

    def test_it_is_no_state_part(self) -> None:
        # a state part never carries the marker; a qualified part leads with its state
        assert EVERY_STATE_PART.startswith(SCOPE_GATE_MARKER)
        with pytest.raises(ValueError, match="no state part"):
            gated_scope(None, ["va", f"{SCOPE_GATE_MARKER}x"])
        assert not qualified_scope("va", "3f9a1c2b7e04").startswith(SCOPE_GATE_MARKER)
        assert SCOPE_QUALIFIER_SEPARATOR not in EVERY_STATE_PART

    @pytest.mark.parametrize("child", ["all", f"{SCOPE_GATE_MARKER}all", EVERY_STATE_PART, ""])
    def test_no_gate_part_is_it(self, child: str) -> None:
        try:
            spelled = gate_part(child)
        except ValueError:
            spelled = None
        assert spelled != EVERY_STATE_PART

    def test_it_is_not_the_name_every_token_already_refuses(self) -> None:
        assert EVERY_STATE_PART != "all"

    @pytest.mark.parametrize("gate", ["A", None])
    def test_a_national_cut_round_trips(self, gate: str | None) -> None:
        scope = gated_scope(gate, [EVERY_STATE_PART])
        assert split_gated_scope(scope) == (gate, (EVERY_STATE_PART,))

    def test_the_national_cut_is_spelled_after_its_gate(self) -> None:
        assert gated_scope("A", [EVERY_STATE_PART]) == f"{gate_part('A')}{SCOPE_PART_SEPARATOR}{EVERY_STATE_PART}"

    @pytest.mark.parametrize("parts", [["va", EVERY_STATE_PART], [EVERY_STATE_PART, EVERY_STATE_PART]])
    def test_it_is_a_scope_s_only_state_part(self, parts: list[str]) -> None:
        with pytest.raises(ValueError, match="only state part"):
            gated_scope("A", parts)
        with pytest.raises(ValueError, match="only state part"):
            split_gated_scope(SCOPE_PART_SEPARATOR.join([gate_part("A"), *parts]))

    def test_it_is_never_read_as_a_gate(self) -> None:
        assert split_gated_scope(EVERY_STATE_PART)[0] is None

    @pytest.mark.parametrize("stray", [gate_part("A"), EVERY_STATE_PART])
    def test_the_full_set_is_states_alone(self, stray: str) -> None:
        with pytest.raises(ValueError, match="no states"):
            every_state_granted(["va", stray], ["va", stray])
