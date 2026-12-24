---
schema: 1
type: fix
scope: evals-report-editor-reversal
date: 2026-12-24
title: A report's editor is shown the findings it resolved, and a finding that reverses one is named and makes no draft
closes:
  - "pacepace/3tears#1675"
---

A production report was stored as a draft because its editor's last review raised a `must_fix` against wording its first review had prescribed, with no revision left.

- **What the editor is sent:** every review after the first is also sent the findings its earlier reviews resolved, with their words. It was sent the previous review's findings only.
- **A reversal is named:** a finding may name the resolved finding it reverses (`ReportFinding.reverses`). Code checks the id by structure and never reads what either finding says.
- **A reversal makes no draft:** it blocks nothing at either severity. It is sent back while a revision remains, and then the report is stored finished with the finding listed open. Any other `must_fix` still makes a draft.
- **Instructions:** `editor.md` holds wording the editor proposes to its own rules and holds a headline to both sides of the trade its call rests on. `writing.md` asks the same of the headline. The new skill digest has an unmeasured ledger entry.

Also fixed on this branch: three defects in the recording's temperature refusal (a temperature typed as text switched it off; a tool-turn refusal had no `paid`; the guide's wording), and two in page one's layout (an unknown arm in `compare.arms` raised in the entries' heading; the editor's facts named an entry by its document index, not its printed title).

## Consumer note

A report stored by this build may carry `reverses` on a finding, at report document schema 15 still. A build before this one refuses that record on read, so upgrade every reader before a writer. A finished report may now carry a `must_fix` finding; `draft` stays the field to show.

### Not covered

Whether the edited instructions change what an editor writes is not measured: no paid write was approved. The page prints a reversal as any other open finding; its wording waits for the layout branch.
