---
schema: 1
type: fix
scope: written-calls-break-and-signal
date: 2026-12-22
title: A cut written call keeps its paragraph break and still reaches the middleware's reply
---
Two fixes to written-tool-call handling, stacked on #1650 (`drop_unpromoted_written_calls`).

The stream filter (`_written_tool_calls_stream.py`) let the prose before markup out, then cut the held rest with
`strip_written_tool_calls`, whose `.strip()` took the newline that separated the prose from what followed:
`"A.\n<call>\n<call>\nB."` streamed as `"A.\nB."` and finished as `"A.\n\nB."`. It now cuts the held text as the tail
of the prose already out, and holds trailing whitespace back until the text after it arrives, so stream and finished
reply agree. `TestTheStreamCutsAsTheWholeReplyIsCut` (56 cases: between paragraphs, at the start, at the end, unclosed
at the end, inside a line in three syntaxes and glued, before a line break, several blocks, three CRLF shapes; promoted and dropped; whole and per character) asserts streamed == finished ==
`strip_written_tool_calls(whole)`.

With `drop_unpromoted_written_calls`, a reply that was only an unrunnable call came back empty, and one with prose
before such a call ended on the prose alone ("Sure."), so `WrittenToolCallMiddleware` never reached its corrective
rounds or `fallback_text`. A reply whose unrunnable calls were cut now carries `response_metadata["written_calls_dropped"]`
(`WRITTEN_CALLS_DROPPED`, the names of the cut calls), prose left or not; an echo beside a call the model made is cut
but not flagged. The middleware reads it, and at the cap answers with the reply's prose, a blank line and
`fallback_text`. Owner ruling (scriob, 2026-12-22): "Sure." followed by nothing promises an action that never happens.
`TestAModelThatCutsWhatItCannotRun` drives a real `create_agent` over an OpenAI model on a scripted wire, finished and
streamed, with 0 and 2 corrections, plus the echo staying unflagged.

At the cap the middleware now ends the step in `wrap_model_call`, and streams what the capped reply adds to what
already streamed through `SaidTextChatModel` (`threetears.langgraph._said_text`), the one-message stand-in
`ToolLoopBudgetMiddleware` already ran its fallback through, moved there so both use it. Before, a live stream showed
"Reading." while the thread saved "Reading.\n\n<fallback_text>" (scriob). `test_a_live_stream_carries_the_capped_reply`
asserts tokens == saved replies, finished and streaming model, 0 and 2 corrections.
The cap hears the step's own model run only (each chunk's text, keyed by run, so Anthropic's content-block tokens
count and an inner middleware's model call does not), compares as the stripper reads the stream, saves a cut reply's
prose as it streamed, and survives its stand-in failing (logged by class and status, the reply saved unstreamed).
Every cut of an unrunnable call logs its names and count through `log_dropped`, on both paths.

`strip_written_tool_calls` also cuts an opening tag the reply ended inside, before its `>`, which it used to leave, and
closes up a run of three or more CRLF line breaks as it does LF ones. It marks each cut and rejoins the text around it
once every block is gone: one space inside a line, so `"Reading <call> now."` is `"Reading now."`, not
`"Reading  now."` (scriob, DeepSeek V3.1 through OpenRouter); the line breaks across lines.

## Consumer note

A host with `drop_unpromoted_written_calls` and `WrittenToolCallMiddleware` gets the middleware's reply instead of an
empty one or a bare "Sure.", with no change. A host reading the cut reply itself checks `WRITTEN_CALLS_DROPPED in
message.response_metadata`. Streamed chunks of a reply with markup lose the blank line before the markup, and trailing
whitespace moves to the next chunk.
