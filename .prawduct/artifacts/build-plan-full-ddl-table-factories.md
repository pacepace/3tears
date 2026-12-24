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
2. acl: `register_acl_tables(metadata)`, the five access tables (`namespaces`, `groups`, `group_members`, `roles`,
   `role_assignments`); the per-table factories are private to it. agent-tools: `add_tool_columns(namespaces)`, the
   columns and index its platform migrations add to `namespaces`. Parity tests for both.
3. langgraph `register_checkpoint_tables(metadata, l1_eviction=)` (`checkpoints`, `checkpoint_writes`; per-table
   factories private); audit `audit_events_table(metadata, l1_eviction=)`; parity tests.
   `folders` and `conversations` need no factory: `FolderCollection.schema` and `ConversationsCollection.schema`
   say the whole table (`Column(max_length=)`, `TableSchema(checks=)`), so `to_sqlalchemy_table` is the
   declaration, held to the migrations by conversations' parity test.
   `threetears_tenant_moves` needs none either: `TENANT_MOVES_SCHEMA.to_sqlalchemy_table`, which already says the
   whole table (no length, CHECK or array a `TableSchema` cannot say), held to the table agent-acl's v007 creates by
   `test_the_moves_table_declaration_builds_what_v007_builds` in agent-acl's parity test, on Postgres and YugabyteDB.
4. CHANGELOG under Unreleased.

No commits or pushes without the owner's word.
