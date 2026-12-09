"""The operations a person check is asked about are one closed type, and the guide's sample refuses any other."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args

import pytest

from packages.evals.tests.fixtures.courierhost import COURIER_DISPATCH_DESK, COURIER_SCOPE, courier_attests
from threetears.evals.actions import eval_catalogue
from threetears.evals.kernel.host import PersonOperation
from threetears.evals.ops import analysis, blind_reads, claim_reads, judge_cases, label_queue, runs

_GUIDE = Path(__file__).parents[1] / "docs" / "adopting-a-host.md"
_SRC = Path(__file__).parents[1] / "src" / "threetears" / "evals"
_OPERATIONS = get_args(PersonOperation)


def test_the_type_is_the_person_tier_actions_own_names() -> None:
    assert sorted(_OPERATIONS) == sorted(
        [
            analysis.CAMPAIGN_DISPOSITION_ACTION,
            analysis.CAMPAIGN_RECORD_ACTION,
            blind_reads.BLIND_READ_ANSWER_ACTION,
            blind_reads.BLIND_READ_SITTING_ANSWER_ACTION,
            claim_reads.CLAIM_READ_ANSWER_ACTION,
            judge_cases.JUDGE_CASE_AUTHOR_ACTION,
            label_queue.LABEL_QUEUE_RATE_ACTION,
            runs.RESULT_RATE_PERSON_ACTION,
        ]
    )


def test_every_operation_is_a_catalogue_action() -> None:
    actions = {action.name for action in eval_catalogue().actions}
    assert set(_OPERATIONS) <= actions


def test_no_parameter_or_constant_types_a_person_operation_as_plain_text() -> None:
    loose: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "attested_person(" in text or "AttestsPerson" in text:
            loose += [f"{path.name}: {line.strip()}" for line in text.splitlines() if "operation: str" in line]
        loose += [
            f"{path.name}: {line.strip()}"
            for line in text.splitlines()
            for name in _OPERATIONS
            if re.match(rf'[A-Z_]+_ACTION: Final = "{name}"', line)
        ]
    assert loose == []


def test_no_prose_lists_the_operations_by_hand() -> None:
    """a paragraph naming most of the operations is a second list, which a new operation would leave behind."""
    listed: list[str] = []
    for path in [_GUIDE, *sorted(_SRC.rglob("*.py"))]:
        for paragraph in re.split(r"\n\s*\n", path.read_text(encoding="utf-8")):
            if "attest" in paragraph and sum(f"``{n}``" in paragraph or f"`{n}`" in paragraph for n in _OPERATIONS) > 3:
                listed.append(f"{path.name}: {paragraph.strip()[:80]}")
    assert listed == []


@pytest.fixture
def guide_check() -> Callable[..., str | None]:
    """the check the guide's "Vouch per operation" sample defines, run as written."""
    section = _GUIDE.read_text(encoding="utf-8").split("**Vouch per operation.**", 1)[1]
    block = section.split("```python\n", 1)[1].split("```", 1)[0]
    accounts = SimpleNamespace(owns=lambda scope_id, person: person == "owner", canonical=lambda person: person.lower())
    names: dict[str, Any] = {"accounts": accounts, "trusted_relays": {"agent:trusted"}}
    exec(compile(block, str(_GUIDE), "exec"), names)  # the guide's own code, from this repository
    check: Callable[..., str | None] = names["attests_person"]
    return check


@pytest.mark.parametrize("unknown", ["label_queue_rates", "judge_case_amend", "", "LABEL_QUEUE_RATE"])
def test_the_guide_s_sample_refuses_an_operation_it_does_not_list(
    guide_check: Callable[..., str | None], unknown: str
) -> None:
    assert guide_check(scope_id="s", caller="agent:trusted", person="Owner", operation=unknown) is None


def test_the_guide_s_sample_relays_what_it_lists_and_labels_only_from_an_owner_s_session(
    guide_check: Callable[..., str | None],
) -> None:
    relayed = {o for o in _OPERATIONS if guide_check(scope_id="s", caller="agent:trusted", person="Dana", operation=o)}
    assert relayed == {"result_rate_person", "blind_read_answer", "blind_read_sitting_answer", "campaign_record"}
    label = {"scope_id": "s", "operation": "label_queue_rate"}
    assert guide_check(caller="web-session:owner", person="owner", **label) == "owner"
    assert guide_check(caller="web-session:owner", person="dana", **label) is None
    assert guide_check(caller="web-session:dana", person="dana", **label) is None
    assert guide_check(caller="agent:trusted", person="owner", **label) is None


def test_the_courier_host_relays_two_operations_and_no_other() -> None:
    def vouched(operation: Any) -> bool:
        return (
            courier_attests(scope_id=COURIER_SCOPE, caller=COURIER_DISPATCH_DESK, person="dana", operation=operation)
            is not None
        )

    assert {o for o in (*_OPERATIONS, "campaign_records") if vouched(o)} == {"blind_read_answer", "campaign_record"}
