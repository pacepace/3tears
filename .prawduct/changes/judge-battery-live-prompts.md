---
schema: 1
type: feat
scope: evals-judge-battery-live-prompts
date: 2026-12-31
title: A judge campaign asks the scope's prompts, and an estimate names a cap that finishes the run
closes: []
---

A criterion an arm of a judge campaign names no config for is asked with the scope's active judge config, which the run records;
it was asked with the engine's built-in prompt and nothing said so. `"builtin"` asks the engine's by name. The launch, its
estimate and `run_get` name the prompt of each criterion. A run taken up again asks what it recorded.

An estimate names the cap a judged run finishes under: its spend, and the most one trial's judging could be billed, read off the
runs it prices from, which now record it. A run whose cap is filled by held judging alone waits for a phase to end, where it
stopped.

`split_stored_documents` hands back the documents it left whole. Reading a page asks the host for its name only when it met a
failure to report.
