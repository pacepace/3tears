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


def _words(schema: Any) -> set[str]:
    if isinstance(schema, dict):
        return set(schema.get("enum", ())).union(*map(_words, schema.values()))
    return set().union(*map(_words, schema)) if isinstance(schema, list) else set()


def test_the_specification_says_when_each_word_of_an_answer_is_sent() -> None:
    said = (_SPEC / "spec.txt").read_text(encoding="utf-8").partition("\n12. ")[2]
    said = said[said.index("What the words of an answer mean") : said.index("A failure has a status")]
    words = _words(_SCHEMAS["suggest-answer"]) | _words(_SCHEMAS["resolve-answer"])
    assert {"all", "skipped", "unsure", "loose", "approximate"} <= words
    assert sorted(word for word in words if f"`{word}`" not in said) == []
