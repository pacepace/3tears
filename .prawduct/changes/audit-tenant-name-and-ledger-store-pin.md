---
schema: 1
type: fix
scope: audit-tenant-name-and-ledger-store-pin
date: 2026-12-22
title: A tenant's own name is allowed in its create and rename audit details, and the L1 ledger's thread holds no store
---
Two fixes found while moving scriob from 0.74 to 0.101.

- **agent-audit:** `tenant.create` and `tenant.rename` may carry `name` in their details
  (`_BUILT_IN_FAMILY_IDENTIFYING_ALLOWED`): a tenant's name is an admin-chosen organization name beside its tenant id,
  no person's (Pace, 2026-12-22). No other tenant event gets it; `tenant.member.*` and `tenant.suspend` still refuse a
  `name`. Tests: `packages/agent/audit/tests/unit/test_anonymize.py`.
- **core:** `L1Ledger`'s thread kept the last hand-off it settled bound while it waited for the next one, and a
  write hand-off names its store, so a `SQLiteBackend` its owner dropped stayed alive (its connection open) until some
  other store handed off or the next measure (#1640). The thread now drops it after every pass. Test:
  `packages/core/tests/unit/cache/test_l1_lru.py::TestTheThreadHoldsNoStore`.

## Consumer note

A host may now write a tenant's own name in `tenant.create` / `tenant.rename` audit details. Nothing else changes for
a consumer.
