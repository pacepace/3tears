---
schema: 1
type: fix
scope: tool-argument-rules
date: 2026-12-24
title: A tool's argument schema refuses the argument combinations its tool refused
closes: []
---
Tool input models admitted calls their tools then refused: the empty call to update_todo, remove_todo,
complete_todo and wake_fires, both ids to wake_fires, a value with the flag that clears it to wake_schedule_update and
webhook_subscription_update, a skill with no payload or with a body and a tool, and memory_update with only an empty
memory_type or alias. Each rule is now declared on the model with the TearsTools' rule type: the model mixes in
`HoldsArgumentRules` and declares `argument_rules`, which refuse the call before the tool runs in the TearsTool's
words, naming the fields to give, and end each named field's description with the rule. "Given" has the TearsTool's
one meaning (present, not blank or empty, not the field's default). That also says two rules the descriptions had
left out: memory_update's at-least-one, and skill_update's body-or-tool. memory_search and memory_recall hold theirs
the same way. No JSON-schema keyword is added, so no provider sees a different schema shape. `ToolExecutor` logs a
call its input schema refuses at INFO and keeps ERROR for a failure inside the tool.

`tests/enforcement/test_tool_inputs_hold_their_argument_rules.py` derives every tool input model from the sources'
`args_schema=` and fails one that admits the empty call unless its tool answers it, one whose declared rule its
descriptions do not say, and a hand-written model validator not listed as judging one value.

The TearsTools with hand-written JSON schemas (date_math, timezone_converter, unit_converter, report,
workspace_create) hold theirs through `argument_rules` (tears-tool-argument-rules). Not covered: the evals actions'
params models.

## Consumer note
A refused call raises `ValidationError` from the tool where it returned a `[TOOL ERROR]` text. A `POST /skills` body
with no payload, or a body and a tool, fails `CreateSkillRequest` validation. agent-wake, agent-skills and
agent-memory depend on 3tears-tool-contract.
