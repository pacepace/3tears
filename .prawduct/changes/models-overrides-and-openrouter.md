---
schema: 1
type: fix
scope: models-overrides-and-openrouter
date: 2026-12-01
title: models: override cache prices, OpenRouter mid-stream errors, and max_retries=0 as one attempt
---
`CapabilityOverride` takes the prompt-cache read and write prices, and `get_capabilities` applies them (#1315).

## Consumer note
A host that prices a model through `register_capability_override` and sees prompt-cache traffic sets
`cost_per_cache_read_token` and `cost_per_cache_write_token` on the override.
