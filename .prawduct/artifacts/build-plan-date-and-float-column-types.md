---
artifact: build-plan
version: 1
scope: date-and-float-column-types
branch: feat/date-and-float-column-types
depends_on: [build-plan-filtered-store-contracts.md]
partition: "serial -- two type tags every tier reads, each tier spelling them once"
governed_by: [owner-rulings.md 2026-12-13, owner-rulings.md 2026-11-29 (temporary)]
last_validated: 2026-12-16
---

# Build plan: a calendar date and a float as column types

Off `feat/filtered-store-contracts` (this branch carries that one until it lands). One PR, area core, into develop.
Critic mode: one boundary review at the end (owner ruling 2026-11-29, temporary).

The consumer this is built for is an application outside this repo; this repo is public, so no consumer is named in
it. The owner holds the reference to it.

## Goals

Response taken: build. Owner ruling 2026-12-13: an application's store may have no method outside the contracts
here, and what a store needs and no contract names is added for every store that can answer it. A store here
refuses a table holding a column it cannot declare, so a table with a calendar date or a float cannot be registered
on any store today.

Product: two column type tags in `packages/core/src/threetears/core/collections/schema_backed.py`:

- `DATE_TYPE = "date"`: a calendar date, no time and no zone. Python `datetime.date` (never a `datetime`).
- `FLOAT_TYPE = "float"`: a 64-bit IEEE float. Python `float`.

How each tier holds them:

| tier | date | float |
|---|---|---|
| Postgres, YugabyteDB | `date` | `double precision` (cast spelled `float8`) |
| SQLite file store | ISO text under a declared type with a converter | `REAL` |
| BigQuery | `DATE` | `FLOAT64` |
| L1 (SQLite, DuckDB) | SQLAlchemy `Date` | SQLAlchemy `Float(53)` |
| L2 JSON | ISO text | JSON number |

Success:

- `packages/core/tests/l3_contract.py` gains a date column and a float column in its shared table; the same cases
  pass on the Postgres store (integration, both engines), the SQLite store (unit) and the BigQuery store (live):
  a row reads back with `type(value) is date` and `type(value) is float`, nulls read back as `None`, and a typed
  filter on the date column matches.
- `packages/core/tests/filtered_contract.py` gains date cases (`equals`, `among`, `not_among`) on all three stores.
- A collection over a schema with both types passes the tier parity check (`testing/tier_parity.py`).
- No site that dispatches on a type tag sends a date or a float down a default written for text.

Level: large (a type every tier reads).

Not in this plan: a string-array type (the one outside column that needs it is stored as JSON by its owner); a
naive-datetime type (removed on purpose, `tests/enforcement/test_no_datetime_type_columns.py` stays); a float as a
key, a bucket hash input or a set-filter operand.

## Decisions taken (inferred unless marked; flag at the boundary)

- DECISION: a float is a value column only. It is left out of `_ARRAY_TYPES`, `_BUCKET_HASH_KINDS`, `_KEY_HASHES`,
  `CANONICAL_CASTS` and `quiet_cleanup._decoded`, each of which already refuses a tag it does not list. A float
  compares inexactly and prints differently on each engine, so a key or an equality filter on one would answer
  differently store to store. `RowFilter` therefore refuses a float column, with a message that says so.
- DECISION: a date may be a key column and a filter operand. It is not a restore bucket's hash input: a stamped
  table keyed by a date is refused as it is today (`_BUCKET_HASH_KINDS`), until a hash for it is proven immutable
  and equal on Postgres and YugabyteDB. No consumer keys a stamped table by a date.
- DECISION: the float's SQL cast is written `float8`, never `double precision`: the SQLite store strips a cast as
  one word (`sqlite_file._CAST`), and `float8` is what Postgres, the BigQuery translator and the drift aliases all
  already read.
- DECISION: on write, a date column takes a `date` or its ISO text (`YYYY-MM-DD`); a `datetime` is refused
  (`TypeError`), because which day an instant falls on depends on a zone the column does not hold. A float column
  takes a `float`, an `int` or a `Decimal`, stored as a float; a `bool` is refused.
- DECISION: on read, a date column answers a `date`. ISO text (SQLite, L2, the rail) is parsed. A `datetime` that
  arrives is narrowed to its date: two transports decide by column name, not type (`nats_proxy.deserialize_row`
  reads any text in a `date_` column as an instant; the git codec's `datetime_columns`), and they hand the read
  normalizer an instant at midnight UTC for a stored date. The normalizer is the one place that knows the column's
  type, so the narrowing lives there and the name rules are left as they are. `rail_arrow_types` keeps refusing a
  `date_` column that is not an instant (it says to read it with `fetch`).
- DECISION: the rail answers a date as text (`_RAIL_TEXT_TYPES`) and a float as a JSON number
  (`rail_arrow_types`: `pa.string()` and `pa.float64()`).
- DECISION (changed while building): three sites keep what they do today for the two tags, because no consumer
  reaches them and each could only be tested by reaching into a private helper, which the private-binding gate
  forbids: a delta file's fixed `server_default` (a date or float default still refuses the opt-in, loudly), a run
  marker's prefix (`quiet_cleanup`, refuses loudly), and a cascade's key batch (`delete_cascade._CASTS`: a child
  keyed by a date binds `text[]`, which Postgres refuses at the statement, as it does a numeric or boolean key
  today).
- DECISION: `DATE_TYPE` and `FLOAT_TYPE` are read by `testing/tier_parity.py` and the stores, which satisfies the
  public-name gate without a ledger line.

## Sites (from a read of every tag dispatch in `packages/*/src`, 2026-12-16)

Wrong for a date or a float today because an unlisted tag falls to a text default; each gets a failing test first:

1. `backends/schema_sql.py`: `_SQL_CASTS` (falls to `text`), `decode_l2_value`, `normalize_write_value`,
   `normalize_read_value`, `_ARRAY_TYPES` (date only). `transport_param` is left alone: the rail's encoder already
   writes a date as ISO text, and its Arrow door picks a date column out by the value still being a date.
2. `backends/sqlite_file.py`: `_decl_for` (falls to `TEXT`; a float needs `REAL`, a date its own declared type and
   converter), `_bound` (an explicit `date` adapter after the `datetime` check).
3. `collections/copy_follower.py` `typed_text` (returns the text).
4. `collections/delete_cascade.py` `_CASTS` (falls to `text`).
5. (not taken) `data/migrations/stamp_tables.py` `_KEY_CASTS`, `ddl/row_epoch.py` `_KEY_HASHES` and
   `schema_backed._BUCKET_HASH_KINDS`: a date stays out of all three, so the refusal stays loud.

Refuses loudly today; each gains the entry:

6. `collections/schema_backed.py`: constants and `__all__`, `_RAIL_TEXT_TYPES`, `rail_arrow_types`,
   `_SAME_TYPE_CASTS` and `_fixed_default`, `to_sqlalchemy_table`, `_COLUMN_PYTHON_TYPES`.
7. `backends/bigquery/values.py` `_COLUMN_TYPES`; `backends/bigquery/ddl.py` `_CLUSTERED_TYPES` (date).
8. `backends/row_filter.py`: the refusal message names the types a filter compares.
9. `collections/quiet_cleanup.py` `_decoded` (date).
10. `testing/tier_parity.py`: `_L3_DATA_TYPES`, `_sample`.
11. `keyed/_joining.py` `_CASTS`: no float entry is added (a float is not a key).

Already right, verified by a test and not changed: `schema_sql.json_default`, `cache/sqlite.py` and
`cache/duckdb.py` (they read the SQLAlchemy type), `backends/bigquery/statement.py`, `data/migrations/drift.py`,
`backends/arrow_copy.py`.

## Chunks

### Chunk 01: Tags and value handling

Tags, write and read normalizers, L2 decode, casts, the SQLAlchemy and Python type maps, with unit tests.

### Chunk 02: The three stores

The three stores: Postgres spelling, SQLite declared types and adapters, BigQuery types; `l3_contract.py` and
   `filtered_contract.py` cases; unit tables per store.

### Chunk 03: The remaining sites

The remaining sites (5, 3, 4, 9, the rail and delta-file defaults), each with its test.

### Chunk 04: Tier parity, docs and records

Tier parity samples and data types; docs (`docs/adoption/core-sqlite.md`, `core-bigquery.md`, the docstring
   tables), changelog, change record.

## Done when

- Unit: `scripts/test.sh core` green, timing suite clean.
- Integration: `scripts/test-integration.sh core` green on Postgres and YugabyteDB.
- Live: the BigQuery contract and filter runs green (`-k bigquery`).
- `scripts/test.sh tests/enforcement`, `scripts/lint.sh`, `scripts/typecheck.sh core` green.
- Evidence recorded; `/prawduct:critic` boundary review with no open blocking finding.

## Not verified when this plan was written

- How the L3 rail's broker serializes a Postgres `date` and `float8` (it is outside this repo).
- Whether `pyarrow.json` reads `float64` in `backends/arrow_reply.py` as the rail writes it.
- Whether BigQuery takes a quoted literal as a `DATE` column default.
