"""The wake tools' argument schemas refuse the calls their tools cannot serve, before the tool runs.

``wake_fires`` reads one schedule or one subscription; the update tools take a value or the flag that clears it, never
both. Each rule is the schema's, so validation refuses the call with the fields to give, and each field's description
says it, since that is what the model reads.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from threetears.agent.wake.tools.schedule_tools import ScheduleUpdateInput, WakeFiresInput
from threetears.agent.wake.tools.webhook_tools import WebhookSubscriptionUpdateInput

_SCHEDULE = "11111111-1111-1111-1111-111111111111"


@pytest.mark.parametrize(
    "call",
    [{}, {"schedule_id": "", "subscription_id": ""}, {"schedule_id": _SCHEDULE, "subscription_id": _SCHEDULE}],
)
def test_wake_fires_refuses_neither_id_and_both(call: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="give a schedule_id or a subscription_id, one of the two"):
        WakeFiresInput.model_validate(call)


@pytest.mark.parametrize("field", ["schedule_id", "subscription_id"])
def test_wake_fires_takes_either_id(field: str) -> None:
    assert getattr(WakeFiresInput.model_validate({field: _SCHEDULE}), field) == _SCHEDULE


_SET_AND_CLEAR: list[tuple[type[BaseModel], dict[str, Any], str, Any, str]] = [
    (ScheduleUpdateInput, {"schedule_id": _SCHEDULE}, "skill_id", _SCHEDULE, "detach_skill"),
    (ScheduleUpdateInput, {"schedule_id": _SCHEDULE}, "name", "daily", "clear_name"),
    (ScheduleUpdateInput, {"schedule_id": _SCHEDULE}, "context_from_schedule_id", _SCHEDULE, "detach_context_from"),
    (WebhookSubscriptionUpdateInput, {"subscription_id": _SCHEDULE}, "name", "hook", "clear_name"),
    (
        WebhookSubscriptionUpdateInput,
        {"subscription_id": _SCHEDULE},
        "default_skill_id",
        _SCHEDULE,
        "detach_default_skill",
    ),
    (
        WebhookSubscriptionUpdateInput,
        {"subscription_id": _SCHEDULE},
        "allowed_source_pattern",
        "^10\\.",
        "clear_allowed_source_pattern",
    ),
    (
        WebhookSubscriptionUpdateInput,
        {"subscription_id": _SCHEDULE},
        "rate_limit_per_minute",
        5,
        "clear_rate_limit_per_minute",
    ),
]


@pytest.mark.parametrize(("model", "base", "value", "given", "flag"), _SET_AND_CLEAR)
def test_a_value_and_the_flag_that_clears_it_are_refused_together(
    model: type[BaseModel], base: dict[str, Any], value: str, given: Any, flag: str
) -> None:
    with pytest.raises(ValidationError, match=f"{value} and {flag}=true cannot be combined; pass exactly one"):
        model.model_validate({**base, value: given, flag: True})


@pytest.mark.parametrize(("model", "base", "value", "given", "flag"), _SET_AND_CLEAR)
def test_a_value_or_its_flag_alone_is_taken(
    model: type[BaseModel], base: dict[str, Any], value: str, given: Any, flag: str
) -> None:
    assert getattr(model.model_validate({**base, value: given}), value) == given
    assert getattr(model.model_validate({**base, flag: True}), flag) is True


@pytest.mark.parametrize(("model", "base", "value", "given", "flag"), _SET_AND_CLEAR)
def test_the_schema_the_model_reads_says_each_rule(
    model: type[BaseModel], base: dict[str, Any], value: str, given: Any, flag: str
) -> None:
    _ = base, given
    properties = model.model_json_schema()["properties"]
    assert f"use {flag} instead" in properties[value]["description"]
    assert f"Do not also pass {value}" in properties[flag]["description"]


def test_the_schema_the_model_reads_says_wake_fires_takes_one_id() -> None:
    properties = WakeFiresInput.model_json_schema()["properties"]
    assert "Give this or subscription_id, not both" in properties["schedule_id"]["description"]
    assert "Give this or schedule_id, not both" in properties["subscription_id"]["description"]
