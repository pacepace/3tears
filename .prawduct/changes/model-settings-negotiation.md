---
schema: 1
type: feature
scope: model-settings-negotiation
date: 2026-12-22
title: models, interfaces, evals: request-settings negotiation for every chat model, learned from the provider
---
Every chat model `threetears.models` builds over HTTP (Anthropic API key, OpenAI, OpenRouter) applies what is known of
(provider, model) to each request body and answers a refusal it recognises with one resend per setting, at the SDK's
own seam: an `anthropic.Middleware`, an HTTP client auth flow, the wrapped OpenRouter `chat.send`. The facts come from
the provider (Anthropic's Models API and OpenRouter's model list, `load_published_request_facts`), refusals learned
per (provider, endpoint, model) in one process-wide store, and a deployment's `CapabilityOverride`, read through one
function, `threetears.models.request_facts`, which the evals client reads too. A static capability row decides
nothing a request carries. OpenAI's Responses API is negotiated as chat completions are. An OpenAI model's own HTTP
client that carries an auth of its own is sent unnegotiated. The negotiation core moved to
`threetears.interfaces.negotiation` (stdlib only) and gained forced tool choice, any refused parameter by name, and the
thinking-block binding. The evals per-model regex table and every static row's request-setting facts are gone. A
Claude model built with no `max_tokens` takes the published or learned cap instead of LangChain's 4,096. The Claude CLI
subscription route is not negotiated.

## Consumer note
Call `load_published_request_facts("anthropic", api_key=...)` and `load_published_request_facts("openrouter")` at
startup and daily. Read `request_facts(provider, model).forced_tool_choice` before forcing a tool call. A match over
`RefusedSetting` handles `tool_choice`, `parameter` and `thinking_binding`.
