---
schema: 1
type: feature
scope: evals-report-readability
date: 2026-12-23
title: Page one of a written report reads at a glance, and says what was tested
---

From the owner's read of the first production report. Page one's entries become a label and a text column under a heading that names
what they are read about, worded for one candidate, several, and no control; the caveat to weigh first is boxed; headings
use the body's faces; a row of chart panels fills its width.

Mutations run, each seen red: one heading for every shape; a reference arm read as a control; the entries left in the document's
order; the panel grid back on `auto-fill`.

A report also says what each aspect tests, for an eval of any kind and with nothing written by hand: the writer's line, from the
eval's own intent and description, required by the page's check, with code's count of the checks a pass takes. The document's
version does not move: the field is left out while empty, so stored reports still read; the changelog says the upgrade order.

Mutations run for it, each seen red: the page's check not called; the definition left out of the report input's digest; the bundle
carrying none; judged dimensions left out of the count.

## Consumer note

- A host that scripts a report writer in its tests gives the document a `tests` line for each aspect: a draft without one is
  refused wherever the snapshot holds a definition, which every new snapshot of a campaign with a live template does.
- Upgrade every process that reads reports or snapshots before the first snapshot is frozen on this build. An older one refuses
  both as holding an extra field, and a rollback past this build cannot read them. `REPORT_DOC_SCHEMA_VERSION` stays 15, and every
  report stored before reads as it did.
- `in_its_favour` and `against_it` print as `What gets better` and `What gets worse`, and come first.
