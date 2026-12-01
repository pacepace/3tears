"""The suggestion contract's schemas say of each recorded value what its case says.

The schemas are what an answerer may send (strict); a client's reading of one is tolerant, and is held by
``web/packages/suggest/test/cases.test.js``. Nothing here reads the JavaScript.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

_SPEC = Path(__file__).resolve().parents[1] / "web" / "packages" / "suggest" / "spec"
_SCHEMAS = {
    path.stem: json.loads(path.read_text(encoding="utf-8")) for path in sorted((_SPEC / "schema").glob("*.json"))
}
_CASES: list[dict[str, Any]] = [
    json.loads(line) for line in (_SPEC / "cases" / "schema.jsonl").read_text(encoding="utf-8").splitlines()
]


@pytest.mark.parametrize("name", sorted(_SCHEMAS))
def test_each_schema_is_itself_valid(name: str) -> None:
    Draft202012Validator.check_schema(_SCHEMAS[name])


def test_every_schema_has_cases_both_ways() -> None:
    for name in _SCHEMAS:
        assert {case["valid"] for case in _CASES if case["schema"] == name} == {True, False}, name


@pytest.mark.parametrize("case", _CASES, ids=lambda case: f"{case['schema']}: {case['case']}")
def test_a_value_is_valid_or_not_as_its_case_says(case: dict[str, Any]) -> None:
    errors = list(Draft202012Validator(_SCHEMAS[case["schema"]]).iter_errors(case["value"]))
    assert (errors == []) is case["valid"], [error.message[:120] for error in errors]
