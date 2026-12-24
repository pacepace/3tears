---
schema: 1
type: feature
scope: drop-unpromoted-written-calls
date: 2026-12-22
title: A model can cut written-call markup it cannot promote
---
`drop_unpromoted_written_calls`: a `create_chat_model` argument and a field on the OpenAI, Anthropic, OpenRouter and
Claude subscription models, beside `recover_written_tool_calls`. With recovery on, markup the stream filter or
`promote_written_tool_calls` (`drop_unpromoted=`) cannot promote is cut, keeping only the prose around it, instead of
released as written. That covers a call to a tool that was not bound and markup echoed beside a call the model made.
It is the strict stream mode #1644 asked for: scriob kept a filter of its own only to do this. Stacked on #1639; no
negotiation code touched. Tests: `TestDroppingWhatCannotBePromoted` in
`packages/models/tests/unit/models/test_written_tool_calls_from_providers.py` and `TestDroppingUnpromotedMarkup` in
`test_written_tool_calls.py`.

## Consumer note

Off by default; nothing changes unless a caller sets it.
