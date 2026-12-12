---
schema: 1
type: feature
scope: evals-textmap-host-contract
date: 2026-12-12
title: The text map's names join the host contract
closes: [pacepace/3tears#1477]
---

`TextMap`, `TextMapPiece`, `TEXT_DECODERS` and `TEXT_MAP_PIECES` move from provisional to host contract. A host is the only builder of a text map, so these are names it writes against.

## Consumer note

Nothing to change. These names now move only with a `MIGRATIONS.toml` record naming their replacement, so a host's public-API gate may let production code use them.
