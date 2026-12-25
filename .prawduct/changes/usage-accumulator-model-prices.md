---
schema: 1
type: feature
scope: usage-accumulator-model-prices
date: 2026-12-24
title: A UsageAccumulator built without rates prices each call at its own model's prices
closes: [pacepace/3tears#1645]
---
`UsageAccumulator` priced a run only from rates given when it was built, and a host often builds it before it knows
the model (a turn meter made by the turn's preparation, the model resolved later), so it recorded tokens and never a
cost. Built with no price at all, it now prices each call when the call ends at the prices `get_capabilities` holds
for that call's model, a host's capability override included. The model is the catalogue id `create_chat_model` now
stamps on every call's run metadata (`threetears_model_id`), else the `ls_model_name` langchain puts on the call for a
model built elsewhere. One call whose model has no input and output price makes `cost_usd` `None`, so a total missing
a call never reads as the whole cost. An accumulator built with any price prices every call at those prices, as
before; built with prices lacking an input or an output price it prices nothing, and says so in one WARNING when it
is built rather than leaving `cost_usd` `None` in silence. A model's prices come out of its capabilities through one
function, `TokenRates.of(capabilities)` (by `TokenRates`' own fields), which the accumulator and `create_chat_model`'s
tracker callback both call, so a new price field is one edit; `TokenRates.prices_a_call` is the one "can these price a
call" rule both the accumulator and the tracker's callback read.

## Consumer note
An accumulator built with no rates now reports `cost_usd` for calls whose model has a price, where it reported `None`.
A host that registers its catalogue prices as capability overrides needs no rates of its own. A host that builds an
accumulator with `cost_per_request` alone, or another partial set, gets a WARNING: give both token prices, or none.
