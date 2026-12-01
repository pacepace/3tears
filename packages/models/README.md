# 3tears-models

LangChain-native AI model factories for the 3tears framework. Build chat and embedding models from a single call, with capability metadata, circuit breakers, error translation, and usage tracking wired in.

```bash
pip install 3tears-models
```

## What you get

- **Factories** -- `create_chat_model()` and `create_embedding_model()` return standard LangChain `BaseChatModel` / `Embeddings` instances. No custom runtime protocols to learn.
- **Providers** -- Anthropic, OpenAI, OpenRouter, VoyageAI, Whisper, and image backends (OpenAI Images, HuggingFace, A1111, ModelsLab, ComfyUI), and clients for self-hosted ComfyUI and SwarmUI servers (`ComfyUIClient`, `SwarmUIClient`: your own graph or parameters, reads retried, work never sent twice).
- **Key pool** -- `create_chat_model(key_pool=...)` runs a model on several API keys of one provider, each inside a budget, and moves to the next key only when one can't serve: out of credit, revoked, forbidden, or low on room. See the [model key pool guide](https://github.com/pacepace/3tears/blob/main/docs/model-key-pool.md).
- **Capability registry** -- `get_capabilities()`, `register_capabilities()`, and per-model overrides describe context windows, vision support, tool support, and tier.
- **Circuit breakers** -- `CircuitBreaker` and `CircuitBreakerRegistry` trip on repeated provider failures and recover on a timer. The factory's default breaker is per provider and per API key, so one caller's failing key never fast-fails another key on the same provider.
- **Usage tracking** -- `UsageTracker.record()` emits an OpenTelemetry span plus Prometheus instruments, with optional per-application audit and counter sinks.
- **Message hygiene** -- `preprocess_messages()`, `enforce_alternating_roles()`, `filter_invalid_tool_calls()`, and streaming chunk helpers (`parse_chunk`, `merge_chunks`).

## Quickstart

```python
from threetears.models import create_chat_model, create_embedding_model

chat = create_chat_model("claude-sonnet-4-6")
reply = await chat.ainvoke("Summarize three-tier caching in one sentence.")

embedder = create_embedding_model("voyage-3")
vectors = await embedder.aembed_documents(["first doc", "second doc"])
```

Capabilities, circuit breakers, and usage tracking attach automatically. Reach for the registry and tracker APIs directly when you need to inspect or override them.

## Tool calls written as text

A model sometimes writes a tool call into its reply as markup instead of making it -- the Claude
subscription route ends a reply with a bare `<invoke name="look_up">`, other models write
`<function=look_up>`, `<tool_call>{...}`, GLM's or DeepSeek's own tags. The reply carries no
`tool_calls`, so an agent loop shows the markup to the person and nothing runs.

Turn on `recover_written_tool_calls` and the chat model hands such a call back as a made one:

```python
chat = create_chat_model("claude-sonnet-4-6", api_key=key, recover_written_tool_calls=True)
reply = await chat.bind_tools(tools).ainvoke(messages)
reply.tool_calls  # the written call, under the bound tool's name, with a fresh id
```

- It promotes only a reply that made no call of its own, and only when every written call names a
  bound tool with a valid tool name. The name may be written as bound, in its wire form (dots as
  underscores) or as the Claude CLI's `mcp__<server>__<name>`. Anything else is left as written.
- A stream holds the markup back from its opening tag until the reply ends, so neither the person
  nor a token callback sees it; the prose before it streams as usual. A reply that only shows a tag
  in passing is released whole at its end.
- Every provider here takes it: Anthropic, OpenAI, OpenRouter and the Claude subscription route.
  It is off by default, because it turns text into an action.
- Each promotion is logged at INFO.

`threetears.models.written_tool_calls` has the parser on its own: `parse_written_tool_calls`,
`strip_written_tool_calls`, `has_written_tool_call`, `match_bound_tool_name`,
`promote_written_tool_calls`. For a `create_agent` graph, `3tears-langgraph[models]` adds
`WrittenToolCallMiddleware`, which also asks the model again when a written call cannot run.

## License

MIT. See [LICENSE](LICENSE).
