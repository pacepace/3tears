"""An action's parameters refuse the combinations of arguments its operation refuses, before the action runs.

Each rule here is one an operation states over its arguments alone (neither of two sources, two parameters that
exclude each other, a parameter that needs another). The action's parameter model holds it too, calling the
operation's own rule (:func:`~threetears.evals.actions.params.refused_as_input`), so the call is refused as the
operation refuses it (its reason, its remedy, ``validation_failed``, the parameters at fault as the recovery) without
the handler running: every call here goes through the mounted tool on a host that trips on first use, and a refused
call never reaches it. Beside each refusal, a call the rule admits does reach the host, so no rule refuses more than
the operation does. The operations keep the rule for a host that calls them directly.

The calls each action's required parameters alone make are held, for every action, by
``tests/enforcement/test_eval_action_params_hold_their_argument_rules.py``; these are the combinations it cannot see.
"""

from __future__ import annotations

import re
from typing import Any, NoReturn, cast

import pytest
from pydantic import ValidationError

from threetears.evals.actions import ActionOutcome, Caller, MountedTool, analyst_tools, eval_catalogue, standard_tools
from threetears.evals.kernel import ValidationFailedError
from threetears.evals.kernel.host import EvalHost
from threetears.evals.kernel.list_pages import encode_list_cursor
from threetears.evals.ops import CampaignChanges, OpsHost, bars_propose, campaign_update, label_queue_list

_SNAPSHOT = "report-snapshot:0193a1b2c3d4e5f60718293a4b5c6d7e"
_CALLER = Caller(scope_id="rules-scope", identity="agent:rules")


class _ReachedTheHost(Exception):
    """The call passed its parameters and its handler used the host."""


def _trip(*_args: object, **_kwargs: object) -> NoReturn:
    raise _ReachedTheHost


class _Tripwire:
    """A host whose every use trips; ``blocking_executor`` is ``None``, so a blocking call trips on the worker."""

    def __getattr__(self, name: str) -> object:
        if name == "blocking_executor":
            return None
        if name.startswith("__"):
            raise AttributeError(name)
        return _Tripwire()

    __call__ = __iter__ = __len__ = __bool__ = __getitem__ = __contains__ = _trip
    __lt__ = __le__ = __gt__ = __ge__ = __str__ = __format__ = __hash__ = __enter__ = __aenter__ = _trip


_TOOLS = eval_catalogue().mount_all((*standard_tools(), *analyst_tools()))


def _tool_of(action: str) -> MountedTool:
    return next(tool for tool in _TOOLS if tool.action(action) is not None)


def _arguments(action: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """``action``'s required parameters (valued from its example), then ``arguments`` over them."""
    declared = _tool_of(action).action(action)
    assert declared is not None
    required = {
        name: declared.example[name] for name, info in declared.params.model_fields.items() if info.is_required()
    }
    return {**required, **arguments}


async def _call(action: str, arguments: dict[str, Any]) -> ActionOutcome:
    """``action`` called through its mounted tool with :func:`_arguments`."""
    return await _tool_of(action).call(
        {"action": action, **_arguments(action, arguments)}, host=cast(OpsHost, _Tripwire()), caller=_CALLER
    )


_CAMPAIGN = {"campaign_id": "0193a1b2-campaign"}
_RUNS = {"run_ids": ["0193a1b2-run"]}
_READ = {"read_id": "blind-0193a1b2c3d4"}
_CASE_SET = {"case_set_name": "smoke", "case_set_version": 1}

#: The filters a runs_list read with no filter named is bound by, as its cursor records them.
_RUNS_FILTERS = {"status": None, "include_archived": False, "label": None, "spend_mode": None}
_RUNS_CURSOR = encode_list_cursor("runs_list", _RUNS_FILTERS, "2026-12-01T00:00:00Z", "run-1")
_CAMPAIGNS_CURSOR = encode_list_cursor("campaigns_list", {"archived": False}, "2026-12-01T00:00:00Z", "campaign-1")
#: The least a cost estimate holds: its mode, its repeats and its cases.
_COST_ESTIMATE = {"cassette_mode": "live", "k_runs": 1, "n_test_cases": 1}

#: Each rule: the action, a call it refuses, words of the refusal, and the parameters its recovery names.
_REFUSED: list[tuple[str, dict[str, Any], str, set[str]]] = [
    ("bars_propose", {}, "neither was named", {"campaign_id", "schedule"}),
    ("bars_propose", {**_CAMPAIGN, "schedule": "nightly"}, "both were named", {"campaign_id", "schedule"}),
    ("report_read", {"include_sessions": True}, "only the json form carries", {"include_sessions", "format"}),
    ("campaign_update", {}, "names nothing to change", {"name", "aspects", "short_names", "control_from_run_id"}),
    ("campaign_update", {"name": None}, "names nothing to change", {"name"}),
    (
        "campaign_update",
        {"aspects": [{"margin": 5}], "short_names": {"accuracy": "acc"}},
        "both declares the aspects and names them",
        {"aspects", "short_names"},
    ),
    (
        "campaign_update",
        {"campaign_arms": [{"label": "a"}], "arm_short_names": {"a": "A"}},
        "both names the arms and names them short",
        {"campaign_arms", "arm_short_names"},
    ),
    ("campaign_create", {"aspects": [], "aspects_from": []}, "names none and adopts none", {"aspects", "aspects_from"}),
    ("campaign_record", {"made_by": "person"}, "a person's call names the person", {"made_by", "person"}),
    ("campaign_record", {"person": "ana@example.com"}, "only a person's call names one", {"made_by", "person"}),
    ("campaign_record", {"made_by": "model"}, "a model's call names its model", {"made_by", "call_model"}),
    ("campaign_record", {"on_behalf_of": "ana@example.com"}, "whom it was made for", {"on_behalf_of"}),
    ("campaign_disposition", {"made_by": "person"}, "a person's disposition names", {"made_by", "person"}),
    ("campaign_disposition", {"call_model": "m"}, "a model's disposition names its model", {"call_model"}),
    ("writer_case_mint", {}, "none was named", {"campaign_id", "analysis_id", "snapshot_id"}),
    (
        "writer_case_mint",
        {**_CAMPAIGN, "snapshot_id": _SNAPSHOT},
        "campaign_id and snapshot_id were named",
        {"campaign_id", "snapshot_id"},
    ),
    (
        "writer_case_mint",
        {**_CAMPAIGN, "dev_set": "one", "held_out_set": "one"},
        "need two names",
        {"dev_set", "held_out_set"},
    ),
    ("runs_attest", {"served_model": "m-2026"}, "states another coordinate", {"served_model", "coordinate"}),
    (
        "runs_attest",
        {"coordinate": "served_model", "measure_definitions": {"tone": "d"}, "served_model": "m"},
        "states another coordinate",
        {"measure_definitions"},
    ),
    ("runs_attest", {"coordinate": "served_model"}, "names the model", {"served_model"}),
    ("scope_pivot", {"launched_run_ids": ["r"]}, "no predicted_cost", {"launched_run_ids", "predicted_cost"}),
    ("scope_export", {"export_after_case_id": "case-1"}, "no run was named", {"export_after_case_id"}),
    (
        "scope_export",
        {"export_run_ids": ["r1"], "export_after_run_id": "r2"},
        "is not one of the runs",
        {"export_after_run_id", "export_run_ids"},
    ),
    (
        "campaign_export",
        {"export_after_doc_type": "eval_run"},
        "its type and its id together",
        {"export_after_doc_type"},
    ),
    (
        "campaign_export",
        {"export_after_doc_type": "no_such_type", "export_after_document_id": "d"},
        "no document type the engine stores",
        {"export_after_doc_type"},
    ),
    (
        "run_launch",
        {**_CASE_SET, "n_variations": 2},
        "a launch runs one or the other",
        {"case_set_name", "n_variations"},
    ),
    ("run_launch", {"spend_mode": "monitoring"}, "only a schedule's tick", {"spend_mode"}),
    ("launch_estimate", {**_CASE_SET, "n_variations": 2}, "a launch runs one or the other", {"n_variations"}),
    ("sweep_launch", {"spend_mode": "monitoring"}, "only a schedule's tick", {"spend_mode"}),
    ("sweep_launch", {"case_set_name": "smoke"}, "invalid sweep", {"case_set_name", "case_set_version"}),
    (
        "sweep_launch",
        {"arms": [{"model": "m", "label": "x"}, {"model": "n", "label": "x"}]},
        "each arm has its own label",
        {"arms"},
    ),
    ("blind_read_create", {}, "one of the two", {"campaign_id", "run_ids"}),
    ("blind_read_create", {**_CAMPAIGN, **_RUNS}, "one of the two", {"campaign_id", "run_ids"}),
    ("blind_read_create", {**_RUNS, "candidate": "v2"}, "a candidate is an arm of a campaign", {"candidate"}),
    ("blind_read_create", {**_RUNS, "read_aspect": "tone"}, "an aspect is part of a campaign", {"read_aspect"}),
    ("blind_read_answer", {"skip": True, "verdicts": {"A/chat.tone": "pass"}}, "is skipped", {"skip", "verdicts"}),
    ("blind_read_answer", {"skip": True, "prefer": "A"}, "is skipped", {"skip", "prefer"}),
    (
        "blind_read_sitting_answer",
        {"skip": True, "verdicts": {"A/chat.tone": "pass"}},
        "is skipped",
        {"skip", "verdicts"},
    ),
    ("claim_read_create", {}, "one of the two", {"campaign_id", "run_ids"}),
    ("claim_read_create", {**_RUNS, "read_aspect": "tone"}, "an aspect is part of a campaign", {"read_aspect"}),
    (
        "claim_read_create",
        {**_CAMPAIGN, "claim_items": 10, "per_stratum": {"supported": 5}},
        "in all (claim_items) or per stratum",
        {"claim_items", "per_stratum"},
    ),
    ("claim_read_answer", {"skip": True, "claim_answers": {"true": "fail"}}, "is skipped", {"skip", "claim_answers"}),
    ("claim_recheck", {}, "one of the two", {"campaign_id", "run_ids"}),
    ("claim_recheck", {**_CAMPAIGN, **_RUNS}, "one of the two", {"campaign_id", "run_ids"}),
    ("claim_recheck", {**_RUNS, "read_aspect": "tone"}, "an aspect is part of a campaign", {"read_aspect"}),
    ("label_queue_list", {}, "over one source", {"campaign_id", "run_ids", "read_id"}),
    ("label_queue_list", {**_CAMPAIGN, **_READ}, "over one source", {"campaign_id", "read_id"}),
    ("label_queue_list", {**_READ, "criteria": ["chat.tone"]}, "asks the criteria it was drawn with", {"criteria"}),
    ("label_queue_list", {**_CAMPAIGN, "rater": "ana"}, "takes one person's label", {"rater"}),
    ("label_queue_rate", {}, "over one source", {"campaign_id", "run_ids", "read_id"}),
    ("label_queue_rate", {**_READ, "draft_by": "m"}, "takes no confirmed draft", {"draft_by"}),
    ("label_queue_rate", {**_CAMPAIGN, "prefer": "A"}, "asks no preference and takes no skip", {"prefer"}),
    ("label_queue_rate", {**_RUNS, "skip": True}, "asks no preference and takes no skip", {"skip"}),
    ("label_queue_rate", {**_READ, "skip": True, "prefer": "tie"}, "is skipped", {"skip", "prefer"}),
    (
        "decision_sensitivity",
        {"parameter": "threshold:gate", "range_low": 3.0, "range_high": 1.0},
        "range_low is above range_high",
        {"range_low", "range_high"},
    ),
    ("decision_sensitivity", {"parameter": "floor:a/b", "range_high": -1.0}, "swept from zero up", {"range_high"}),
    ("measure_read", {"statistics": ["mean", "vs_control"]}, "by arm there is no slice", {"statistics"}),
    ("measure_read", {"by": "cell", "aspect_filter": "tone"}, "cannot narrow them", {"aspect_filter"}),
    ("measure_breakdown", {"slice_by": "task", "aspect_filter": "tone"}, "is not held on an aspect", {"aspect_filter"}),
    (
        "settle_cases",
        {"arm_ids": ["a", "b"], "measure_key": "m", "against": "margin:tone"},
        "not against a line",
        {"against"},
    ),
    ("settle_cases", {"arm_ids": ["a", "b"]}, "measure_key is not given", {"measure_key"}),
    (
        "settle_cases",
        {"arm_ids": ["a"], "criterion_id": "gate", "hypothetical_line": 0.5, "measure_key": "m"},
        "one, not both",
        {"criterion_id", "hypothetical_line"},
    ),
    ("settle_cases", {"arm_ids": ["a"], "hypothetical_line": 0.5}, "measure_key is not given", {"measure_key"}),
    # Single values the schema admits and the operation refuses, decided by the value alone.
    ("runs_list", {"cursor": "page-2"}, "is not a page cursor this build returned", {"cursor"}),
    ("runs_list", {"cursor": _CAMPAIGNS_CURSOR}, "is a page of 'campaigns_list'", {"cursor"}),
    ("runs_list", {"cursor": _RUNS_CURSOR, "label": "baseline"}, "read with other filters", {"cursor"}),
    ("campaigns_list", {"cursor": "c2.!!"}, "is not a page cursor this build returned", {"cursor"}),
    ("campaigns_list", {"cursor": _CAMPAIGNS_CURSOR, "include_archived": True}, "read with other filters", {"cursor"}),
    (
        "campaign_record",
        {"bars_overridden": ["tone/accuracy", "tone"]},
        "which is not `<aspect>/<measure>`",
        {"bars_overridden"},
    ),
    ("campaign_record", {"bars_overridden": ["/accuracy"]}, "which is not `<aspect>/<measure>`", {"bars_overridden"}),
    (
        "judge_second",
        {"second_judge_config_ids": {"tone": "cfg-1"}},
        "must be namespaced by its scoring context",
        {"second_judge_config_ids"},
    ),
    (
        "judge_drift_check",
        {"second_judge_config_ids": {"chat.tone.x": "cfg-1"}},
        "must be namespaced by its scoring context",
        {"second_judge_config_ids"},
    ),
    ("campaign_export", {"built_by": "make_profile"}, "names a profile factory as module:callable", {"built_by"}),
    ("campaign_export", {"built_by": " :make"}, "names a profile factory as module:callable", {"built_by"}),
    (
        "scope_pivot",
        {"predicted_cost": {"cells": []}},
        "neither a launch estimate nor a cost estimate",
        {"predicted_cost"},
    ),
    ("arms_compare", {"arm_ids": ["a"]}, "arms_compare reads two distinct arms", {"arm_ids"}),
    ("arms_compare", {"arm_ids": ["a", "arm:a"]}, "names one arm twice", {"arm_ids"}),
    ("settle_cases", {"arm_ids": ["a", "{arm:a}"], "measure_key": "m"}, "names one arm twice", {"arm_ids"}),
]

#: Beside each rule, a call it admits: the call passes its parameters and reaches the host.
_ADMITTED: list[tuple[str, dict[str, Any]]] = [
    ("bars_propose", {"schedule": "nightly"}),
    ("report_read", {"format": "json", "include_sessions": True}),
    ("campaign_update", {"name": "renamed"}),
    ("campaign_update", {"control_from_run_id": None}),
    ("campaign_update", {"aspects": [{"margin": 5}], "arm_short_names": {"a": "A"}}),
    ("campaign_create", {"aspects": [], "aspects_from": ["0193a1b2-campaign"]}),
    ("campaign_record", {"made_by": "model", "call_model": "m", "on_behalf_of": "ana@example.com"}),
    ("campaign_record", {"made_by": "person", "person": "ana@example.com"}),
    ("campaign_disposition", {}),
    ("writer_case_mint", {"snapshot_id": _SNAPSHOT}),
    ("runs_attest", {"coordinate": "served_model", "served_model": "m-2026"}),
    ("runs_attest", {"measure_definitions": {"tone": "d"}}),
    ("scope_pivot", {"launched_run_ids": []}),
    ("scope_export", {"export_run_ids": ["r1"], "export_after_run_id": "r1", "export_after_case_id": "case-1"}),
    ("campaign_export", {"export_after_doc_type": "eval_run", "export_after_document_id": "d"}),
    ("run_launch", {**_CASE_SET, "spend_mode": "decision"}),
    ("launch_estimate", {"n_variations": 2}),
    ("sweep_launch", {**_CASE_SET}),
    ("blind_read_create", {**_RUNS}),
    ("blind_read_create", {**_CAMPAIGN, "candidate": "v2", "read_aspect": "tone"}),
    ("blind_read_answer", {"skip": True}),
    ("blind_read_sitting_answer", {"verdicts": {"A/chat.tone": "pass"}, "prefer": "B"}),
    ("claim_read_create", {**_RUNS, "per_stratum": {"supported": 5}}),
    ("claim_read_answer", {"skip": True}),
    ("claim_recheck", {**_CAMPAIGN, "read_aspect": "tone"}),
    ("label_queue_list", {**_READ, "rater": "ana"}),
    ("label_queue_list", {**_RUNS, "criteria": ["chat.tone"]}),
    ("label_queue_rate", {**_READ, "skip": True}),
    ("label_queue_rate", {**_CAMPAIGN, "draft_by": "m", "verdicts": {"A/chat.tone": "pass"}}),
    ("decision_sensitivity", {"parameter": "threshold:gate", "range_low": -3.0, "range_high": -1.0}),
    ("measure_read", {"by": "stratum", "statistics": ["vs_control"], "aspect_filter": "tone"}),
    ("measure_breakdown", {"slice_by": "stratum", "aspect_filter": "tone"}),
    ("settle_cases", {"arm_ids": ["a", "b"], "measure_key": "m"}),
    ("settle_cases", {"arm_ids": ["a"], "hypothetical_line": 0.5, "measure_key": "m"}),
    ("runs_list", {"cursor": _RUNS_CURSOR}),
    (
        "runs_list",
        {
            "cursor": encode_list_cursor("runs_list", {**_RUNS_FILTERS, "label": "baseline"}, None, "r"),
            "label": " baseline ",
        },
    ),
    ("campaigns_list", {"cursor": _CAMPAIGNS_CURSOR}),
    ("campaign_record", {"bars_overridden": ["tone/accuracy", "tone/latency/p95"]}),
    ("judge_second", {"second_judge_config_ids": {"chat.tone": "cfg-1"}}),
    ("judge_drift_check", {"second_judge_config_ids": {"chat.tone": "cfg-1"}}),
    ("campaign_export", {"built_by": "hosts.toy:profile"}),
    ("scope_pivot", {"predicted_cost": _COST_ESTIMATE, "launched_run_ids": ["r"]}),
    ("arms_compare", {"arm_ids": ["a", "arm:b"]}),
]


def _case_id(value: object) -> str:
    return value if isinstance(value, str) else ",".join(sorted(value)) if isinstance(value, set | dict) else ""


@pytest.mark.parametrize(("action", "arguments", "says", "parameters"), _REFUSED, ids=_case_id)
async def test_an_action_refuses_the_combination_its_operation_refuses_before_it_runs(
    action: str, arguments: dict[str, Any], says: str, parameters: set[str]
) -> None:
    declared = _tool_of(action).action(action)
    assert declared is not None
    # The parameters refuse it, so the refusal is made before the handler runs, not by the operation's own check.
    with pytest.raises(ValidationError, match=re.escape(says)):
        declared.params.model_validate(_arguments(action, arguments))
    outcome = await _call(action, arguments)
    assert outcome.refusal is not None and outcome.refusal.kind == "validation_failed", outcome.text
    assert outcome.refusal.status == 422
    assert says in outcome.text and "remedy:" in outcome.text, outcome.text
    assert outcome.recovery is not None and parameters <= set(outcome.recovery.parameters), outcome.recovery


@pytest.mark.parametrize(("action", "arguments"), _ADMITTED, ids=_case_id)
async def test_a_combination_the_operation_takes_reaches_the_host(action: str, arguments: dict[str, Any]) -> None:
    with pytest.raises(_ReachedTheHost):
        await _call(action, arguments)


def test_every_rule_has_a_call_it_admits() -> None:
    """Flips if a rule above stands with no call beside it showing what it lets through."""
    assert {action for action, *_ in _REFUSED} == {action for action, _ in _ADMITTED}


@pytest.mark.parametrize(
    ("parameter", "matches", "refused"),
    [
        ("bars_overridden", "tone/accuracy", "tone"),
        ("built_by", "hosts.toy:profile", "make_profile"),
    ],
)
def test_a_value_rule_the_schema_can_state_is_in_the_schema_the_model_reads(
    parameter: str, matches: str, refused: str
) -> None:
    """The pattern a parameter's schema states is the one its validator holds: a value it matches is taken, one it
    does not is refused."""
    schema = _tool_of("campaign_record" if parameter == "bars_overridden" else "campaign_export").input_schema()
    declared = schema["properties"][parameter]
    pattern = (declared.get("items") or declared)["pattern"]
    assert re.fullmatch(pattern, matches) and not re.fullmatch(pattern, refused)


def test_the_operations_keep_their_rules_for_a_host_that_calls_them() -> None:
    """The parameter models call the operations' own rules; the operations still refuse a host's direct call."""
    host = cast(EvalHost, _Tripwire())
    with pytest.raises(ValidationFailedError, match="neither was named"):
        bars_propose(host, None, "rules-scope")
    with pytest.raises(ValidationFailedError, match="over one source"):
        label_queue_list(host, "rules-scope", campaign_id="c", read_id="r")
    with pytest.raises(ValidationFailedError, match="names nothing to change"):
        campaign_update(host, "c", CampaignChanges(), "rules-scope", updated_by="host")
