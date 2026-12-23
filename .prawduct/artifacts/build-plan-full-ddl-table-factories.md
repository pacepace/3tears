---
branch: feature/acl-full-ddl-factory
Critic mode: cumulative-final
scope: full-ddl-table-factories
---
# Build Plan — full-DDL table factories for the platform tables a consumer declares by hand

Opened for metallm's carry to 0.97.0 (metallm project faad1ada; its handoff notes hold the decision trail).
Decision (Aria for Pace, 2026-12-09, "option (a)"): build the full-DDL acl table factory here, on a branch off
develop, and have metallm register the tables from it. A drift-guard filter in metallm was refused (option (b), dead).

## Confidence check
1. **Problem:** a consumer's SQLAlchemy metadata must match what the platform migrations build (metallm's drift guard
   compares the two with alembic autogenerate). Packages that export a full-DDL factory (memory, intention, identity,
   skills, wake, scheduled-jobs) are matched by construction. The rest are copied by hand in the consumer and lag:
   against 0.97.0, metallm's copies of the acl five (49 differences; `register_rbac_l1_tables` is L1-shaped: Text,
   no indexes/FKs/uniques), conversations (yolo columns, v012 sort indexes, v014's dropped indexes), checkpoints and
   checkpoint_writes (langgraph v002 customer_id + index), audit_events (v002/v003 indexes) and
   threetears_tenant_moves (core, absent from the consumer's metadata) all differ.
2. **Success:** each of those tables has a factory whose DDL is identical to what its migrations build after the held
   contract step, pinned by a catalog parity test; metallm registers from them and its drift guard reports zero.
3. **Approach:** hand-written `Table` factories, as skills and wake have, because `TableSchema` cannot say
   `VARCHAR(n)`, `SMALLINT` or the acl CHECKs. The parity machinery the skills and wake tests each copy (~400 lines)
   moves to `threetears.core.testing.catalog_parity` first, and both tests move onto it, so seven tests share one.
4. **Out of scope:** changing any migration; the L1 mirror (`register_rbac_l1_tables` stays the L1 shape).

## Chunks
1. `threetears.core.testing.catalog_parity`: build the migrations in one schema, emit factories into another,
   compare columns, constraints and named indexes. Skills and wake parity tests rewritten onto it.
2. acl: `namespaces_table`, `groups_table`, `group_members_table`, `roles_table`, `role_assignments_table`,
   `register_acl_tables(metadata)`; parity test.
3. conversations `conversations_table`; langgraph `checkpoints_table`, `checkpoint_writes_table`; audit
   `audit_events_table`; core `tenant_moves_table`; parity tests.
   Built instead of core `tenant_moves_table`: `TENANT_MOVES_SCHEMA.to_sqlalchemy_table`, which already says the whole
   table (no length, CHECK or array a `TableSchema` cannot say), held to the table agent-acl's v007 creates by
   `test_the_moves_table_declaration_builds_what_v007_builds` in agent-acl's parity test, on Postgres and YugabyteDB.
4. CHANGELOG under Unreleased.

No commits or pushes without the owner's word.
