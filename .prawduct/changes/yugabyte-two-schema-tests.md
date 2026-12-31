---
schema: 1
type: fix
scope: yugabyte-two-schema-tests
date: 2026-12-26
title: The memory tests of two agent schemas in one YugabyteDB database run the migrations once, not twice
---
Three tests of `packages/agent/memory/tests/integration/test_schema_matches_declarations.py` ran the whole migration
chain in two schemas, about 740 statements of DDL. YugabyteDB commits its catalog on each statement and builds most
indexes in a tablet of their own, so on a runner whose disk is slow to force a write the three took 5 to 10 minutes and
at times passed the 600 s a test may take. `test_each_schema_has_its_own_unique_constraints` failed both nightlies of
2026-12-24 and 2026-12-25 that way: nothing hung, no statement stood out, and the time limit is as it was.

The second schema is now built from the collections' declarations, under 30 statements.

- The test of two schemas proves no less about the migrations' guards. The neighbour holds every declared table, column,
  primary key and unique constraint, and memory's indexes. It holds no foreign key, and no name that only an older build
  held: the old test caught no guard through one of those names. The neighbour is now also checked unchanged at the end.
- Shown on PostgreSQL by making a guard look in both schemas. Of the 54 guards written in the migration modules, taken
  in turn, the old test failed for 12 and the new one for those 12 and one more. The four primary key swaps share one
  guard, in `replace_primary_key`: with it misled for `memories` alone, the new test fails.
- The two tests that compared an upgraded schema's indexes with a fresh build's now compare them with the declared
  ones, which the test of two schemas holds a fresh build to. A primary key is compared by its columns: a migration
  names some of them, and no declaration does.
- The two schemas are dropped through `drop_schema`, which runs a refused drop again as every other schema's is.

## Consumer note
none: tests only; no package changes.
