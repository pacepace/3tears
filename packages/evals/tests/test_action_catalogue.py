"""The action catalogue: the engine's actions, the tools cut from them, help, and every refusal a call can meet.

Driven over the toy host through :meth:`MountedTool.call` — the one path every transport takes — so what
is pinned here holds for FastMCP (``test_fastmcp_transport.py``) and any adapter after it:

- **Every action is classed, and the tools split on class.** ``evals`` carries read, spend and write;
  ``evals_admin`` the destructive ones; a read-only tool only reads. The host supplies the prefix.
- **Help is generated from the catalogue**: an index grouped by workflow, and a page per action whose
  example is a call that validates.
- **Errors teach.** No action, an unknown one, one on another tool, an undeclared parameter, a bad
  value, an engine refusal — each says what was wrong and what would be right.
- **A host contributes actions** that mount and run like the engine's.
- **Every construction refusal fires** — a name that is not ``noun_verb``, an undescribed or nested or
  reserved parameter, a required one declaring ``null`` not given, a destructive action with no ``confirm``,
  long work that returns no job, an example that is not a valid call, a duplicate name, one parameter name
  meaning two things on a tool.
"""

from __future__ import annotations

import re
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, Field
from threetears.evals.actions import (
    Action,
    ActionCatalogue,
    Caller,
    HelpTopic,
    PermissionClass,
    ToolSpec,
    analyst_tools,
    eval_catalogue,
    read_only_tools,
    render_jobs_started,
    standard_tools,
)
from threetears.evals.actions.catalogue import catalogue_primer
from packages.evals.tests.catalogue_support import engine_actions_in_catalogue
from threetears.evals.actions.params import NullIsAValue, NullIsOmitted
from threetears.evals.actions.render import render_cited
from threetears.evals.kernel.errors import ValidationFailedError
from threetears.evals.ops import JobHandle, JobsStarted, OpsHost, RunLine
from threetears.evals.schema import DEFAULT_LAUNCH_K_RUNS
from threetears.evals.schema.base import EvalBaseModel

from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import CALLER, ops_fixture

#: The most characters a primer may run to: one client was measured cutting a server's instructions at 2,045
#: characters without a mark, and the catalogue holds a primer to 1,800 so it reaches a model whole.
PRIMER_BUDGET = 1_800


class _Echo(EvalBaseModel):
    """A host action's parameters."""

    note: str = Field(description="What to echo back.")


class _Echoed(EvalBaseModel):
    """A host action's result."""

    note: str
    scope_id: str


async def _echo(host: OpsHost, caller: Caller, params: _Echo) -> _Echoed:
    return _Echoed(note=params.note, scope_id=caller.scope_id)


def _action(**overrides: Any) -> Action:
    """A valid host action, with ``overrides`` applied — the subject of every construction refusal."""
    fields: dict[str, Any] = {
        "name": "note_echo",
        "summary": "Echo a note back.",
        "workflow": "Host",
        "permission": "read",
        "params": _Echo,
        "result": _Echoed,
        "handler": _echo,
        "render": lambda result: f"echo: {result.note}",
        "example": {"note": "hello"},
    }
    return Action(**(fields | overrides))


@pytest.fixture
def tools() -> dict[str, Any]:
    mounted = eval_catalogue().mount_all(standard_tools())
    return {tool.name: tool for tool in mounted}


# =============================================================================
# The catalogue, and the tools cut from it
# =============================================================================


def test_every_engine_action_is_noun_verb_and_classed() -> None:
    names = {action.name: action.permission for action in engine_actions_in_catalogue()}
    assert names == {
        "templates_list": "read",
        "judge_configs_list": "read",
        "runs_list": "read",
        "runs_unreadable": "read",
        "campaigns_list": "read",
        "case_sets_list": "read",
        "case_set_mint": "write",
        "run_launch": "spend",
        "sweep_launch": "spend",
        "launch_estimate": "read",
        "job_poll": "read",
        "job_cancel": "write",
        "job_resume": "spend",
        "jobs_resumable": "read",
        "run_get": "read",
        "results_list": "read",
        "result_get": "read",
        "campaign_create": "write",
        "campaign_update": "write",
        "campaign_runs_add": "write",
        "campaign_runs_remove": "write",
        "analysis_generate": "spend",
        "analysis_estimate": "read",
        "judge_second": "spend",
        "judge_second_estimate": "read",
        "judge_repeat": "spend",
        "judge_repeat_estimate": "read",
        "judge_repeat_agreement": "read",
        "judge_drift_check": "spend",
        "judge_temperature": "spend",
        "judge_temperature_estimate": "read",
        "analyses_list": "read",
        "insights_list": "read",
        "insight_get": "read",
        "analyses_undescribable": "read",
        "report_read": "read",
        "analyst_gaps_list": "read",
        "campaign_record": "write",
        "campaign_disposition": "write",
        "bars_propose": "read",
        "writer_template_create": "write",
        "writer_case_mint": "write",
        "writer_promotion": "read",
        "writer_pairwise": "spend",
        "judge_template_create": "write",
        "judge_cases_freeze": "write",
        "judge_cases_list": "read",
        "cases_rename": "write",
        "judge_case_author": "write",
        "judge_profiles_record": "write",
        "judge_profiles_list": "read",
        "scope_pivot": "read",
        "runs_compare": "read",
        "runs_bisect": "read",
        "scope_history": "read",
        "scope_frontier": "read",
        "scope_out_of_run_spend": "read",
        "scope_export": "read",
        "campaign_export": "read",
        "run_archive": "write",
        "run_label": "write",
        "campaign_archive": "write",
        "analysis_archive": "write",
        "result_regrade": "write",
        "result_regrade_claims": "spend",
        "run_remeasure": "write",
        "runs_attest": "write",
        "result_rate": "write",
        "result_rate_person": "write",
        "blind_read_create": "write",
        "blind_read_sheet": "read",
        "blind_read_answer": "write",
        "blind_read_sitting_create": "write",
        "blind_read_sitting": "read",
        "blind_read_sitting_answer": "write",
        "blind_read_review": "spend",
        "blind_read_close": "write",
        "blind_read_get": "read",
        "blind_reads_list": "read",
        "label_queue_list": "read",
        "label_queue_rate": "write",
        "claim_read_create": "write",
        "claim_read_sheet": "read",
        "claim_read_answer": "write",
        "claim_read_close": "write",
        "claim_read_repeat": "spend",
        "claim_recheck": "spend",
        "claim_read_get": "read",
        "claim_reads_list": "read",
        "writer_case_archive": "write",
        "run_delete": "destructive",
        "analysis_delete": "destructive",
        "insight_delete": "destructive",
    }
    assert {action.name for action in engine_actions_in_catalogue() if action.long_running} == {
        "run_launch",
        "sweep_launch",
        "job_resume",
        "analysis_generate",
        "judge_second",
        "judge_repeat",
        "judge_drift_check",
        "judge_temperature",
        "writer_pairwise",
        "blind_read_review",
        "claim_read_repeat",
        "result_regrade_claims",
        "claim_recheck",
    }
    assert {action.name for action in engine_actions_in_catalogue() if action.permission == "spend"} == {
        action.name for action in engine_actions_in_catalogue() if action.long_running
    }, "no engine spend action waits on a model in its call"


def test_the_standard_tools_split_on_class_and_take_the_hosts_prefix() -> None:
    evals, admin = eval_catalogue().mount_all(standard_tools("lab"))
    assert (evals.name, admin.name) == ("lab", "lab_admin")
    assert {action.permission for action in evals.actions} == {"read", "spend", "write"}
    assert [action.name for action in admin.actions] == ["run_delete", "analysis_delete", "insight_delete"]
    assert evals.hints.open_world and not evals.hints.destructive and not evals.hints.read_only
    assert admin.hints.destructive
    assert not evals.hints.idempotent, "a spend starts work again on every call"
    assert not admin.hints.idempotent, "no engine delete declares itself idempotent"


def test_a_read_only_tool_carries_only_reads() -> None:
    (tool,) = eval_catalogue().mount_all(read_only_tools())
    assert tool.hints.read_only and tool.hints.idempotent
    assert {action.permission for action in tool.actions} == {"read"}
    assert tool.action("run_launch") is None and tool.action("job_poll") is not None


def test_the_input_schema_is_the_action_enum_and_the_flat_parameters(tools: dict[str, Any]) -> None:
    schema = tools["evals"].input_schema()
    assert schema["required"] == ["action"] and schema["additionalProperties"] is False
    assert schema["properties"]["action"]["enum"][0] == "help"
    assert set(schema["properties"]["action"]["enum"][1:]) == {a.name for a in tools["evals"].actions}
    flat = {name for name in schema["properties"] if name not in {"action", "topic"}}
    declared = {name for action in tools["evals"].actions for name in action.params.model_fields}
    assert flat == declared
    assert all(schema["properties"][name]["description"] for name in flat)


class _NoteRequired(EvalBaseModel):
    note: str = Field(min_length=1, description="A note.")


class _NoteCleared(EvalBaseModel):
    note: Annotated[str | None, Field(min_length=1, description="A note."), NullIsAValue()] = None


def test_a_parameter_whose_null_means_something_is_published_as_admitting_it(tools: dict[str, Any]) -> None:
    """``campaign_update`` tells a null ``control_from_run_id`` from an omitted one, so the model is shown null is
    accepted there; an optional parameter whose null says nothing more than leaving it out is not."""
    properties = tools["evals"].input_schema()["properties"]
    control = properties["control_from_run_id"]
    assert control["anyOf"] == [{"minLength": 1, "type": "string"}, {"type": "null"}]
    assert control["description"] and "default" not in control and "title" not in control
    for unmarked in ("name", "description", "question", "aspect"):
        assert "anyOf" not in properties[unmarked], unmarked


def test_a_parameter_one_action_requires_and_another_clears_with_null_is_one_parameter() -> None:
    catalogue = ActionCatalogue(
        [
            _action(params=_NoteRequired, example={"note": "x"}),
            _action(name="note_clear", params=_NoteCleared, example={"note": None}),
        ]
    )
    tool = catalogue.mount(ToolSpec(name="notes", description="d", permissions=frozenset({"read"})))
    assert tool.input_schema()["properties"]["note"]["anyOf"] == [{"minLength": 1, "type": "string"}, {"type": "null"}]


# =============================================================================
# Help, generated
# =============================================================================


async def test_help_is_the_index_grouped_by_workflow(tools: dict[str, Any]) -> None:
    outcome = await tools["evals"].call({"action": "help"}, host=off_loop(ops_fixture).host, caller=CALLER)
    assert not outcome.is_error
    text = outcome.text
    for heading in ("## Find what is there", "## Run and watch", "## Analyse and report", "## Curate"):
        assert heading in text
    for action in tools["evals"].actions:
        assert f"- {action.name} ({action.permission}" in text
    assert text.index("## Run and watch") < text.index("- run_launch") < text.index("## Analyse and report")
    assert "run_delete" not in text, "the destructive actions are another tool's"


async def test_a_help_page_carries_the_parameters_and_an_example(tools: dict[str, Any]) -> None:
    outcome = await tools["evals"].call(
        {"action": "help", "topic": "run_launch"}, host=off_loop(ops_fixture).host, caller=CALLER
    )
    assert "- template_id (string, required): A template's id" in outcome.text
    assert f"- k_runs (integer, default {DEFAULT_LAUNCH_K_RUNS})" in outcome.text
    assert "poll each with action='job_poll'" in outcome.text
    assert 'Example: {"action": "run_launch", "template_id": "tmpl-1"' in outcome.text


def test_every_example_is_a_call_its_action_accepts() -> None:
    """The example help prints is held at construction; this proves the hold covers every engine action."""
    for action in engine_actions_in_catalogue():
        action.params.model_validate(dict(action.example))


# =============================================================================
# Errors that teach
# =============================================================================


async def _call(tool: Any, arguments: dict[str, Any]) -> Any:
    return await tool.call(arguments, host=off_loop(ops_fixture).host, caller=CALLER)


async def test_no_action_is_refused_with_the_valid_actions(tools: dict[str, Any]) -> None:
    outcome = await _call(tools["evals"], {"run_id": "x"})
    assert outcome.is_error and "name the action to run" in outcome.text
    assert "valid actions: help, templates_list" in outcome.text


async def test_an_unknown_action_is_refused_with_the_valid_actions(tools: dict[str, Any]) -> None:
    outcome = await _call(tools["evals"], {"action": "runs_lst"})
    assert outcome.is_error and "there is no action 'runs_lst'" in outcome.text
    assert "runs_list" in outcome.text


async def test_an_action_on_another_tool_is_refused_saying_where_it_lives(tools: dict[str, Any]) -> None:
    outcome = await _call(tools["evals"], {"action": "run_delete", "run_id": "r", "confirm": "r"})
    assert outcome.is_error
    assert "run_delete is a destructive action, and tool evals carries read, spend, write actions only" in outcome.text


async def test_an_undeclared_parameter_is_refused_with_the_valid_set(tools: dict[str, Any]) -> None:
    """``confirm`` is a parameter of the tool next door, and ``run_id`` of a sibling: neither is ``runs_list``'s."""
    outcome = await _call(tools["evals"], {"action": "runs_list", "run_id": "r", "confirm": "r"})
    assert outcome.is_error and outcome.structured is None
    assert outcome.text.startswith("refused: runs_list does not take confirm, run_id.")
    assert "- status (" in outcome.text and "- include_archived (" in outcome.text
    assert 'Example: {"action": "runs_list", "status": "completed"}' in outcome.text


async def test_a_value_that_does_not_validate_is_refused_naming_the_parameter(tools: dict[str, Any]) -> None:
    outcome = await _call(tools["evals"], {"action": "runs_list", "status": "done"})
    assert outcome.is_error and "runs_list was called with values it cannot take" in outcome.text
    assert "- status:" in outcome.text and "runs_list accepts:" in outcome.text


async def test_runs_list_takes_a_spend_mode_filter_and_not_stated_lists_the_runs_stored_before_it(
    tools: dict[str, Any],
) -> None:
    outcome = await _call(tools["evals"], {"action": "runs_list", "spend_mode_filter": "not_stated"})
    assert not outcome.is_error, outcome.text
    assert outcome.structured["spend_mode"] == "not_stated"
    assert outcome.structured["runs"], "the fixture's runs were stored before a launch recorded a mode"
    assert all(line["spend_mode"] is None for line in outcome.structured["runs"])
    monitoring = await _call(tools["evals"], {"action": "runs_list", "spend_mode_filter": "monitoring"})
    assert monitoring.structured["runs"] == []


async def test_a_missing_required_parameter_is_refused_naming_it(tools: dict[str, Any]) -> None:
    outcome = await _call(tools["evals"], {"action": "run_get"})
    assert outcome.is_error and "- run_id: Field required" in outcome.text


async def test_an_engine_refusal_is_a_refused_call_with_the_engines_reason(tools: dict[str, Any]) -> None:
    outcome = await _call(tools["evals"], {"action": "run_get", "run_id": "no-such-run"})
    assert outcome.is_error and outcome.structured is None
    assert outcome.text.startswith("refused: run_get: ") and "'no-such-run' not found" in outcome.text
    assert outcome.text.splitlines()[-1] == "remedy: runs_list names this scope's runs"


async def test_a_destructive_action_refuses_a_confirm_that_does_not_echo_the_id(tools: dict[str, Any]) -> None:
    fixture = off_loop(ops_fixture)
    run_id = fixture.campaign.run_ids[0]
    outcome = await tools["evals_admin"].call(
        {"action": "run_delete", "run_id": run_id, "confirm": "yes"}, host=fixture.host, caller=CALLER
    )
    assert outcome.is_error and run_id in outcome.text
    assert off_loop(fixture.host.eval_host.storage.load_eval_run, run_id, CALLER.scope_id) is not None, (
        "nothing was destroyed"
    )


async def test_help_refuses_a_parameter_it_does_not_take_and_a_topic_it_does_not_have(tools: dict[str, Any]) -> None:
    extra = await _call(tools["evals"], {"action": "help", "run_id": "r"})
    assert extra.is_error and "help takes only `topic`" in extra.text
    unknown = await _call(tools["evals"], {"action": "help", "topic": "run_delete"})
    assert unknown.is_error and "is a destructive action" in unknown.text


async def test_a_result_carries_its_text_and_its_model_as_data(tools: dict[str, Any]) -> None:
    fixture = off_loop(ops_fixture)
    run_id = fixture.campaign.run_ids[0]
    outcome = await tools["evals"].call(
        {"action": "run_archive", "run_id": run_id, "archived": True}, host=fixture.host, caller=CALLER
    )
    assert not outcome.is_error and outcome.action == "run_archive"
    assert RunLine.model_validate(outcome.structured).archived is True
    assert {f"id: {run_id}", "archived: True"} <= set(outcome.text.splitlines()), "the text carries the facts"


# =============================================================================
# A host's own actions
# =============================================================================


async def test_a_host_action_mounts_and_runs_like_the_engines() -> None:
    (tool,) = eval_catalogue((_action(),)).mount_all(read_only_tools())
    outcome = await tool.call({"action": "note_echo", "note": "hi"}, host=off_loop(ops_fixture).host, caller=CALLER)
    assert (outcome.text, outcome.structured) == ("echo: hi", {"note": "hi", "scope_id": CALLER.scope_id})
    assert "- note_echo (read): Echo a note back." in tool.help_index()


def test_a_host_action_cannot_take_an_engine_actions_name() -> None:
    with pytest.raises(ValueError, match="two actions are named 'run_get'"):
        eval_catalogue((_action(name="run_get"),))


def test_help_cannot_be_declared() -> None:
    """``help`` is generated per tool; the noun_verb rule is what keeps an action from taking its name."""
    with pytest.raises(ValueError, match="action 'help': an action is named noun_verb"):
        _action(name="help")


# =============================================================================
# Construction refusals
# =============================================================================


class _Nested(EvalBaseModel):
    inner: _Echo = Field(description="A nested model.")


class _Undescribed(EvalBaseModel):
    note: str


class _Reserved(EvalBaseModel):
    topic: str = Field(description="Collides with help's.")


class _RequiredNullIsOmitted(EvalBaseModel):
    note: Annotated[str | None, Field(description="Required, so null cannot read as left out."), NullIsOmitted()]


class _OptionalConfirm(EvalBaseModel):
    confirm: str | None = Field(default=None, description="Optional, which a destructive action may not be.")


class _Page(EvalBaseModel):
    """A page of notes."""

    notes: list[str]
    next_offset: int | None


class _PageParams(EvalBaseModel):
    """A page's parameters: what to echo, and where the page starts."""

    note: str = Field(description="What to echo back.")
    offset: int = Field(default=0, description="Where the page starts.")


class _OtherMeaning(EvalBaseModel):
    note: int = Field(description="A note, but a number.")


async def _no_path(stage: Any) -> dict[str, Any]:
    del stage
    return {"note": "x"}


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"name": "echo"}, "named noun_verb"),
        ({"name": "Note_Echo"}, "named noun_verb"),
        ({"summary": "two\nlines"}, "one non-blank line"),
        ({"summary": "  "}, "one non-blank line"),
        ({"permission": "admin"}, "class 'admin' is none of"),
        ({"params": _Undescribed, "example": {"note": "x"}}, "note is not"),
        ({"params": _Nested, "example": {"inner": {"note": "x"}}}, "parameters are flat"),
        ({"params": _Reserved, "example": {"topic": "x"}}, "topic is reserved"),
        (
            {"params": _RequiredNullIsOmitted, "example": {"note": "x"}},
            "note declares null not given .* but is required",
        ),
        ({"permission": "destructive"}, "declares a required `confirm`"),
        ({"permission": "destructive", "params": _OptionalConfirm, "example": {}}, "declares a required `confirm`"),
        ({"long_running": True}, "long work returns JobsStarted"),
        ({"result": JobsStarted}, "long work returns JobsStarted"),
        ({"example": {"note": "x", "extra": 1}}, "its example is not a valid call"),
        ({"example": {}}, "its example is not a valid call"),
        ({"paged": True}, "a paged action takes an `offset` and returns a `next_offset`"),
        ({"paged": True, "result": _Page}, "_Echo or _Page does not"),
        ({"paged": True, "params": _PageParams, "result": _Page}, "_Page declares no page_unit"),
        ({"result": _Page, "render": render_cited}, "_Page is a page .next_offset.: declare paged=True"),
        ({"idempotent": True}, "a read is idempotent by its class"),
        ({"idempotent": True, "permission": "spend", "happy_path": _no_path}, "idempotent is declared by a write"),
        (
            {"idempotent": True, "permission": "write", "result": JobsStarted, "long_running": True},
            "idempotent is declared by a write or destructive action that starts no long work",
        ),
    ],
)
def test_an_action_no_transport_could_mount_honestly_is_refused(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _action(**overrides)


async def _start_note(host: OpsHost, caller: Caller, params: _Echo) -> JobsStarted:
    return JobsStarted(jobs=[JobHandle(job_id="action:n1", kind="action", target_id="note_digest")])


def test_long_work_reads_back_as_the_jobs_it_started_with_no_render_declared() -> None:
    """Every action returning JobsStarted needs the same render, so a host's long action is given it."""
    action = Action(
        name="note_digest",
        summary="Digest a note, as a job.",
        workflow="Host",
        permission="write",
        params=_Echo,
        result=JobsStarted,
        handler=_start_note,
        example={"note": "hello"},
        long_running=True,
    )
    started = JobsStarted(jobs=[JobHandle(job_id="action:n1", kind="action", target_id="note_digest")])

    assert action.render is render_jobs_started
    assert action.render(started) == (
        "started 1 job(s):\n- action:n1 (action note_digest)\nPoll each with action='job_poll', job_id='<id>' until "
        "it reads done."
    )


def test_every_engine_action_that_starts_jobs_reads_them_back_the_one_way() -> None:
    assert {
        a.name for a in engine_actions_in_catalogue() if a.long_running and a.render is not render_jobs_started
    } == set()


def test_a_short_action_declaring_no_render_is_refused() -> None:
    """The jobs-started render reads only JobsStarted; an action whose result is anything else says how it reads."""
    with pytest.raises(ValueError, match="declares its render"):
        Action(
            name="note_echo",
            summary="Echo a note back.",
            workflow="Host",
            permission="read",
            params=_Echo,
            result=_Echoed,
            handler=_echo,
            example={"note": "hello"},
        )


def test_no_engine_parameter_is_described_by_the_action_that_takes_it() -> None:
    """A host merging these actions with its own shows the model one description per parameter name (#815).

    A description that says what its action does with the value ("The case to rename") cannot be shared by a
    host action using the same name for another purpose; it says what the value is.
    """
    named_by_action = []
    for action in engine_actions_in_catalogue():
        verb = action.name.rsplit("_", 1)[1]
        for field_name, field in action.params.model_fields.items():
            if re.search(rf"\bto {verb}\b", field.description or ""):
                named_by_action.append(f"{action.name}.{field_name}: {field.description}")
    assert named_by_action == []


def test_the_valid_action_the_refusals_start_from_is_accepted() -> None:
    """The control: every refusal above differs from this action by its override alone."""
    assert _action().name == "note_echo"


def test_a_tool_is_idempotent_when_every_action_is_a_read_or_a_write_declared_so() -> None:
    reads = ToolSpec(name="notes", description="d", permissions=frozenset({"read", "write"}))
    declared = _action(name="note_keep", permission="write", idempotent=True)
    undeclared = _action(name="note_add", permission="write")
    assert ActionCatalogue([_action(), declared]).mount(reads).hints.idempotent
    assert not ActionCatalogue([_action(), declared, undeclared]).mount(reads).hints.idempotent


def test_one_parameter_name_meaning_two_things_on_a_tool_is_refused() -> None:
    catalogue = ActionCatalogue([_action(), _action(name="note_count", params=_OtherMeaning, example={"note": 1})])
    with pytest.raises(ValueError, match="parameter 'note' means two things — note_echo declares"):
        catalogue.mount(read_only_tools()[0])


def test_the_same_name_on_two_tools_may_mean_two_things() -> None:
    """One meaning per TOOL: the read tool and the admin tool never share an input schema."""
    other = _action(name="note_count", params=_OtherMeaning, example={"note": 1}, permission="write")
    catalogue = ActionCatalogue([_action(), other])
    catalogue.mount(ToolSpec(name="reads", description="d", permissions=frozenset({"read"})))
    catalogue.mount(ToolSpec(name="writes", description="d", permissions=frozenset({"write"})))


def test_a_tool_with_no_action_of_its_classes_is_refused() -> None:
    with pytest.raises(ValueError, match="no action has those classes"):
        ActionCatalogue([_action()]).mount(ToolSpec(name="t", description="d", permissions=frozenset({"spend"})))


def test_a_tool_cut_to_workflows_mounts_their_actions_alone() -> None:
    catalogue = ActionCatalogue(
        [_action(), _action(name="note_count", workflow="Count", params=_OtherMeaning, example={"note": 1})]
    )
    counts = catalogue.mount(
        ToolSpec(
            name="t", description="d", permissions=frozenset({"read"}), workflows=frozenset({"Count"}), left_out="w"
        )
    )
    assert [action.name for action in counts.actions] == ["note_count"], "and 'note' means one thing on it"
    with pytest.raises(ValueError, match=r"no action has those classes in workflows \['Elsewhere'\]"):
        catalogue.mount(
            ToolSpec(
                name="t",
                description="d",
                permissions=frozenset({"read"}),
                workflows=frozenset({"Elsewhere"}),
                left_out="w",
            )
        )


def test_a_tool_cut_to_workflows_says_in_one_line_why_its_role_goes_without_the_others_and_only_it_does() -> None:
    reads: frozenset[PermissionClass] = frozenset({"read"})
    for left_out in ("", "  ", "two\nlines"):
        with pytest.raises(ValueError, match="left_out"):
            ToolSpec(name="t", description="d", permissions=reads, workflows=frozenset({"Count"}), left_out=left_out)
    with pytest.raises(ValueError, match="left_out"):
        ToolSpec(name="t", description="d", permissions=reads, left_out="a tool of every workflow leaves none out")


class _Counted(EvalBaseModel):
    """A host action's result that refuses."""

    note: str


async def _refers_to_echo(host: OpsHost, caller: Caller, params: _Echo) -> _Counted:
    raise ValidationFailedError("nothing to count", remedy="echo the note first with note_echo, then count it")


async def test_an_action_a_role_goes_without_is_refused_with_why_and_a_remedy_needing_one_is_what_it_does_instead() -> (
    None
):
    count = _action(name="note_count", workflow="Count", result=_Counted, handler=_refers_to_echo)
    catalogue = ActionCatalogue([_action(), count])
    why = "a counter counts what it is given and echoes nothing; ask the echoing role for the note"
    reads: frozenset[PermissionClass] = frozenset({"read"})
    tool = catalogue.mount(
        ToolSpec(name="counter", description="d", permissions=reads, workflows=frozenset({"Count"}), left_out=why)
    )
    whole = catalogue.mount(ToolSpec(name="whole", description="d", permissions=reads))

    called = await _call(tool, {"action": "note_echo", "note": "x"})
    assert called.is_error and called.text.splitlines()[0] == (
        f"refused: note_echo is not on tool counter: {why}. valid actions: help, note_count."
    )
    assert "call it on" not in called.text, "the role has no other tool to be sent to"
    asked = await _call(tool, {"action": "help", "topic": "note_echo"})
    assert asked.is_error and why in asked.text

    remedied = await _call(tool, {"action": "note_count", "note": "x"})
    assert remedied.is_error and remedied.text == f"refused: note_count: nothing to count\nremedy: {why}"
    on_whole = await _call(whole, {"action": "note_count", "note": "x"})
    assert "remedy: echo the note first with note_echo, then count it" in on_whole.text, "the control"


async def test_help_serves_a_reference_topic_beside_the_actions_and_lists_it() -> None:
    written: list[str] = []

    def glossary() -> str:
        written.append("written")
        return "a note is what note_echo echoes"

    topic = HelpTopic(name="glossary", summary="What the words mean.", text=glossary)
    spec = ToolSpec(name="notes", description="d", permissions=frozenset({"read"}), topics=(topic,))
    tool = ActionCatalogue([_action()]).mount(spec)
    assert written == [], "a topic's page is written only when asked for"
    assert "## Reference\n- glossary: What the words mean." in tool.help_index()
    assert "a reference topic" in tool.input_schema()["properties"]["topic"]["description"]
    page = await _call(tool, {"action": "help", "topic": "glossary"})
    assert (page.text, page.is_error, written) == ("a note is what note_echo echoes", False, ["written"])
    unknown = await _call(tool, {"action": "help", "topic": "glosary"})
    assert unknown.is_error and unknown.text.splitlines()[0].endswith("Reference topics: glossary.")
    assert unknown.recovery is not None and unknown.recovery.valid_values == ("note_echo", "glossary")


async def test_a_paged_topic_serves_its_index_and_each_page_and_refuses_a_page_it_lacks() -> None:
    written: list[str] = []

    def pages() -> dict[str, str]:
        written.append("pages")
        return {"nouns": "a note is a noun", "verbs": "echo is a verb"}

    topic = HelpTopic(name="glossary", summary="What the words mean.", text=lambda: "nouns and verbs", pages=pages)
    spec = ToolSpec(name="notes", description="d", permissions=frozenset({"read"}), topics=(topic,))
    tool = ActionCatalogue([_action()]).mount(spec)
    assert written == [], "a topic's pages are written only when one is asked for"
    assert "- glossary: What the words mean. An index: its pages are topic='glossary.<page>'." in tool.help_index()
    index = await _call(tool, {"action": "help", "topic": "glossary"})
    assert (index.text, index.is_error, written) == ("nouns and verbs", False, [])
    page = await _call(tool, {"action": "help", "topic": "glossary.verbs"})
    assert (page.text, page.is_error, written) == ("echo is a verb", False, ["pages"])
    missing = await _call(tool, {"action": "help", "topic": "glossary.adverbs"})
    assert missing.is_error and missing.refusal is not None and missing.refusal.kind == "validation_failed"
    assert missing.text.splitlines()[0] == (
        "refused: reference topic glossary has no page 'adverbs'. Its pages: glossary.nouns, glossary.verbs; "
        "topic='glossary' is its index."
    )
    assert missing.recovery is not None and missing.recovery.valid_values == ("glossary.nouns", "glossary.verbs")
    assert missing.text.splitlines()[-1].startswith("recovery: ")
    unpaged = HelpTopic(name="terms", summary="s", text=lambda: "t")
    plain = ActionCatalogue([_action()]).mount(
        ToolSpec(name="notes", description="d", permissions=frozenset({"read"}), topics=(unpaged,))
    )
    dotted = await _call(plain, {"action": "help", "topic": "terms.nouns"})
    assert dotted.is_error and dotted.text.splitlines()[0].endswith("Reference topics: terms."), (
        "a topic of one page has no pages: a dotted name is an unknown topic"
    )


async def test_a_tool_with_no_topics_keeps_its_help_as_it_was(tools: dict[str, Any]) -> None:
    index = tools["evals"].help_index()
    assert "## Reference" not in index
    assert index.endswith("For one action's parameters and an example: action='help', topic='<action>'.")
    assert tools["evals"].input_schema()["properties"]["topic"]["description"] == (
        "help only: the action to explain, by name."
    )
    unknown = await _call(tools["evals"], {"action": "help", "topic": "nothing_here"})
    assert "Reference topics" not in unknown.text


def test_a_malformed_or_colliding_help_topic_is_refused() -> None:
    with pytest.raises(ValueError, match="is not a lowercase identifier other than 'help'"):
        HelpTopic(name="help", summary="s", text=str)
    with pytest.raises(ValueError, match="the summary is one non-blank line"):
        HelpTopic(name="glossary", summary="two\nlines", text=str)
    topic = HelpTopic(name="glossary", summary="s", text=str)
    with pytest.raises(ValueError, match="two help topics share a name"):
        ToolSpec(name="t", description="d", permissions=frozenset({"read"}), topics=(topic, topic))
    named = HelpTopic(name="note_echo", summary="s", text=str)
    with pytest.raises(ValueError, match="help topic note_echo is named as one of its actions"):
        ActionCatalogue([_action()]).mount(
            ToolSpec(name="t", description="d", permissions=frozenset({"read"}), topics=(named,))
        )


@pytest.mark.parametrize(
    "specs",
    [
        pytest.param((*standard_tools(), *analyst_tools()), id="every tool a host mounts"),
        pytest.param((*standard_tools(), *analyst_tools(role="editor")), id="with the editor's cut"),
        pytest.param(read_only_tools(), id="read-only"),
    ],
)
def test_the_primer_names_help_first_every_tool_and_its_rules_within_its_budget(specs: tuple[ToolSpec, ...]) -> None:
    tools = eval_catalogue().mount_all(specs)
    primer = catalogue_primer(tools)
    lines = primer.splitlines()
    assert len(primer) <= PRIMER_BUDGET, f"{len(primer)} characters"
    assert "action='help'" in lines[0], "how to get help opens the primer"
    for tool in tools:
        assert f"- {tool.name}: {tool.spec.description} Call action='help' first." in lines
        for topic in tool.spec.topics:
            assert f"{topic.name} ({tool.name})" in lines[1], "a reference topic is named in the opening lines"
        for rule in tool.spec.constraints:
            assert f"- {tool.name}: {rule}" in lines
    assert any(line.startswith("- A refused call ends with recovery: {...}") for line in lines)
    launches = any(action.long_running for tool in tools for action in tool.actions)
    assert ("- Long work starts a job: poll it with action='job_poll' until it reads done." in lines) == launches
    deletes = any(tool.hints.destructive for tool in tools)
    assert any("needs `confirm` echoing the id it destroys" in line for line in lines) == deletes


def test_the_analyst_tools_rules_are_in_its_help_index() -> None:
    (spec,) = analyst_tools()
    index = eval_catalogue().mount(spec).help_index()
    assert spec.constraints and "## Rules\n" + "\n".join(f"- {rule}" for rule in spec.constraints) in index


def test_a_primer_past_its_budget_or_naming_no_tool_is_refused() -> None:
    wordy = ToolSpec(name="notes", description="A note. " * 300, permissions=frozenset({"read"}))
    with pytest.raises(ValueError, match="past the 1800 a client is known to deliver whole"):
        catalogue_primer([ActionCatalogue([_action()]).mount(wordy)])
    with pytest.raises(ValueError, match="none were given"):
        catalogue_primer([])
    with pytest.raises(ValueError, match="each constraint is one non-blank line"):
        ToolSpec(name="t", description="d", permissions=frozenset({"read"}), constraints=("two\nlines",))


def test_two_tools_with_one_name_are_refused() -> None:
    with pytest.raises(ValueError, match="two tools share a name"):
        eval_catalogue().mount_all([*read_only_tools(), *read_only_tools()])


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"name": "Evals", "description": "d", "permissions": frozenset({"read"})}, "not a lowercase identifier"),
        ({"name": "evals", "description": " ", "permissions": frozenset({"read"})}, "the description is blank"),
        ({"name": "evals", "description": "d", "permissions": frozenset()}, "it mounts one or more of"),
        ({"name": "evals", "description": "d", "permissions": frozenset({"admin"})}, "it mounts one or more of"),
        (
            {"name": "evals", "description": "d", "permissions": frozenset({"read"}), "workflows": frozenset()},
            "workflows",
        ),
        (
            {"name": "evals", "description": "d", "permissions": frozenset({"read"}), "workflows": frozenset({" "})},
            "workflows names one or more workflows, none blank",
        ),
    ],
)
def test_a_malformed_tool_is_refused(fields: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        ToolSpec(**fields)


@pytest.mark.parametrize("identity", ["", "  "])
def test_a_caller_names_who_is_calling(identity: str) -> None:
    with pytest.raises(ValueError, match="identity is blank"):
        Caller(scope_id="s", identity=identity)


def test_a_flat_parameter_model_is_any_pydantic_model() -> None:
    """A host's parameters need not use the engine's base: any flat, described model mounts."""

    class Plain(BaseModel):
        note: str = Field(description="What to echo back.")

    assert _action(params=Plain).params is Plain
