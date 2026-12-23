---
schema: 1
type: feature
scope: no-whole-reads-partition-bound
date: 2026-12-23
title: The no-whole-reads gate lets a table bounded by one partition read whole, and prints each read
---
A declared category of whole read for 0.101.0 (owner ruling 2026-12-23, `.prawduct/owner-rulings.md`): a table that holds one partition's derived rows
alone, rebuilt from that partition's source. Motivated by scriob's engine, whose world-graph index holds one story's
rows (63 findings, all in that index).

- `NoWholeReadsConfig.partition_bounds`: table onto `PartitionBound(partition, reason)`
  (`packages/enforcement/src/threetears/enforcement/no_whole_reads/partitioned.py`). A read of a declared table of a
  kind in `_PARTITION_KINDS` passes (`whole-select`, `whole-aggregate`, `whole-delete`, `whole-update`,
  `non-key-where`, `unbound-where`, `unknown-schema`, `unknown-predicate`; not `unkeyed-sort`, a listing's sort
  declaration), as does a call or a `whole-call` reaching only such reads, or rebuilds of them. The bound is applied
  per relation inside the SQL judge (`Reader.partitioned`): a bounded table counts as keyed, so the judge goes on to
  the statement's other relations and a join to another table's whole read is still reported. Each read the bound is
  what lets through is printed and warned naming its partition and reason; one already exempt or declared is not.
- Refused, letting nothing through: a reason under 30 characters, no partition, a table no declaration the gate reads
  creates, a bound no whole read goes through.
- The relations an `UPDATE ... FROM` or a `DELETE ... USING` names beside its target are judged as reads
  (`sql._source_reads`, owner ruling 2026-12-23): one read by no key and no join to a keyed relation is reported;
  bound arrays (`unnest($1::uuid[])`) read no table; a self-join dedup takes the exemption a read takes.
- In a write, a derived table or a CTE's body, an unqualified column-to-column condition is now a join of that
  level's relations, as it already was at the top level and as an `ON` is; before, it counted them as read by key. It
  binds an outer row only in a subquery that has one (`sql._has_outer_row`, placing a derived table by the enclosing
  level's FROM list), over one relation.
- One declared key compared with another (`({_key_row(t, key)}) = ({_key_row(k, key)})`, both read as `{pk}`, each
  qualifier inside its interpolation) joins a level of exactly two relations by key (`sql._keyed`), so a staged change
  set keys the target it deletes from. Over three or more it cannot say which two it joins, so it keys none, and a
  third relation joined only by a column that is not its key is reported
  (`test_a_declared_key_matched_to_another_over_three_relations_keys_none_of_them`). The unqualified-condition change had read it as a condition on the target alone and
  reported 14-eng-ai-bot's staged Arrow delete (`proxy.py:3694`, `_stage_rows`, and its caller `:3918`); test
  `test_a_declared_key_matched_to_another_relation_s_declared_key_joins_them` in `test_write_sources.py`.
- A `WITH` whose CTEs are followed by an upper-case `INSERT INTO`, `UPDATE ... SET` or `DELETE FROM` and no `SELECT`
  is SQL (`sql._WITH_WRITE`, read on the masked text in `is_sql`) and judged as a write, its CTE's write included;
  only a `WITH` holding a `SELECT ... FROM` was before. No source module in 3tears or the two audited consumers writes
  one, and no gate's findings change. Tests: `test_a_with_ending_in_a_write_is_judged_as_a_write`,
  `test_a_with_is_sql_when_a_write_follows_its_ctes` in `test_write_sources.py`.
- A query written in parentheses with more after them (`(SELECT ...) UNION (SELECT ...)`), or run as written
  (`is_sql(run=True)` at an executing call), is SQL (`sql.is_sql`, `statement_shape`, through `_first_query`); before,
  it was never judged. One group alone, not run there, stays a fragment. `ScopeEpochs._read_changed` writes its legs'
  columns literally, so the gate reads their keys.
- A sqlite-vec `vec0` virtual table is a declared table keyed by its `PRIMARY KEY` column or `rowid`.
- A declared loop name (`declared_parameters`, `<function>.<loop name>`) judges a raw statement interpolating it once
  per declared table, as the option's documentation already said.
- #1653: a Python module's DDL is replayed in source order, not breadth-first, and a downgrade's body (`downgrade`,
  `@<registry>.downgrade(n)`) is not replayed; a column's inline `REFERENCES` is a foreign key named
  `<table>_<column>_fkey` or by its `CONSTRAINT`. Owner ruling 2026-12-23 (`.prawduct/owner-rulings.md`).
- Tests: `packages/enforcement/tests/no_whole_reads/test_partition_bound.py` (a join of a bounded table to an unkeyed
  one in the `JOIN` and comma forms, beside a bare interpolation, and through a whole-call; a table keyed through a
  bounded one by a join, a write's `USING` and a CTE; a whole-call reaching a bounded and an unbounded function; two
  bounded tables; an exempt bounded read not printed; a `vec0` table keyed by `rowid`), `test_inline_references.py`,
  the source-order and downgrade cases in `test_migration_order.py`, `test_write_sources.py` (a write's
  `USING` / `FROM` reads) and `test_parenthesised_query.py`; each guard mutation-checked.

## Consumer note
14-eng-ai-bot (develop `09cf82546`) and 14-eng-ai-bot-agents (develop `df08319b7`), walked with their own test
configs, report nothing from this change. Nothing changes for a repo that declares no bound. A repo with a module-level `DROP INDEX` written after a migration
function's `CREATE INDEX` of the same index now sees it dropped, as the database does; a downgrade's `DROP` no longer
drops what its upgrade creates. An `UPDATE ... FROM` or a `DELETE ... USING` whose source table is read by no key is
now reported: key it (a join on its key to the keyed target, or to bound rows such as `unnest($1::uuid[])`), or take
the exemption or `whole_read` declaration the same read as a `SELECT` would take. A write, derived table or CTE body
narrowed only by an unqualified column-to-column condition (`WHERE tid = aid`) is now reported, and a statement opening
with a parenthesised query and more after it, or run as written, is judged for the first time.
