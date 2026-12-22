---
artifact: build-plan
version: 1
scope: bigquery-l3
branch: feat/bigquery-l3
depends_on: []
partition: "serial -- one store; its statement layer, its transactions and its schema registration interlock"
governed_by: [owner-rulings.md 2026-12-13, owner-rulings.md 2026-11-29 (temporary)]
last_validated: 2026-12-13
---

# Build plan: BigQuery as an L3, held to the contract Postgres and SQLite keep

Off `origin/develop` (0.97.0). One PR, area core, into develop. Critic mode: one boundary review at the end (owner
ruling 2026-11-29, temporary).

The consumer this is built for is an application outside this repo; this repo is public, so no consumer is named in
it (code, tests, plan or `_public_api_consumers.txt`, whose entries say "an application that uses the store"). The
owner holds the reference to it.

## Goals

Response taken: build. Owner ruling 2026-12-13: BigQuery is a supported L3 beside Postgres, SQLite and the git store,
"no half way done". An application that keeps its state as 3tears collections picks BigQuery by configuration, and a
collection that works on Postgres works on BigQuery.

Product: `BigQueryL3Backend`, opened by `l3_store("bigquery://<project>/<dataset>")`, documented as a supported L3
with when to choose it and what it costs.

Success:

- `BigQueryL3Backend` passes `SqlStoreContract` and `CollectionOverStoreContract` (with L2 and without) from
  `packages/core/tests/l3_contract.py` with that file unchanged: no branch, no skip, no case removed.
- It has no public method outside the protocols in `backends/protocol.py`.
- `l3_store(url)` picks it; the lazy exports, the `bigquery` extra and the enforcement ledgers hold it.
- The docs say when to use each L3 and what BigQuery cannot do.

Architecture: a subpackage `threetears.core.backends.bigquery` (as `backends/git/`), the `google-cloud-bigquery`
client behind a core extra, every client call on a worker thread.

Constraints and trade-offs:

- BigQuery is a warehouse: a single-row write is a query job that takes on the order of a second. The store is
  correct first; it is not a store for a hot write path, and the docs say so.
- BigQuery enforces no uniqueness and no primary key. The store enforces them inside the write statement.
- BigQuery has no savepoint. A transaction opened inside a transaction is refused, naming why.
- The contract runs only against a real BigQuery dataset. No emulator is trusted for it (Inferred: the public
  emulator does not model sessions, transactions or DML conflict rules closely enough to count as proof). So the live
  run is `live` and `secrets` marked and env-gated, runs locally, and never reaches the testament pool. The pool
  proves the pure layers (statement translation, value binding, DDL rendering, error mapping).

Level: large (a new store, a foreign API, a public surface).

Not in this plan (their own branches, after this one): the keyed helpers on BigQuery (`threetears.core.keyed`, the
`Dialect` enum, the no-whole-reads checker reading `@pN`); the storage operations an outside store has and no contract
here names (latest row per key, counts, projected scans, pattern scans, filtered and ranged deletes, nearest-vector
search, bulk load), each added as an optional protocol every SQL store implements or dropped.

## Decisions taken (inferred unless marked; flag at the boundary)

- [DECISION: the store is in the contract's schema tier (typed columns, conflict modes, fences, raw SQL), not the first
  tier | owner ruling 2026-12-13: a full peer of Postgres and SQLite]
- [DECISION: one row per key, always; no append mode where a key holds several rows and a reader picks the newest |
  the contract knows one row per key, and a second write shape is a behaviour the stores of a tier would differ on.
  Consequence for a consumer that appended: every write becomes a MERGE, slower per row; `upsert_many` is the batch
  path]
- [DECISION: structured writes are GoogleSQL MERGE statements built by this store's own builders from the registered
  `TableSchema`; `schema_sql`'s Postgres statements are not translated | `INSERT ... ON CONFLICT ... DO UPDATE ...
  WHERE` has no token-level GoogleSQL form. The semantics (conflict modes, immutable columns, partial update, fenced
  update, NULL-safe and ordered fences) are held equal by the contract suite. The choice of statement kind still goes
  through one decision function shared with the SQL stores where `schema_sql` exposes it without SQL text; step 0 of
  chunk 04 reads `build_upsert_statement` to settle how much is shared]
- [DECISION: raw SQL (`fetch`, `fetchrow`, `fetchval`, `execute`) takes the Postgres spelling the other stores take
  and is rewritten with the repo's SQL tokenizer (`SQL_TOKEN`, `each_placeholder`): `$n` to `@pN`, `"ident"` to
  backticks, `::type` casts to `CAST` or dropped, an unqualified table resolved by the job's default dataset | a
  caller's statement must run on any SQL store; a regex over SQL text misreads strings and comments. A construct with
  no GoogleSQL form (`ON CONFLICT`, `RETURNING`, `DISTINCT ON`, row locks) is refused naming it, never passed through
  to fail far away]
- [DECISION: parameters are typed from the registered column when the statement names one, else from the Python value;
  a `None` whose type cannot be known is written inline as `NULL` | BigQuery needs a type for every parameter and
  cannot infer one from NULL]
- [DECISION: values read back are coerced by declared column type through `schema_sql.coerce_row`, as SQLite does |
  the typed round trip (UUID, Decimal, bytes, aware UTC instants, JSON) is the contract's]
- [DECISION: column types: uuid, string, enum to STRING; datetimetz to TIMESTAMP; jsonb to JSON; bytes to BYTES; int,
  bigint to INT64; bool to BOOL; numeric to NUMERIC (declared precision kept); vector to ARRAY<FLOAT64>; tsvector
  refused at registration | TIMESTAMP holds microseconds as Postgres does; BigQuery has no text-search vector type]
- [DECISION: `register_schema` creates the table itself and compares the stored shape; additive changes only (a new
  nullable column); anything else refused naming the difference; refused during an open transaction; a qualified table
  name refused | the SQLite store's rules, for the same reasons]
- [DECISION: a column not declared nullable is `NOT NULL` (REQUIRED); the refusal is mapped to
  `asyncpg.NotNullViolationError` | the contract asserts that type]
- [DECISION: uniqueness (the primary key under conflict mode raise, unique constraints, unique indexes with partial
  `where` and `nulls_not_distinct`) is checked inside the one write statement, which fails with a marked error the
  store maps to `asyncpg.UniqueViolationError` | BigQuery enforces none; a check in a second statement would let two
  writers both pass. Step 0 proves the single statement is safe under two concurrent writers before the design is
  trusted; if it is not, the write runs in a transaction and the plan is amended with the owner]
- [DECISION: `transaction()` and `acquire()` yield a connection object bound to a BigQuery session;
  `conn.transaction()` runs `BEGIN TRANSACTION` and `COMMIT` or `ROLLBACK` in that session, so a transaction reads its
  own writes and writes nothing when its block raises | the contract's transaction; a queued script would not read its
  own writes]
- [DECISION: a nested `transaction()` on a connection already in one is refused with a `RuntimeError` naming that
  BigQuery has no savepoint | a silent join would commit what the inner block meant to roll back]
- [DECISION: `conn=` is validated as SQLite validates it (another store's connection, a released connection, a write
  from the task holding a transaction without `conn`) | one set of refusals across the SQL stores]
- [DECISION: every client call runs on a worker thread; a job is started with a client-chosen job id and awaited; a
  cancelled caller cancels the job and waits for BigQuery to confirm before control returns | a write that may or may
  not have landed is the failure a durable store must not have]
- [DECISION: `scan` reads in bounded pages by key order with a GoogleSQL key comparison written out column by column |
  GoogleSQL has no row-value comparison]
- [DECISION: `execute` answers a command tag in the Postgres form (`UPDATE n`, `INSERT 0 n`, `DELETE n`) from the
  job's affected-row count | `parse_rowcount` and callers read the last token]
- [DECISION: protocols satisfied: `L3Backend`, `DurableStore`, `SchemaRegisteringStore`, `BulkDurableStore`,
  `TruncatingStore`, `OrderedDurableStore`; the rest are not claimed in this plan | the same set SQLite holds; each
  further one is added with a test on its own]
- [DECISION: `answers_from_yugabyte` answers False so the dialect ask sends no `SELECT version()` | as SQLite]
- [DECISION: the live run names its dataset in `THREETEARS_TEST_BIGQUERY_DATASET` (`project.dataset`), uses
  application default credentials, creates every table under a per-run random prefix and drops them at teardown; the
  store takes a table prefix for this | a shared dataset must not see collisions or leftovers; nothing about the
  dataset is written in this repo]

## Chunk 01: statement translation and value binding

**Foreign API:** google-cloud-bigquery

Step 0 (verify-api): a probe script, run against a real dataset, records what the design above assumes. Results go in
this plan under "Verified" before any code that depends on them:

1. a session (`create_session`) carries `BEGIN TRANSACTION` across separate query jobs and a later job in it reads an
   earlier job's uncommitted write; `ROLLBACK` discards; a nested `BEGIN` is refused;
2. `num_dml_affected_rows` for MERGE (insert, update, no match), UPDATE and DELETE, inside and outside a session;
3. a MERGE whose source calls `ERROR(...)` when a uniqueness check finds another row fails the whole statement, and
   two such MERGEs started together cannot both land;
4. writing NULL to a REQUIRED column: the exception type and message;
5. parameter types: STRING, INT64, BOOL, BYTES, NUMERIC, TIMESTAMP, JSON; a NULL parameter with a declared type;
6. cancelling a running job: what the client reports and when the job is final;
7. DDL in a transaction is refused; `TRUNCATE TABLE` in a transaction;
8. how long a single-row MERGE takes (ten samples).

Then, tests first, no network:

- `packages/core/src/threetears/core/backends/bigquery/statement.py`: Postgres-spelled statement to GoogleSQL
  (placeholders, identifiers, casts, refused constructs).
- `packages/core/src/threetears/core/backends/bigquery/values.py`: column type map; Python value to typed query
  parameter; BigQuery row to Python types.
- Tests: `packages/core/tests/unit/backends/test_bigquery_statement.py`,
  `packages/core/tests/unit/backends/test_bigquery_values.py`.

Done when: the probe's results are recorded; the two test files pass (`./scripts/test.sh core <file>`); lint and
`typecheck.sh core` pass.

## Chunk 02: jobs, sessions, connections, transactions, error mapping

**Foreign API:** google-cloud-bigquery

- `packages/core/src/threetears/core/backends/bigquery/jobs.py`: start a job with a chosen id, await it off the loop, cancel and wait on cancellation,
  read rows and the affected-row count.
- `packages/core/src/threetears/core/backends/bigquery/errors.py`: BigQuery refusals to the asyncpg exception types.
- `packages/core/src/threetears/core/backends/bigquery/store.py`: `BigQueryL3Backend` open/close/health, `acquire`, `transaction`, the connection object,
  `fetch`/`fetchrow`/`fetchval`/`execute`/`execute_batch`.
- Tests: error mapping and connection refusals with no network; the session and transaction behaviour live
  (`packages/core/tests/live/test_bigquery_l3_store_live.py`).

Done when: the no-network tests pass on the pool; the live file passes locally against the named dataset.

## Chunk 03: schema registration

- `packages/core/src/threetears/core/backends/bigquery/ddl.py`: `CREATE TABLE` from a `TableSchema`; stored shape read and compared; additive change.
- `register_schema` on the store, with the SQLite store's refusals.
- Tests: DDL rendering and shape comparison with no network; create, re-register, add a column, refuse a change, live.

Done when: both pass as in chunk 02.

## Chunk 04: the durable operations

Step 0: read `schema_sql.build_upsert_statement` and settle what is shared with the SQL stores.

- `packages/core/src/threetears/core/backends/bigquery/writes.py`: MERGE builders for insert, replace, ignore, raise, partial update, immutable columns,
  the fenced update and upsert, the NULL-safe fence, the ordered upsert; uniqueness checks; delete; fetch; scan pages.
- `fetch_one`, `upsert`, `upsert_ordered`, `upsert_many`, `delete`, `scan`, `truncate` on the store.
- Tests: builders with no network; `packages/core/tests/live/test_bigquery_l3_contract_live.py` subclasses
  `SqlStoreContract` and `CollectionOverStoreContract`, both L2 modes.

Done when: the contract file passes locally with every case run (the run's `-rs` output shows no skip), and
`l3_contract.py` has no diff.

## Chunk 05: the URL, the exports, the ledgers, the store's own tests

- `l3_store("bigquery://<project>/<dataset>")`; lazy exports in `packages/core/src/threetears/core/backends/__init__.py`; the `bigquery` extra and
  `_EXTRA_FOR_MODULE`; `_public_api_consumers.txt`; `test_epoch_discipline` `_PRIMITIVES` for `truncate`.
- BigQuery-own live tests: two writers on one key, two writers on one unique value, a write cancelled mid-job, a
  nested transaction refused, DDL refused in a transaction.

Done when: the enforcement suite, `test_lazy_init`, lint, `typecheck.sh core` and `test.sh core` pass on the pool; the
live files pass locally.

## Chunk 06: docs and the change record

- `docs/adoption/core-bigquery.md`; the "Choosing an L3" table in `core-sqlite.md`; `docs/integration-guide.md`;
  `packages/core/README.md`; CHANGELOG `## Unreleased`; `.prawduct/changes/bigquery-l3.md`.

Done when: `./scripts/check-all.sh` passes; the Critic's boundary review is run and its findings closed; reflection
written.

## Verified (chunk 01 step 0, 2026-12-13, real BigQuery, google-cloud-bigquery as locked)

Two probe runs on throwaway tables, dropped after. What the design may rest on:

1. Sessions and transactions. A session (`create_session`) carries `BEGIN TRANSACTION` across separate jobs; a later
   job in it reads the earlier jobs' uncommitted writes; a job outside it does not. `ROLLBACK` discards. A second
   `BEGIN` is refused ("Only one transaction at a time is supported"). A statement that fails inside a transaction
   leaves it open and usable. DDL on a permanent table is refused inside one; `TRUNCATE` is allowed and rolls back.
   `COMMIT` with none open is refused ("No active transaction found").
2. Row counts. `num_dml_affected_rows` is exact for MERGE (insert 1, update 1, no match 0), UPDATE, DELETE and INSERT,
   in a session too. In a script, `@@row_count` after the statement carries it.
3. **One statement is not exclusive.** Two MERGEs of one new key, started together, both inserted in 6 rounds of 6.
   A uniqueness check inside the MERGE (`ERROR(...)` in its source, which must be referenced by a `WHEN` clause or it
   is never evaluated) let both writers in on 5 rounds of 6. A transaction holding only that MERGE let both in on 2
   rounds of 4. So the decision "checked inside the one write statement" below is wrong, and is replaced.
4. **What does exclude.** A transaction that first updates one row both writers update, then runs the MERGE: one row
   in 4 rounds of 4 for a shared key, and one row plus a uniqueness refusal for the other writer in 4 of 4 for a
   shared unique value. The loser fails with "Transaction is aborted due to concurrent update against table ..." (or
   "Could not serialize access to table ...") and lands on a retry (1 to 3 tries seen). Two transactions updating
   different rows of one table also collide: the exclusion is per table, not per row.
5. A plain fenced `UPDATE ... WHERE key AND fence = @old` needs no transaction: of two started together exactly one
   affected a row, 4 rounds of 4. Plain updates of different rows of one table both land.
6. A NULL into a REQUIRED column fails with "Required field <name> cannot be null" (`BadRequest`, reason
   `invalidQuery`), from INSERT, MERGE and UPDATE alike.
7. Parameters. STRING, INT64, BOOL, BYTES, NUMERIC, TIMESTAMP, FLOAT64 and arrays bind and read back as their Python
   types. A JSON parameter takes a Python value and encodes it once (a `str` handed to it is stored as a JSON string,
   not parsed); a JSON column reads back decoded. A typed parameter may be NULL; an untyped one is refused ("Invalid
   query parameter type"). Positional and named parameters do not mix.
8. GoogleSQL. `IS NOT DISTINCT FROM` exists. A row comparison `(a, b) > (c, d)` does not ("Greater than is not
   defined for arguments of type STRUCT"). `"x"` is a string. A correlated subquery in a MERGE `WHEN` clause is
   refused.
9. Tables. `get_table` raises `NotFound` for a missing table. A stored field reads as `STRING`, `INTEGER`, `BOOLEAN`,
   `FLOAT`, `NUMERIC` (with precision and scale), `TIMESTAMP`, `BYTES`, `JSON`, mode `REQUIRED`, `NULLABLE` or
   `REPEATED`, with its default expression. `ALTER TABLE ADD COLUMN` adds a nullable column; a required one is
   refused; one with a default is refused in a single statement (add, set the default, then fill).
10. Cancelling. `job.cancel()` returns at once; the job reads `DONE` about six seconds later with reason `stopped`.
11. Time, single statements: a one-row MERGE 1.7 to 2.6 s; a point read 0.7 to 0.9 s; a 500-row MERGE 1.7 s. The
    locked transaction of finding 4 as one script job: 4.9 to 5.5 s.

### Decisions replaced by these findings

- [DECISION: a write that may insert a row, or that writes a table declaring a unique constraint or index, runs as one
  script job: `BEGIN TRANSACTION`, an update of the table's lock row, the uniqueness checks and the MERGE, `COMMIT`.
  The lock row lives in a companion table the store creates beside each registered table, one row in it. The store
  retries the script when BigQuery aborts it for a concurrent update | findings 3 and 4: nothing less keeps one row a
  key or a unique value under two writers, in one process or many. A companion table for each table, not one shared
  lock table, because the exclusion is per table (finding 4) and a shared one would queue every table's writers
  behind each other. Cost: about 5 s for a single-row write, and one writer at a time per table. Replaces "checked
  inside the one write statement"]
- [DECISION: a fenced update of a table with no unique constraint, and a delete, are single statements | finding 5]
- [DECISION: inside a caller's transaction the same lock-row update and MERGE run as jobs in the caller's session, and
  a concurrent-update abort is raised to the caller as `asyncpg.SerializationError` (SQLSTATE 40001), not retried |
  the store cannot replay a caller's block; 40001 is what Postgres and YugabyteDB raise for the same event]
- [DECISION: `register_schema` checks what needs no network (a type with no BigQuery form, a qualified name, a default
  it cannot spell, a table feature it does not serve) and records the schema; the table is created or compared on its
  first use, off the event loop, once | registration is synchronous and runs on the loop from a collection's
  constructor, and a BigQuery call there would hold the loop for a second a table. Unlike SQLite nothing is refused
  for an open transaction: the DDL is its own job outside any session. Replaces "refused during an open
  transaction"]
- [DECISION: an additive change is a new nullable column, with or without a default (added, default set, stored rows
  filled); a new column that is not nullable is refused naming it | finding 9]
- [DECISION: refused at registration, naming the feature: versioned tables, stamped epochs, moveable columns, a
  tsvector column | each is built on Postgres triggers, `RETURNING` or `GREATEST` chains this store has no form of
  yet; a silent partial would lose moves or versions]
- [DECISION: the live run creates the contract's own tables (`l3c_*`) in the dataset it is given and drops them when
  it ends; the store has no table prefix | a prefix would be public surface built for a test; one run at a time per
  dataset is the constraint, stated in the test's docstring. Replaces the per-run prefix]
- [DECISION: the MERGE builders take their column choice and parameter values from `schema_sql`
  (`insert_columns_for_data`, `cas_mutable_columns_for_data`, `build_insert_params`, `pull_value`,
  `normalize_write_value`) and spell only the statement themselves; which of the three write shapes applies is one
  function in `schema_sql` both SQL stores and this one call | the rule for what a write sets stays in one place]
- Known gap, stated in the docs: uniqueness and one-row-a-key hold for the store's own operations. A raw `INSERT`
  through `execute` is BigQuery's own statement and checks neither.

## Verified (later probes, 2026-12-13, real BigQuery, throwaway tables, all dropped)

12. An open transaction that has updated a table's lock row makes every outside locked writer fail fast (about
    1.5 s) with the concurrent-update abort. The message names the holder: `Blocking job: <project>:<location>.<job
    id> under transaction: <id>`.
13. `RAISE USING MESSAGE = '...'` after a MERGE in a script transaction with no handler rolls the write back, the
    message reaches the client, and later writes succeed.
14. `CALL BQ.ABORT_SESSION()` with a transaction still open (no `ROLLBACK`) keeps the tables it wrote closed to
    writers for about 312 s. A session abandoned with neither was still closed at 411 s; the upper bound was not
    found.
15. `ROLLBACK TRANSACTION` then the abort releases the tables at once.
16. A script job (lock update, MERGE, checks, `SELECT n`, no `BEGIN`/`COMMIT`) runs inside a session transaction in
    about 6 s. A check that raises inside a session leaves the MERGE's row in the transaction and the transaction
    usable.
17. A table created through the API takes `default_value_expression`, REQUIRED fields and clustering. A MERGE whose
    source is `SELECT @p AS col ... UNION ALL SELECT ...` carries STRING, JSON, NUMERIC, BYTES and ARRAY<FLOAT64>,
    typed nulls and an empty array included; an omitted defaulted column takes its default.
18. Cancelling a script mid-transaction: the job ends about 11 s later, the transaction is rolled back, and the next
    write lands.
19. A blocked writer can read the blocking job from the refusal; `get_job` on it gives the session id and the job's
    creation time. A second client that attaches to that session and runs `ROLLBACK TRANSACTION` then
    `CALL BQ.ABORT_SESSION()` releases writers at once; the owner's next statement fails with "Session ... has
    expired and is no longer available". `INFORMATION_SCHEMA.SESSIONS_BY_USER` needs `bigquery.jobs.list`, which a
    plain job-running account does not hold, so the store does not depend on it.
20. Client library, read from its source: with a caller-given job id a re-sent insert raises `Conflict`, answered by
    `get_job`; `job_retry=None` is required with one's own job id, and `result()` then does not run the job again.

### Decisions replaced by the later findings

- [DECISION: uniqueness is checked after the write, inside the same transaction: a grouped count over the constrained
  columns that raises when a group holding a written key has more than one row. `raise` mode checks the key before a
  plain `INSERT` | finding 13: a raise after the write undoes it, and one check then covers both the row written and
  the row it collides with. Replaces "the uniqueness checks and the MERGE" in that order]
- [DECISION: inside a caller's transaction a write is one script job without `BEGIN`/`COMMIT`; any job that fails
  marks the transaction failed, every later statement raises `InFailedSQLTransactionError` (25P02), and the exit
  rolls back | finding 16: BigQuery leaves the transaction usable with the failed write still in it, which Postgres
  never does; the store supplies the Postgres behaviour. Replaces "run as jobs in the caller's session"]
- [DECISION: a transaction may live `transaction_limit` seconds (default 300). Past it the owner's statements and its
  commit are refused (SQLSTATE 25P04) and the exit rolls back. A writer blocked by a session whose blocking job is
  older than the limit plus 30 s rolls that session back and ends it | findings 14 and 19: a process that dies
  mid-transaction otherwise closes its tables to every writer for five minutes or longer, with no bound found. The
  limit is what makes it safe for a stranger to end the session: the owner has already refused to go on]
- [DECISION: every transaction end is an explicit `COMMIT` or `ROLLBACK` followed by the session abort | findings 14
  and 15]
- [SUPERSEDED by the parity decisions below: an additive change is a new nullable column without a default; a new
  column with a default, or one that is not nullable, is refused naming it]

## Verified (parity probes, 2026-12-13, real BigQuery, throwaway tables, all dropped)

21. A transaction reads every table as it stood when the transaction began. A table created after that is refused
    inside it, in one of two wordings seen on identical runs: `400 Invalid time travel timestamp <t> for table
    <table>. Cannot read before <t2>`, or `400 Not found: Table <table> was not found in location <l>`.
22. Add a nullable column through the tables API, `ALTER COLUMN SET DEFAULT`, then `UPDATE ... WHERE col IS NULL`:
    each step works on a table that holds rows, `CURRENT_TIMESTAMP()` included. A row inserted between the second
    and third step takes the default.
23. A table's labels are set and removed with `update_table(["labels"])`; a label sent with a null value is removed.
    An update against a stale etag is refused with `PreconditionFailed`.
24. A bulk write of 9,000 two-column rows (three jobs in one transaction) lands whole and scans back in pages.
25. Two stores with a client each, writing one key or one unique value at once, leave one row. A writer blocked by an
    open transaction waits it out. A session its owner abandoned is rolled back by a blocked writer of a store whose
    transactions live a second.

### Decisions replaced by the parity findings (the owner ruled the BigQuery store a full peer of the Postgres one)

- [DECISION: an additive change is a new column that is nullable or has a default. The column is added nullable and
  without a default (BigQuery adds one no other way), its default is set, then the rows already stored are given it.
  A label `tt3_fill_<hash>` goes on the table in the change that adds the column and comes off after the fill, so a
  store that finds one finishes what another began. Only a new column that is required and has no default is
  refused. A stored column lacking the default its declaration names is refused unless it carries the label |
  finding 22. The steps are not one transaction: until the fill ends a reader may see a null in the new column.
  Replaces the narrowed decision above]
- [DECISION: a unique constraint or unique index declared over a table that already holds rows is checked once, the
  first time the table is used: the rows are grouped by its columns, and a shared value is refused naming the
  constraint (`BigQueryStoreFormatError`). A label `tt3_unique_<hash>` records each one found clean; a table the
  store creates carries the labels from creation | writes are held to a constraint only from the moment it is
  declared, so rows stored before are the only ones that could break it]
- [DECISION: the check after a write reads by key: a row the write named, and another row holding the same value
  under a different key. Two nulls are one value only for an index declaring nulls not distinct, compared as JSON
  text | BigQuery has no index, so the read still scans the constrained columns; the shape is the one the
  no-whole-reads gate holds every statement to. Replaces the grouped count]
- [DECISION: a write through the store is held to the declaration before any job is sent: a null in a key column or
  a column declared not nullable raises `asyncpg.NotNullViolationError` | a column added to a stored table is
  stored nullable, so BigQuery itself would take the null]
- [DECISION: `transaction()` stores every registered table before it begins and records which were stored; a raw
  statement outside a transaction stores them too. A structured operation inside a transaction on a table stored
  since is refused by the store before any job is sent, with a `RuntimeError` saying so, and the transaction is
  failed. A raw statement inside one is sent as written (its tables are named only in its text) and either of
  BigQuery's two refusals is raised as the same `RuntimeError`, the not-found one only when it names a table
  registered since | finding 21: BigQuery's wording is not stable, so the structured path does not depend on it]
- [DECISION: no store method reaches into another object's private state, class state is immutable values replaced
  whole, job ids are uuid7, and the two schema-change reads (`_fill_default`, `_refuse_stored_duplicates`) are
  declared with `whole_read(kind="schema_change")`, a proof test each and one speed test at 100,000 rows | the
  repo's enforcement suite]
- [DECISION: the two live test files live in `packages/core/tests/live/` and are listed in `HERE_FILES` | the pool's
  integration suite must not collect a test that needs credentials]
- [DECISION: the GIN-predicate gate does not count GoogleSQL's `@@row_count` as a full-text match | it is a system
  variable written with the same two characters; a real match in the same literal is still caught, with a test]
- Known limits, stated in the docs: transactions do not nest; a raw `INSERT` sent through `execute` is BigQuery's
  own and checks no key, uniqueness or declared nullability; non-unique indexes and foreign keys are not kept; the
  nullability of a table that already exists is not compared; versioned, stamped and moveable tables and text-search
  columns are refused; a writer still running the older declaration during a rolling deploy does not check a newly
  declared unique constraint; every insert-capable write is one job of seconds and one writer a table at a time.

### Decisions settled at the boundary review (2026-12-13)

The review found two decisions under "Decisions taken" that the code did not keep and no later block replaced. Both
are now kept, and every other decision in that list was read against its module.

- [DECISION: the refused constructs are read from the statement's tokens before any job is sent: `ON CONFLICT`
  (followed by a bracket, `DO` or `ON CONSTRAINT`, since `conflict` alone may name a column), `RETURNING`,
  `DISTINCT ON`, `FOR [NO KEY] UPDATE`, `FOR [KEY] SHARE`. Each raises a `ValueError` naming it | keeps the decision
  as written; the code had sent them to BigQuery]
- [DECISION: `= ANY(...)` and `<> ALL(...)` are rewritten to `IN UNNEST(...)` and `NOT IN UNNEST(...)` (`IN (...)`
  and `NOT IN (...)` over a query); `ANY` or `ALL` under another comparison is refused naming it | they have a
  GoogleSQL form, and most statements written for the SQL stores use them]
- [DECISION: a raw statement's parameter is typed by, in order: the cast on its placeholder; the registered column
  the statement sets it against (a comparison either way round, `IS [NOT] DISTINCT FROM`, `SET`, an `IN` list, an
  `INSERT` column's place, `= ANY` as an array of the column's type) when the statement names a registered table
  declaring that column and every such column is of one BigQuery type; the Python value | keeps the decision as
  written; the code had typed by cast or value only, so a text bound to a JSON column was refused]
- [DECISION: `register_schema` during an open transaction is not refused; the table is refused when the transaction
  uses it | already recorded under the parity findings (the transaction and table rule); noted here because the
  line under "Decisions taken" still reads otherwise]
- [DECISION: the store takes no table prefix; each live run makes a dataset of its own instead. The run names its
  project in `THREETEARS_TEST_BIGQUERY_PROJECT`, makes `tt3_l3_run_<run>` with a one-day table expiry, runs the
  contract and the store's tests in it, and deletes it; a dataset of the family more than a day old is deleted by
  the next run (`packages/core/tests/live/bigquery_dataset.py`) | owner ruling 2026-12-13, replacing the per-run
  prefix decision. Postgres and SQLite separate tenants by schema and by file; BigQuery's unit is the dataset, and a
  prefix would mean rewriting table names inside raw statement text. The credential needs to create and delete
  datasets in the project]
- [DECISION: a credential that may not create a dataset names an existing one in `THREETEARS_TEST_BIGQUERY_DATASET`;
  the run then makes only tables there, the store's own tests naming theirs by the run, and one contract run at a
  time | owner ruling 2026-12-13: the credential at hand is refused `bigquery.datasets.create` in both projects it
  can reach, so the per-run dataset could not be exercised with it. NOT VERIFIED: the per-run dataset path has run
  only as far as that refusal; `run_dataset`'s create and `remove_run_datasets` have not run against BigQuery]
- Review observations fixed in the same pass: two rows of one key in `upsert_many` keep the first row's immutable
  columns; `bulk_writes` runs off the event loop; a transaction's readable tables are read before `BEGIN`; a missing
  `google.*` module names the `bigquery` extra only when it is one that extra provides; a job looked up after a
  conflicting resend is looked up in the dataset's location when the client names none.
