---
artifact: build-plan
version: 3
scope: search-extract-off-loop
branch: fix/search-extract-off-loop
depends_on: []
partition: "serial -- one module (packages/search extract.py) and its tests; a second agent would cost more in coordination than it saves"
last_validated: 2026-12-02
---

## Requirements Confidence

**Level:** High

**Why:** a measured production defect with a repro. Discodon reported it, and the owner
approved the work in 3tears ("yes we can update 3tears and submit a PR. Best to have @3tears
handle it, and we just consume here", relayed by the Discodon session on 2026-11-24).

Problem: `extract()` runs its CPU stage on the caller's event loop: it decodes the page,
extracts the text with trafilatura, then runs `trafilatura.metadata.extract_metadata` as a
second full parse, with author extraction and htmldate's extensive date search. When several
extractions run at once in one process, timers fire late and reads die at their bound after
the network has already answered. In production, 47 of 240 reads timed out on Rockchip arm64.

Goals (the three properties Discodon asked for):
1. A caller can move the CPU stage onto an executor it supplies, including a
   `ProcessPoolExecutor`: module-level functions over bytes and str, with picklable results.
   With no executor, the stage runs inline as before.
2. Title and date come from the tree that is already parsed. No second `extract_metadata`
   pass, no author extraction, and no extensive date search.
3. A cut-off or failed parse keeps its honest record. Cancellation propagates, and nothing
   stands in for an unread page.

Out of scope: an executor seam on the `web_fetch` builtin (`agent/tools`) and on the standalone
pipeline. Flagged to the owner as a follow-up, not dropped.

**Decisions:**
- [DECISION: drop htmldate's extensive search, and pass the page's own URL to it | measured on
  the 24 pages in Discodon's repro. The shipped path dates kexp.org/read/2020/3/25/... as
  2010-01-01, and passing the URL gives 2020-03-25. The extensive search alone finds dates on 3
  of the 24 pages, and all 3 are wrong: a citation date in the article body (en-academic,
  2005-05-29), "In 1999/2000" in running text (fodderstompf), and a 2024 that appears nowhere as
  a date in the page (scaruffi). Titles were identical on all 24 | user can veto]
- [DECISION, superseded 2026-12-02: the executor was one optional keyword, `executor:
  concurrent.futures.Executor | None`, on `extract()`. Develop's 707edb512 moved the same work into
  `page_read` behind `workers: PageWorkers`, and the owner ruled "Converge on develop": develop's seam
  stands and goals 2 and 3 are carried onto it (owner-rulings.md, 2026-12-02)]
- [DECISION: the thin-page frame scan (decode plus `HTMLParser`) runs on the same executor |
  it is the same kind of CPU work on the same bytes | user can veto]

## Chunks

### Chunk 01: extract CPU stage off the loop, single parse (built 2026-11-24 on `executor=`)

Critic mode: cumulative

Delivers: the `executor` parameter; a module-level page stage (decode, then either text as
written or one lxml parse that serves text, title and date); the frame scan on the executor;
tests for each goal (a process pool run, the loop kept free during a slow stage, cancellation,
the URL date, the metadata-failure note on the new seam); and updated docstrings.

Done when: the search package's tests pass on the pool, lint and the search typecheck are
clean, the benchmark shows the CPU drop on the 24 pages, the cumulative Critic is clean, and
the PR is open into develop.

### Chunk 02: converge on develop's page_read (owner ruling 2026-12-02)

Critic mode: cumulative

Delivers: develop merged in; `extract()` on develop's `workers=`; one `page_read.page_article` job per page from
one parse (text, title, date), `page_facts` removed; htmldate's ordinary search given the answering address; what a
worker job absorbed recorded once in the caller's process; a dead worker's read told apart from a page with no text,
pinned by a test; #1306's tests ported to `workers=`.

Done when: the search package's tests and agent-tools' web_fetch tests pass on the pool, lint and the whole-tree
typecheck are clean, an independent review passes, and PR #1306 carries it into develop.
