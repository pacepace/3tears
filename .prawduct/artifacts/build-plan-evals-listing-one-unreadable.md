---
artifact: build-plan
version: 1
scope: evals-listing-one-unreadable
branch: evals/listing-one-unreadable
last_validated: 2026-12-30
---

# Build plan: one stored analysis that does not read fails no listing

## Goals

Discodon adopted `evals/main` 439b68085 (the owner's yes, 2026-12-30) and sent five findings on the package. This plan
fixes the four that are the evals package's:

- **One unreadable analysis fails every listing.** `campaigns_list` says such an analysis "fails nothing else". A row
  with a field this build does not know, or of another schema version, raised a `ValidationError` out of
  `campaigns_list`, `analyses_list` and `analyses_undescribable`. It is listed as needing regeneration, with why.
- **The first listing of older analyses read four whole ones in one statement**, where the build before read one. One
  statement over a host's time limit lost all four, and every later listing began at the same four. Each is read alone
  and what a listing says of it is kept before the next is read, so a listing that is stopped goes on from there.
- **`planned_looks` is in no tool text**, though a caller is told to declare it.
- **The migration note says a rollback "does not mend" the store.** It does not by itself; removing the one field a
  listing adds does, checked on a SQLite store with both builds.

Not here: a refusal by one OpenRouter host is remembered for the model on every host. That rule is the request
negotiation's (ruling of 2026-12-22, "per (provider, endpoint, model)"), its default is the maintainer's to change, and a
host can declare its way past it today. It is filed as an issue.

Decided here, each the builder's inference for the review to show the owner:

- **An unreadable analysis's words are never kept in its row.** Another build may read it, and would then list it as
  unreadable. The cost is that it is read whole by every listing that reaches it, unless its version alone says it does
  not read, which its row states.
- **A listing does not look for faults in evidence it has no need to read.** An analysis whose words were kept is listed
  by them. Its row's version and field names are checked; a missing part, or a field inside the evidence, is met by
  `report_read`. Checking them would read every analysis's evidence again, which #1385 ended.
- **A store that fails to answer still fails the listing.** A line that said "generate it again" for an outage would be
  false. What was read before it is kept.
- **`analyses_undescribable` names the analyses it could not read** and does not count them as read: it is the count a
  person checks after an identity version bump, when a silent gap would mislead.
- **`EvalStorage.iter_analyses` is removed**, not repaired: it is unreleased, its one caller now reads by id, and a
  generator cannot go on past the analysis that raised.
- **Archiving, deleting and reading the report of an analysis that does not read are still refused**, by its own read. The
  refusal reaches the caller, but it cannot be removed, and the report read's is the model's raw error where the version
  or a field is what is wrong. As it was before this branch; filed as #1718.
- **Accepted from the review:** a draft that does not read is listed with no findings and not as a draft, which the
  descriptions of `findings` and `draft` do not say. Its line opens on the need to regenerate.

## Chunks

### Chunk 01: the listing, the tool text and the note

- **Done when:** the three listings answer over a store holding one unreadable analysis (an unknown field; another
  schema version; parts that do not join), naming it; a listing stopped part-way keeps what it read; `campaign_create`
  and `campaign_update` say what `planned_looks` is; `MIGRATIONS.toml` says what removing `listed` mends.
- **Tests:** `packages/evals/tests/test_analysis_listing_pages.py`, `test_analyses_undescribable.py`; the package's suite
  and `tests/enforcement` on the pool before landing.
- **Critic mode:** cumulative
