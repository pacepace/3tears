---
schema: 1
type: fix
scope: tool-result-blocks
date: 2026-12-24
title: A tool result of content blocks is offloaded and saved whole, never as a Python repr
closes: []
---
`ToolResultOffloadMiddleware` read a list-of-blocks tool result with `str()`: it measured and stored the list's repr,
and rewrote a result under the threshold to that repr. It now leaves a result it does not offload untouched, and
measures and stores text blocks as their text and any other list as its JSON, so an image's weight counts and every
block comes back. `create_context_save_node` saves such a result as its text blocks. The streaming token reader uses
`message_text` in place of its own copy.

## Consumer note
None: nothing to change.
