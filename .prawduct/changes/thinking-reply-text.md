---
schema: 1
type: fix
scope: thinking-reply-text
date: 2026-12-24
title: A thinking model's reply is read by its text blocks, so its memories are kept
closes: [pacepace/3tears#1637]
---
A model that thinks first replies with a list of content blocks. Memory extraction (worthiness, extraction,
resolution) and Dream consolidation read that list with `str()`, so the JSON parse failed and the turn's memories were
lost. The tool router raised on such a reply, and the tool executor returned the list's repr.

One function, `threetears.interfaces.message_text.message_text`, now reads a message's text blocks for all of them,
the way `BaseMessage.text` does. It needs only the stdlib, so it lives in 3tears-interfaces, which models, langgraph
and agent-tools depend on (agent-memory now declares it too), and models' written-tool-call reader, which dropped a
content list's bare strings, is replaced by it. A
reply with no text block is a failed model call (`ExtractionModelFailedError`, outcome `FAILED`), not a turn found
unworthy. The summarizer's private copy of the same reader is replaced by it too.

## Consumer note
None: nothing to change. `ToolExecutor` joins several text blocks with no separator, where it used a newline.
