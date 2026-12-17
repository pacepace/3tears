---
artifact: build-plan
version: 1
scope: evals-search-engine-reasons-1559
branch: fix/search-engine-reasons-1559
base: evals/main
working-branches: []
last_validated: 2026-12-15
---

# Build plan: the SearXNG notice carries the engine's reason (#1559)

### Chunk 01: carry the reason

Small: `_unresponsive_engine` returns (engine, reason) for both entry shapes; `_notices` and its warning
log name `engine (reason)` and word the notice "reported engines unresponsive". Done when: the search package's tests and
`tests/enforcement/` pass, and the Critic reviews once.
