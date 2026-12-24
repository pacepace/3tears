---
schema: 1
type: feature
scope: deepseek-native-written-calls
date: 2026-12-22
title: DeepSeek's native tool-call block is read as a written call
---
`threetears.models.written_tool_calls` gains DeepSeek's native block (`<｜tool▁calls▁begin｜>` …
`<｜tool▁calls▁end｜>`, each call `<｜tool▁call▁begin｜>` … `<｜tool▁call▁end｜>`), the grammar of scriob's
production incident (DeepSeek through OpenRouter, 2026-07-22). Two rows in `WRITTEN_CALL_OPENERS`, a strip rule (an
unclosed block or call runs to the end, leftover tokens removed) and a parse rule for the V3 and V3.1 bodies. Arguments
must be a JSON object; anything else makes no call (#1644). The stream hold needs no change: it reads the opener
table. The issue's optional strict stream mode (drop markup it cannot promote instead of releasing it) is not in this
change: it needs a field on the provider classes. Tests: `packages/models/tests/unit/models/test_written_tool_calls.py`
(DeepSeek cases and the opener-agreement table) and
`test_written_tool_calls_from_providers.py::test_deepseeks_native_block_split_mid_token_is_held_and_handed_back`.

## Consumer note

A model with `recover_written_tool_calls` now promotes a DeepSeek-native call to a bound tool. Nothing to do.
