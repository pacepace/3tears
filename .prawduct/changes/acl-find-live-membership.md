---
schema: 1
type: feature
scope: acl-find-live-membership
date: 2026-12-23
title: A member's oldest live membership in a group, read by key
---
`GroupMemberCollection.find_live_membership(group_id, member_type, member_id)` (new) answers the member's oldest live
membership in the group, by `date_added` then `id`, or `None`. It reads the member's live rows in that group through
`idx_group_members_reverse` (member_type, member_id), never the group's whole membership (v002's purpose comment names
it; `test_members_reverse` proves the plan), so a caller making a
membership idempotently has a keyed look-up rather than its own SQL. A unique index over `(group, member)` was
weighed and left for later: it would be a new constraint on rows that may already hold duplicates, a migration that
can fail on a populated database. `packages/agent/acl/tests/integration/test_find_live_membership.py` (new) proves
it on Postgres; each of its filters (the group, live rows only, the date order) was removed in turn and a test failed.

## Consumer note

A host that makes a group membership idempotently (scriob's `ensure_group_membership`) can call
`find_live_membership` instead of its own SQL over `group_members`, and drop that SQL's no-whole-reads exemption.
Without an L3 pool it answers `None`, as the sibling readers do, so a caller on such a collection must not read `None`
as "no membership". Nothing changes for a host that does not call it.
