---
schema: 1
type: fix
scope: search-extract-off-loop
date: 2026-11-24
title: Extract reads a page in one worker job from one parse
---
`threetears.search.extract.extract()` parsed a page twice: trafilatura's text extraction, then
`trafilatura.metadata.extract_metadata` as a second full parse, with author extraction and htmldate's extensive date
search. A host making several reads at once had their timers fire late, and reads died at their bound after the
network had answered.

The first version of this change (2026-11-24) gave `extract()` an `executor=`. Develop meanwhile moved the same CPU
work into `threetears.search.page_read`, run through a host's `workers: PageWorkers` (707edb512). On 2026-12-02 the
owner ruled that develop's design stands and this change's improvements are carried onto it:

- `page_read.page_article(body, content_type, url)` reads the text, the title and the date from one parsed tree, in
  one worker job per page. `page_facts` is gone.
- The date is htmldate's ordinary search, given the address that answered.
- A failure the job absorbs is recorded in the caller's process, once, wherever the job ran.
- The `[extract]` extra names `htmldate`.
- A read whose worker died stays `failed` with "try again", told apart from a page with no readable text.

## Consumer note
`extract()` takes `workers=` (a `PageWorkers`, which core's `ProcessWorkers` satisfies), not `executor=`. A worker
pool's death is recorded as the read failed ("try again"), not raised. A host that ran `page_read.page_facts` itself
calls `page_article`, which now returns the title and date with the text. A page's `published_at` is now None where
only htmldate's extensive search found a date, and a page whose address carries the day reads that day.
