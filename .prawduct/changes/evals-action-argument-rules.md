---
schema: 1
type: fix
scope: evals-action-argument-rules
date: 2026-12-24
title: An eval action's parameters refuse the argument combinations its operation refuses
closes: []
---
Twenty-five eval action parameter models (twenty-six actions) admitted combinations of arguments that their handlers,
or the operations they call, refused from the arguments alone: no source or two (bars_propose, blind_read_create, claim_read_create,
claim_recheck, label_queue_list, label_queue_rate, writer_case_mint), nothing to change or two changes that exclude each
other (campaign_update, campaign_create), a parameter that needs another (report_read, scope_pivot, scope_export,
campaign_export, campaign_record, campaign_disposition, runs_attest, run_launch, launch_estimate, sweep_launch), a skip
carrying an answer (blind_read_answer, blind_read_sitting_answer, claim_read_answer), and the analyst's ranges, slices
and lines (decision_sensitivity, measure_read, measure_breakdown, settle_cases). Each rule is now a named function of
the operation that states it; the operation calls it as before, and the parameter model calls it through
`refused_as_input`, so the action refuses the call before its handler runs, with the operation's own reason and remedy
and the parameters at fault as the recovery (`MountedTool.call`). No JSON-schema keyword is added.

`tests/enforcement/test_eval_action_params_hold_their_argument_rules.py` calls every action the catalogue and
`definition_drift_actions` ship, with its required parameters alone and with its example, on a host that trips on first
use, and fails one whose handler refuses such a call as invalid before using the host. Each combination rule is held by
`packages/evals/tests/test_action_argument_rules.py` through the mounted tool.

The single values a schema admitted and the operation refused on the value alone are held the same way: a list
cursor (runs_list, campaigns_list, decoded against the call's own filters, reading nothing), bars_overridden's
`<aspect>/<measure>` (campaign_record), a second judge's `<context>.<dim>` names (judge_second, judge_drift_check),
built_by's `module:callable` (campaign_export), predicted_cost's two shapes (scope_pivot), and arm_ids' count and
distinctness (arms_compare, settle_cases). Where JSON Schema can state the rule (the two patterns) the parameter's
schema states it, from the expression the rule matches with.

A remedy step's call, completed from its action's catalogue example, is one the action takes: the example gives a
value for every parameter the step leaves to its taker or to an earlier call (`needs`, `after`), which
`packages/evals/tests/test_caveat_list.py` asserts. campaign_update's example names the control (control_from_run_id,
beside a description) where it amended the question, so name_control's step and a confirmation's are no longer an
update naming nothing to change; campaign_create's declares the floor a confirmation leaves to its taker.

Not covered: a writer_promotion pairwise_job that names no job, which only the job store answers.

## Consumer note
None: a call breaking one of these rules is refused before its handler runs, with the text it was refused with before.
