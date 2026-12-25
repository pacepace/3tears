---
schema: 1
type: fix
scope: tears-tool-argument-rules
date: 2026-12-24
title: A TearsTool's argument rules are declared once and held before the tool runs
closes: []
---
`date_math`, `timezone_converter`, `unit_converter`, `report` and `workspace_create` refused argument combinations
their hand-written JSON schemas admitted. A TearsTool now declares such rules as `argument_rules`
(`threetears.tool_contract.argument_rules`: `at_least_one_of`, `never_together`, `needs`); `TearsTool.run` refuses a
call that breaks one before `execute`, coded `MALFORMED_REQUEST`, and `with_argument_rules` says each rule in the
descriptions of the arguments it names. No JSON-schema keyword is added. The argument-rules guard now walks every
TearsTool: each rule is said in its schema, and a schema requiring nothing with no at-least-one rule is listed with what
its tool does with the empty call.

## Consumer note
A refused call to the five is coded `MALFORMED_REQUEST` and never reaches `execute`. `TOOL_ERROR_PREFIX` now lives in
`threetears.tool_contract.tool`; the agent-tools name is the same object.
