---
schema: 1
type: feature
scope: evals-text-reference
date: 2026-12-11
title: Evidence documents carry the host's text map
---

An evidence document may carry `source`, a text map from the text the candidate was shown onto the source documents it came from. Each source is named by the SHA-256 of its exact UTF-8. 3tears checks what can be checked without the sources, and stores the map. The map decides no grade, fingerprint or pool.

## Consumer note

A host that cuts, excerpts or renders evidence may send `EvidenceDocument.source`. A host that sends none sees no change. A map that fails a check is refused, naming the piece. A map never costs a grade: every size cap is measured without maps. When a cell's maps would not also fit in the stored trace, all of them are dropped and the drop is reported as a caveat (`claims_maps_dropped`). Core schema minor 15.29, additive.
