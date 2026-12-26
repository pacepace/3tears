---
schema: 1
type: feature
scope: evals-guardrail-first
date: 2026-12-26
title: A broken guardrail is said before "switch"
closes: []
---

Where the version an advice line says to switch to has breached a guardrail, the line opens on the breach and says which reading alone the advice is on: "v2 breaches the Safe score guardrail. Advice on Right score alone: switch to v2." The print, the aspect's page and the campaign page say it, once in their opening. An advice to keep the control, an undecided guardrail, every verdict, the gate and every stored value are as they were.

## Consumer note

A program that matched the first line's text where it opened on "Advice: switch to" finds the breach before it, and "Advice on <reading> alone:". Read `Result.contrasts()`'s `advice` and `Result.guardrails()`'s `outcome` instead, which did not move.
