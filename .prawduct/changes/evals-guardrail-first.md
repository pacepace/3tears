---
schema: 1
type: feature
scope: evals-guardrail-first
date: 2026-12-26
title: A broken guardrail is said before "switch", and a guardrail of 0 means never
closes: []
---

Where the version an advice line says to switch to has breached a guardrail, the line opens on the breach and says which reading alone the advice is on: "v2 breaches the Safe score guardrail. Advice on Right score alone: switch to v2." The print, the aspect's page and the campaign page say it, once in their opening. Under five cases, where no difference is called, a breach comes first too. An advice to keep the control, every verdict, the gate and every stored value are as they were.

`grader(guard=0)`, which was refused, means the version must never do worse. It is a count, with no allowance for luck: one case worse than the control breaches it, and the page says how many and names one. It is held where every trial the runs planned was read, on every case of both sides, and none was worse, with how many cases like these could still be worse beside it (up to 5% after 60 clear cases, at 95% confidence, rounded up). A trial that was lost, failed or never run leaves it undecided, and a case that read worse is named even where such a trial could undo it. Where the control fell short itself, a breach says that luck alone could make one, and where the two were tried a different number of times the decision says how often. A judged dimension keeps a margin above 0, and the refusal says why.

An undecided guardrail with an allowance is said to reach both sides of its margin only where its interval does. Where a run is still going, a version came late or a score has no declared range, the page gives that reason instead.

## Consumer note

A program that matched the first line's text where it opened on "Advice: switch to" finds the breach before it, and "Advice on <reading> alone:". Read `Result.contrasts()`'s `advice` and `Result.guardrails()`'s `outcome` instead, which did not move.

A host's guardrail measure that declares `materiality_threshold` as 0 is now counted too: one case worse breaches it, and the default gate exits 4. To keep it held at zero change by its interval, declare no threshold; to allow for luck, declare one above 0. `GuardrailCheck` gains an optional `count` (`GuardrailCount`), left out on every other guardrail, and each row of `Result.guardrails()` a `count`. No version moved, and an earlier build refuses an analysis that holds a `count`: rolling back leaves those, and only those, unreadable.

A guardrail left undecided for a reason other than its interval now has a `Verdict.reason` of `interval_clears`, where it read `interval_straddles`; its outcome is `undecided` as before.
