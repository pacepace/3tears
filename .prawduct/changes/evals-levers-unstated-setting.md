---
schema: 1
type: fix
scope: evals-levers-unstated-setting
date: 2026-12-22
title: levers_effects reads a setting only a candidate states as unstated on the control
closes:
  - "pacepace/3tears#1634"
---

`levers_effects` cited the control's value of a setting the control does not state, whenever another arm stated it, and raised `UnresolvableReference`. Inside the report writer that ended the whole report as `failed`.

An arm now reads the control's value only where the control states the setting. Otherwise the value is unstated: `from_value` or `to_value` is null, and the setting's row lists only the values an arm states.

## Consumer note

No signature or schema changes. A campaign where one arm sets something the control leaves out (a provider routing, for example) can be read by `levers_effects` and reported on.
