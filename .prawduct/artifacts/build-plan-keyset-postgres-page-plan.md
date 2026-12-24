---
artifact: build-plan
version: 1
scope: keyset-postgres-page-plan
branch: fix/keyset-postgres-page-plan
partition: "serial -- one chunk, one module pair"
last_validated: 2026-12-13
---

# Build plan: a versioned keyset page on Postgres reads only its own rows (#1502)

One branch off develop, one PR into develop (owner, 2026-12-13: "file and fix", "open PR against develop"; no
0.96.8 yet). Then merged into #1447's branch (`merge/main-0966-into-develop`) so its night-size test goes green.
Critic mode: one cumulative review at the boundary.

## Requirements Confidence

**Level:** High. A measured defect with a repro and a measured fix (#1502).

## Goals

On Postgres, a keyset read of a versioned table reads about one version a row it answers, on every page, at any
prefix size; YugabyteDB statements unchanged.

Success:

- a new Postgres integration test: a multi-page read of a versioned table whose key past the pinned prefix is
  several columns, with its reset floor declared, reads at most its versions plus a page's edge per page (it reads
  about 4.7x today);
- `test_keep_record_live.py::test_reads_by_key_at_night_size` passes once this is merged into #1447's branch;
- unit tests: the page statement on Postgres names the cursor by the row comparison alone and the floor as a number;
  on YugabyteDB, the three forms and the floor's subquery as today.

Decisions (mine, for the boundary review):

- **The floor is read just before each page** (one seek of the run markers' key), named in the page as that number.
  First built once a read; review showed a copy or refill streaming across a reset would then take, on its later
  pages, keys whose only versions the reset hides, beside rows written after it (YugabyteDB, reading it in each
  page, hides them). Per page keeps today's behaviour exactly, for one extra statement a page on Postgres.
- **Listing pages are out of scope** (`keyset_page` / `newest_page_statement`: already the row comparison alone, the
  floor still a subquery, about 1.5x the versions by the measurement here): filed as a follow-up.
- **Only versioned reads change.** Plain pages already order by the full index and plan well; their three-form
  cursor stays as it is.
- **No planner setting**: the hub's broker admits only `work_mem` and `yb_fetch_row_limit`.

## Chunk 01: Postgres page statement

- `packages/interfaces/src/threetears/interfaces/keyed/keys.py`: `newest_relation(..., floor=None)`: a given floor names the reset cut as
  `epoch >= <int>`; `reset_floor(table, read_as)`: the statement reading the newest reset marker's epoch (no row: never
  reset).
- `packages/core/src/threetears/core/keyset.py`: a versioned read on Postgres reads the floor before each page and
  names its cursor by the row comparison alone; YugabyteDB unchanged.
- Tests as above. Verify: the touched unit test files, the new integration test, `test_newest_reads_cost_live.py`,
  `test_reset_marker_reads_live.py`, `test_keyset_*_live.py`, then the pool suite and integration at the boundary.
