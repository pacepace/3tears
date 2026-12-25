---
schema: 1
type: feature
scope: corrective-round-marked
date: 2026-12-24
title: A written tool call's corrective round is marked, so a host can leave it out of the history it shows
closes: [pacepace/3tears#1646]
---
`WrittenToolCallMiddleware`'s corrective round saved a plain `HumanMessage` asking the model again into the checkpointed
thread, beside the model's rejected written reply. A host that renders the thread to the person showed the request as
the person's own words and the markup as an answer, so it ran `max_corrections=0` and lost the re-ask. Both messages
of a corrective round are now marked in `additional_kwargs` (`mark_correction`, the rejected reply swapped in place by
its id), and `threetears.langgraph.without_corrections(messages)` returns the thread without them. The model still
reads both on later turns; the mark is not sent to the provider.

## Consumer note
New: `threetears.langgraph.mark_correction` and `without_corrections`. A host rendering a thread's messages can pass
them through `without_corrections` and run `WrittenToolCallMiddleware` with its corrective rounds again.
