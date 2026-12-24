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

One function, `threetears.langgraph.message_text`, now reads a message's text blocks for all of them, the way
`BaseMessage.text` does. It lives in `3tears-langgraph`, which agent-memory and agent-tools both depend on already. A
reply with no text block is a failed model call (`ExtractionModelFailedError`, outcome `FAILED`), not a turn found
unworthy. The summarizer's private copy of the same reader is replaced by it too.

## Consumer note
None: nothing to change. `ToolExecutor` joins several text blocks with no separator, where it used a newline.
