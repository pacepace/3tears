---
schema: 1
type: feature
scope: no-whole-reads-partition-bound
date: 2026-12-23
title: The no-whole-reads gate lets a table bounded by one partition read whole, and prints each read
---
A declared category of whole read for 0.101.0 (owner approved): a table that holds one partition's derived rows
alone, rebuilt from that partition's source. Motivated by scriob's engine, whose world-graph index holds one story's
rows (63 findings, all in that index).

- `NoWholeReadsConfig.partition_bounds`: table onto `PartitionBound(partition, reason)`
  (`packages/enforcement/src/threetears/enforcement/no_whole_reads/partitioned.py`). A whole select, count, delete or
  update, a filter on no key, or a read with no key of a declared table passes, as does a call or a `whole-call`
  reaching only such reads. Each read let through is printed and warned naming its partition and reason.
- Refused, letting nothing through: a reason under 30 characters, no partition, a table no declaration the gate reads
  creates, a bound no whole read goes through.
- A sqlite-vec `vec0` virtual table is a declared table keyed by its `PRIMARY KEY` column or `rowid`.
- A declared loop name (`declared_parameters`, `<function>.<loop name>`) judges a raw statement interpolating it once
  per declared table, as the option's documentation already said.
- #1653: a Python module's DDL is replayed in source order, not breadth-first; a column's inline `REFERENCES` is a
  foreign key named `<table>_<column>_fkey` or by its `CONSTRAINT`.
- Tests: `packages/enforcement/tests/no_whole_reads/test_partition_bound.py`, `test_inline_references.py`, and a
  source-order case in `test_migration_order.py`; each mutation-checked.

## Consumer note
Nothing changes for a repo that declares no bound. A repo with a module-level `DROP INDEX` written after a migration
function's `CREATE INDEX` of the same index now sees it dropped, as the database does.
