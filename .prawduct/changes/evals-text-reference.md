---
schema: 1
type: feature
scope: evals-text-reference
date: 2026-12-11
title: Evidence documents carry the host's text map
---

An evidence document may carry `source`, a text map from the text the candidate was shown onto the source documents it came from. Each source is named by the SHA-256 of its exact UTF-8. 3tears checks what can be checked without the sources, and stores the map. The map decides no grade, fingerprint or pool.

## Consumer note

A host that cuts, excerpts or renders evidence may send `EvidenceDocument.source`. A host that sends none sees no change. A map that fails a check is refused, naming the piece. Core schema minor 15.29, additive.
