---
schema: 1
type: test
scope: one-batch-for-the-root-schema
date: 2026-12-28
title: On YugabyteDB the root integration tests that share a migrated schema run in at most four batches
---
190 tests of `tests/integration` take one schema that holds every package's tables: about 650 statements of DDL, which
YugabyteDB takes minutes over. Its fixture had a name of its own, so the grouping of tests that share a migrated schema
did not see it, and every batch the pool made of these tests built the schema again, up to four at once on one runner.

The fixture is now `applied_schema`, the name every package's shared schema has, and the grouping needs no change. A
test that proves an engine without naming the schema in its fixture's signature is refused at collection.

One build costs what it did. The time a test may take is as it was.

## Consumer note
none: tests only; no package changes.
