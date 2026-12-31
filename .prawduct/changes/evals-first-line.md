---
schema: 1
type: feature
scope: evals-first-line
date: 2026-12-26
title: A campaign page of several versions or aspects opens on what is shown, a line for each version
closes: [pacepace/3tears#1696]
---

A campaign page that compares several versions, or one on several aspects, opened on one bold paragraph with every reading in turn. Three versions on three aspects took 489 words to the first heading; the same page now takes 157. Each version that something is shown of has a line: what it is shown to be and on which aspects, in bold, then its rates with the control's first, and the luck. `Nothing else is shown; see the table.` closes the lines where a reading is neither shown nor likely, and where nothing is shown one line says that. The table has the pass rate alone, so where an aspect leads on another reading the line names that aspect's contrasts instead.

A likely gap has its line too, said to be not shown. For a candidate's pass rate against the control's, with no margin declared, a line says how many cases would settle it. Where the page says that nothing, or nothing else, is shown, a reading it does not lead on that is shown or likely, such as cost, has a line beside it, and so has one that an aspect's own sentence leaves out. A version that is not judged, or not tested, is named with the reason, whatever its aspect leads on. An aspect that leads on its graders' readings and whose test setup failed says that alone. How many comparisons the luck covers is said once, by the line that explains luck. The cases that would settle a reading held to a margin are in the "To settle" table alone, and trials nothing graded are counted once for the page and listed under "Trials".

A page of one version on one aspect keeps its sentence. A quick comparison of several versions keeps the sentences its print says, its advice first, a line each. With no control, the rates beside a version are over the cases both versions ran, as the gap is. No verdict, gate or stored value changes.

A grader's error whose message runs over several lines is said on one, on every page and in the print. The page of a campaign that names no control is laid out where one aspect's plan is spent and another's is not; it raised a `KeyError`. The page of one version on one aspect that leads on its graders' scores gives no advice where its test setup failed. Where a version ran under several test setups, each setup's own figures stand beside its verdict in the first lines, in the evidence and in the advice; the last setup's stood beside them all. The first line of a quick comparison of two versions whose bet has called the gap no longer ends on a stray `(luck)` link: its sentence says the evidence, and never luck.

## Consumer note

The verdict block of such a page holds several lines: its `text` has a newline between them, and its `emphasis` a decision a line. The HTML sets each in a `<span class="said">` inside the one `<p class="verdict">`, and the Markdown gives each its own paragraph with only the decision in bold. A lead of one line is bold throughout in Markdown, as before. A host that shows the page as served needs no change; one that matches the first line's words does. No field of the page's JSON moved, so its shape stays at 7.

## What the reviews left

Every finding was fixed but the one below that the base has too. `prawduct-hook render-dispositions --scope evals-first-line` lists them all, and closes: "49 findings (30 blocking, 19 warning) — accepted: 18, fixed: 2, undispositioned: 22, waived-inherited: 7". Of those words:

- The 22 blocking findings it calls undispositioned were fixed in the branch's own commits. Later reviews read the whole branch again, and the merge gate counts none unresolved.
- The 18 warnings it calls accepted were marked so when the budget of review rounds ran out. They were fixed too.
- The 7 waived are one failing test seen by seven reviews: the family version check, which fails on `evals/main` as well and passes once the version is raised at a release.

Of the observations accepted and left as they are, these are the ones to know:

- With no control, a version that never answered counts as passing no trial, in its tables and so in the first lines.
- Past 500 lost or failed trials on one aspect, "listed under Trials" is not wholly true: that table says it lists only some. The count in the first lines stays right.
- An aspect's own sentence is said word for word as its page and the print say it, though a line of the campaign's would word it otherwise.
- In one rare case the glossary links a different term. No word, figure or verdict differs.
- An index of an aspect's contrasts is rebuilt where it is needed, not passed around. An aspect holds tens of them.
