---
schema: 1
type: feature
scope: audit-delete-gate-and-pool-retry
date: 2026-12-01
title: A gate holds erasure off audit-row deletes, and the pool start's retry rule is public
---
Two changes. A new enforcement domain, `audit_row_deletes`, with its shell
`tests/enforcement/test_audit_rows_are_never_deleted_by_erasure.py`, fails when any function but
the retention prune `prune_audit_events` deletes audit rows, or when an erasure path refers to the
prune; the `security-model.md` norm "erasure anonymizes audit rows and never deletes them" moves
from in-transition to steady-state (#1313). And the rule `create_pool_with_startup_timeout`
retries a failed connect by is published as `threetears.core.utils.is_retryable_connect_error`,
so a host's single connect retries by the same rule as its pool start (#548).

## Consumer note
A host that restated the pool start's retry rule (identity's `identity_core/db/connect.py`
`_is_transient`) replaces its copy with `retry_on=is_retryable_connect_error` at its re-pin.
Nothing else changes for a consumer.
