---
schema: 1
type: fix
scope: models-overrides-and-openrouter
date: 2026-12-01
title: models: override cache prices, OpenRouter mid-stream errors, and max_retries=0 as one attempt
---
`CapabilityOverride` takes the prompt-cache read and write prices, and `get_capabilities` applies them (#1315).
An OpenRouter error chunk mid-stream (`finish_reason: "error"`) raises `ModelProviderError` (or
`ModelRateLimitError` for a 429) instead of ending the stream as if the answer were whole (#1311).

## Consumer note
A host that prices a model through `register_capability_override` and sees prompt-cache traffic sets
`cost_per_cache_read_token` and `cost_per_cache_write_token` on the override. A caller streaming from
OpenRouter gets a raised provider error where it used to get a truncated answer.
