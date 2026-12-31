---
schema: 1
type: fix
scope: evals-report-page-names
date: 2026-12-31
title: A report's scoreboard table and examples read in words
closes: []
---

A report's scoreboard table named its rows by the fields they are held in and printed its cost per reply ("Reply cost usd
0.003693"). Its rows are named in words, and its cost is per 1,000 replies (1,000,000 where cents say too little even there),
as in the page's other tables; a cost read off part of an arm's calls says so. Bars and scatters over the scoreboard use the same names.

An example opened on the world state its host had written into the case, as raw JSON, and what the case asked was missing: a
bundle keeps the first 500 characters of a case, and the state came first. The case's own words are now kept before the state,
which the example names ("World state: music") and does not print. State is only what reads as JSON under a heading, or
near to it, so a question after it, or a line that opens on a bracket, stays the case's words. JSON cut short inside a nested value reads in words too.

`split_stored_documents` counted a document that another writer changed meanwhile as one with nothing to split. It is read
again and split, one written every time is named in a warning, and splits may run at once, with each other
and with a save. A `drop_derived` that failed part-way lost which judge
profiles it had dropped, which nothing makes again but their runs: profiles go last, and each one's runs are logged first.

## Consumer note

No existing name, field or stored shape changes. A stored report keeps the page it was written with; generate it again for an
example's own words, which a snapshot frozen before this does not hold. A host that matches the scoreboard table's old row
names must update: `Reply cost usd` reads `Cost per 1,000 replies` (`Cost per 1,000,000 replies` where cents say too little
even there), `Test cost usd` reads `Cost of the trials`, and `Unread pass checks`, which only ever read 0, is gone.

A host that writes world state into a case's text keeps it apart by a `## <name>` line over JSON, one per kind of state. State
written another way (YAML, prose) is read as the case's own words, printed, and cut from the start with them, as before.
