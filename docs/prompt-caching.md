# Prompt caching in the 3tears LangGraph layer

`threetears.langgraph.PromptCachingMiddleware` caches an agent's system prompt on Anthropic models and reports what was
read from and written to the cache. Add it to `create_agent`'s `middleware`; the
[package README](../packages/langgraph/README.md) has the example. The helpers it uses are in
[`caching.py`](../packages/langgraph/src/threetears/langgraph/caching.py).

## What gets cached

Anthropic's ephemeral prompt cache keys on the exact byte prefix of a request, so a prefix is read from the cache only
while it stays the same byte for byte.

- **The system prompt**, on a model that supports it: a plain-string system message is sent with
  `cache_control={"type": "ephemeral"}`. One that is already structured is sent as it is.
- **Not the conversation.** No breakpoint is set on the turns after the system prompt.
- **Other providers.** The request is unchanged. OpenAI caches on its own side, and its cache reads are reported in the
  same shape.

After each call, the response message's `usage_metadata["cache_usage"]` holds `cache_read_input_tokens`,
`cache_creation_input_tokens` and `cached_tokens` (the OpenAI-style name for the first), zero where the provider
reported none.

## Capability map

Today's detection (in `threetears.langgraph.caching._ANTHROPIC_CACHE_MODEL_PREFIXES`):

| Adapter class | Model prefix | `supports_anthropic_cache_control` | `supports_openai_auto_cache` |
|---------------|--------------|------------------------------------|------------------------------|
| `ChatAnthropic` | `claude-3-*`, `claude-sonnet-*`, `claude-opus-*`, `claude-haiku-*`, `claude-4-*` | True | False |
| `ChatAnthropic` | other | False | False |
| `ChatOpenAI` | any | False | True |
| `AzureChatOpenAI` | any | False | True |
| anything else | any | False | False |

Minimum cacheable prefix length for Anthropic: **1024 tokens** (`ANTHROPIC_MIN_CACHEABLE_TOKENS`). Cache TTL: **5 minutes**, extended per read (`ANTHROPIC_EPHEMERAL_TTL_SECONDS`).

Adding a new provider: extend `detect_capabilities` in `caching.py` to recognize the adapter class name and return the appropriate record. Avoid adding provider-specific imports at module level — the capability map is intentionally string-based so workspaces that ship one adapter do not pay the import cost of the others.
