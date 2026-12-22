# Copies, delta files and file sets

3tears keeps a copy of your tables in shared memory on each pod and a delta file for every commit on a shared volume.
This page covers four tasks: publishing files from a table that readers fetch, reading the copy by key, following the
delta files from any position, and what happens when something is lost. Each step costs work in proportion to the
change, not to the table. Nothing on this path reads L3, and nothing rebuilds a whole table.

Every Python block below is a verbatim excerpt of one runnable sample,
[`packages/core/examples/orders_file_sets.py`](../packages/core/examples/orders_file_sets.py). It uses one table,
`orders`, keyed `(region, customer, order_id)`, with one part and one file-set cut per region. Run it from the repo
root:

```bash
uv run --frozen python packages/core/examples/orders_file_sets.py
```

It needs no database and no NATS server. Two stand-ins in the sample play
what a pod gets from 3tears' writer: `SampleLog`, the epoch log plus the writer's fold of it into the durable list,
and `SampleAsks`, the writer's answer to a request for a lost file. Everything else is the library as a pod runs it.

## Shared facts

| Name | What it is | Value or unit |
|---|---|---|
| token | A commit's place in a table's epoch log | `{incarnation}:{N}`; `N` is shared by every table, so one table's numbers are not consecutive |
| list position | A record's place in the table's durable delta list | `DeltaListPosition(token, position)`; `position` counts 1, 2, 3 for each table |
| recorded position | What a file-set cut records for each source table | `{incarnation}:{N}@{K}` (`position_text`; read by `delta_list.RecordedPosition.parse`, compared by its `covers`, `is_past`, `rank`); a full records the token alone |
| list block | One file of the durable list | 128 entries; JSON; a full block never changes |
| range read | Reading R records after a list position | `ceil(R / 128) + 1` blocks, opened by name; no directory listing |
| part | One file of a copied table | One per scope value (`PartRule.scope_column`), in key order, marked so (`arrow_keys.KEY_ORDER_MARK`) |
| set, cut | A file set and one slice of it | `FileSetSpec(set_name, cut, tables)`; names are 1 to 4 segments of letters, digits, `-`, `_` |
| bundling | How a cut's files tier | `fan_out=10` files per bundle, `levels=1` (1 or 2), a new full once deltas reach `full_share=0.5` of the last full |
| cut lease | Who writes a cut's next file | `KVLease` on `file-set-cut.<set>.<cut>`; TTL 30 s, renewed every 10 s |
| set position | Where every cut of a set is at least | One NATS key, `file-set-position.<set segments>`, changed only by compare-and-set; bucket: memory storage, 3 replicas, no TTL |
| failed cut's record | A cut whose own build failed: the set moves on past it | One NATS key a failed cut, `file_set_failed.<set segments>.<cut>`, in the same bucket as the set position (`failed_cuts.FailedCut`: version, code, pin, when, error). The set position's value also names the cut (field `#failed`) until its full lands. Deleting a record by hand is safe: the cut is built whole at its next pass |
| `absent` | Asked keys a keyed read did not find | Safe to treat as deleted: a held key is only ever in the part its rule names |
| `MisshapenTableError` | The copy's parts are not the shape the rule names | The keys are refused, never answered absent |
| `PartNotInKeyOrderError` | A part does not say it is in key order | The keys are refused; the part is never sorted on read |
| `KeysVerdict.UNKNOWN` | A table's moved keys cannot be named for a range | The table is not advanced this pass; `MovedTable.reason` gives the reason (`UnknownReason`), `MovedTable.why` the text for a log |
| waits | Reasons that pass on their own (`WaitReason`, `MovedTable.stopped_why`) | `record_missing`, `owed`, `log_restoring`, `list_not_started`, `unconfirmed`, `file_unread` |
| final reasons | Reasons the list can never give a range (`UnknownReason`) | `no_list`, `before_list`, `thinned`, `list_gap`, `list_behind_log`, `incarnation` |
| cannot-advance reasons | Why a table cannot advance (`CannotAdvance.reason`, `moved_rows.CannotAdvanceReason`) | Keys unknown: an `UnknownReason`. The copy refused the keyed read: a `KeyedRefusal` (`part_not_in_key_order`, `misshapen_table`, `unrecorded_rule`, `key_prefix`, `lookup`). A cleared prefix the key cannot say: `RowsReason.PREFIX_UNSAYABLE` |
| `Wrote` | What one cut's pass wrote | `written`, `nothing moved`, `a table cannot advance by its keys`, `the cut has no file` |
| `CannotAdvanceKind` | Which stage stopped a table | `keys unknown`, `the copy refused the keyed read`, `a cleared prefix the file-set key cannot say` |
| named-ask answers | The writer's reply when a lost file is requested (`DeltaRecreateRequester.named_file`), read once into `RecreateOutcome` (`MovedTable.answered`) | Ask again: `recreated`, `present`, `pending`, `superseded`, `no_writer`, `failed`, and `unrecognised` (a word this version does not know). Never rebuilt: `covered`, `record_not_in_log`, `keys_not_listed`, `no_bracket`, `recovering` |
| `FilelessResetError` | A whole-table reset whose record names no file | The writer's start fails; nothing is rebuilt from L3 |
| `DeltaListMismatchError` | The list disagrees with a reader's position | The read stops; it never guesses |

## Rules every consumer holds

- **Every read is by key.** A keyed read maps only the parts the asked keys name and binary-searches each one. A
  5-key change touches 5 keys in the parts they live in, never the table.
- **Work is caused by a data change, never by a reader.** A pass runs because commits landed. Readers fetch immutable
  files and do their own merging; nothing on this page runs per reader.
- **No CPU work in the serving process.** File I/O runs on a thread. Searches, merges and file writes run in worker
  processes (`SharedArrowPool`, `ProcessWorkers`). Rows cross the process boundary as Arrow in shared memory, never as
  pickled Python objects.
- **No fallback rebuilds or republishes a whole table.** When a table cannot advance by its keys, the answer is typed
  and nothing is written in its place.
- **No time-based rules.** Whether a record is lost, waiting or final comes from the list and the log's own answers.
  Age decides none of it.

## Publish files from your table

You declare each cut once: its tables, their schemas and keys, and how rows merge. Then you call one pass per data
change. The pass reads which keys moved since the set's position, reads each moved key's row from the copy, writes one
delta file per cut the change names, and advances the set's position by compare-and-set. Cuts the change does not name
are not read.

A cut's first file is a full, written once at the cold start:

```python
def cut_spec(region: str) -> FileSetSpec:
    """one region's cut: the table's columns, its key, the newest row per key."""
    return FileSetSpec(set_name=SET, cut=region, tables={TABLE: FileSetTable(schema=SCHEMA, key=KEY, kind="newest")})


SOURCE: Final = MovedSource(table=TABLE, key=KEY, scope_column="region")


async def publish_first(shop: Shop, rows: pa.Table) -> None:
    """the cold start: the copy takes every row, and each cut's first file is a full."""
    token = shop.log.commit(rows)
    await shop.copy.apply([ChangePage(ROWS, TABLE, rows)], whole={TABLE})
    for region in REGIONS:
        part = rows.filter(pc.equal(rows["region"], region))
        await shop.writer.write_full(cut_spec(region), 0, {TABLE: part}, data_time=AT, reached={TABLE: token})
```

After each data change, run one pass over the whole set. Hold a lease on the copy's version while it runs. In a pod,
`reader` is the epoch log reader (`threetears.epoch.generation.EpochGenerationReader`) and `asks` is
`DeltaRecreateRequester`. The pass
reads each table by the rule the version recorded for its parts (`shared_copy.recorded_rule`), never by
`CopyAt.rules`: a table the copy's backend re-rules is read by its old rule until its next change re-cuts it.
`CopyAt.rules` is the backend's rules of the moment (`SharedCopyBackend.rules`), read only for the column that places a
cleared locator value in its scope's cut.

```python
async def one_pass(shop: Shop, positions: KvBucketLike, leases: KvBucketLike) -> SetUpdate:
    """one pass over the whole set: what moved since the set's position, read once, written into the cuts it names."""
    version = shop.version()
    at = UpdatePass(
        pool=shop.reads,
        reader=shop.log,
        delta_root=shop.volume,
        list_workers=shop.files,
        asks=shop.asks,
        sources=(SOURCE,),
        copy=CopyAt(root=str(shop.store.root), version=version, rules=shop.copy.rules, schemas={TABLE: SCHEMA}),
        wanted={TABLE: shop.log.head()},
        data_time=AT,
    )
    lease = KVLease(None, bucket=leases, pod_id="pod-a", expire_entries=True)
    with shop.store.lease(version):
        return await update_set(
            positions,
            lease,
            shop.writer,
            at,
            [cut_spec(region) for region in REGIONS],
            concurrency=2,
            # the set's keys are the caller's: led by its lease's scope, the one its grant covers
            position_prefix=lease.stored_key(SET_POSITION_PREFIX),
            failed_prefix=lease.stored_key(FAILED_CUT_PREFIX),
        )
```

`position_prefix=` and `failed_prefix=` are required, and so is `prefix=` on every `failed_cuts` call: pass your
lease's stored form of `cut_updates.SET_POSITION_PREFIX` and `failed_cuts.FAILED_CUT_PREFIX`, as above. A pod's grant
on a shared bucket covers only its own scope, so a bare prefix is a key the pod is refused (each refused read waits out
the KV call's deadline).

The sample's change upserts two `east` orders, upserts one `west` order and deletes another `west` order. The pass
writes into those two cuts only:

```text
cuts named: ['east', 'west']; changes read once: 1 delta file(s)
  east: written, 2 row(s) in 1 file(s), 1 copy part(s) read, 0 L3 request(s)
  west: written, 2 row(s) in 1 file(s), 1 copy part(s) read, 0 L3 request(s)
east's live chain: ['full', 'd']
```

What it costs, as `test_cut_updates.py` asserts at 1,000,000 rows (5 keys moved in one scope of 51): one file of 5
rows; 10 rows read (5 key rows and 5 copy rows); 1 copy part mapped; 1 delta file read; 0 L3 requests; and written
bytes under 1/500 of the cut's whole file (726 times smaller when measured). With two processes on one cut, one
writes and the other reads nothing (`Outcome.HELD_ELSEWHERE`). `update_cuts` and `update_cut` run the same pass
over named cuts, without the set's position.

A cut whose pass raised is `Outcome.FAILED`, and its result says why: `CutUpdate.error` (the same as
`CutOutcome.error`) is the exception as raised. A `ValueError` from the writer means another process listed this
version or a later one first; a caller's own error from its choice or computed tables comes back as itself, fields and
all. `cut_claims.AdvanceNotListedError` means the listing, read again, does not reach what the pass answered.
`CutOutcome.failed_by` says where the failure came from: `FailedBy.CUT_WORK` (the cut's own build), `WRITER_REFUSAL`
or `CLAIM_READ`. Only the cut's own build is recorded as a failed cut (`threetears.core.collections.failed_cuts`): the
record is written under the cut's claim, the set's position moves on past the cut, and `CutUpdate.failed` carries the
record. Any other failure holds the set's position, as does a cut another process holds. The other cuts' writes stand.

A failed cut named again whose listing stands below the set's position is answered `Wrote.BEHIND`, nothing written:
write its full after the pass, as for `Wrote.RESET`, then call `failed_cuts.clear_failed` with where its listing now
stands (and the same `prefix=` as the pass's `failed_prefix=`). A cut is failed here when it has a record or the set's position names it (the position keeps the name until
the cut's full lands, so a record deleted by hand still gets the cut built whole). Compare `CutUpdate.failed.version`
and `.code` with yours first: at the same version and code the build failed already, so leave it. With no record
(`CutUpdate.failed` is None), write it whole. When a full you write after the pass fails, call `failed_cuts.record_failed` under its claim.
Pass `code=` (your build's identity) to `update_set`, so a new deploy tries a failed cut again.

To choose each cut's version yourself, pass `choices=` to `update_set`: an async function from the cut (`CutKey`) and
its live record to its `VersionChoice`, the same one `write_cut_update(choice=)` takes (its number, its time,
`whole_on_reset`, `computed`). The record is the cut's `live.json` as the pass read it under the cut's claim
(`FileSetWriter.live(with_times=True)`: `version`, `data_time`, `files`, `times`), so work out the version's time or
anything else from the cut's listing there, without reading it again; the pass numbers the version from the same
read. It is asked once for each cut the pass writes; a cut the changes do not name is never asked. A cut whose choice sets `whole_on_reset=True` and whose range resets a table is answered `Wrote.RESET`
with nothing written: write its full at `CutWrite.reached` after the pass. The set's position stays where the pass
read it until that full is listed.

A source whose rows every cut's data reads (a national table feeding each region's derived table) is declared
`MovedSource(..., every_cut=True)`. A change to it then names every cut but the shared one, whatever scope its rows
are held under. Each cut takes the table's own moved keys (`MovedTable.of_cut`: upserts and deletes alike, beside the
cut's own changes, each key once) and the copy's rows of them whatever their scope; its cleared prefixes go to the same
cuts. The set's read is the change's key rows and one cut row; nothing of the cuts is read to name them. Each named
cut is a new version like any other: with no choice it is the listing's next number; a number you choose must be past
the cut's listing, so a version made from your own scopes' epochs must count this source's epoch too. A shared source
cannot also be `every_cut` (`ValueError`).

The claims' lease must write its keys with a per-key TTL (`expire_entries=True`; `CutClaims` refuses one without it),
so a dead holder's key leaves NATS and a replica watching the set's claims hears it go.

A replica that skipped a cut hears when it lands, and when its claim ends without landing:

- Build the claims with the cut's landed notes: `CutClaims(lease, ..., landed=LandedCuts(lease))`
  (`threetears.core.collections.landed_cuts`). The holder raises the cut's note to its listed version before it lets
  the claim go; a claim that finds the cut current repairs a note behind it.
- Keep one `CutClaims` for the replica's passes and give each pass's advance per call
  (`advance_behind(behind, concurrency=, advance=)`), so the follow and the passes share it. A pass through
  `update_set`, `update_cuts` or `update_cut` takes those claims as `claims=` with `None` for the lease (and no
  `key_prefix=`: the claims carry theirs); given a lease, the pass builds claims of its own, which announce nothing and
  tell no follow of a skip.
- Run one `LandedFollow(claims, sets, held=, landed=, reclaim=).run()` as a task over the sets the replica holds:
  `sets` is one set's name, or the leading segments their names share (`"<category>/<set>"` for sets named
  `<category>/<set>/<report>`; `""` for every set). It keeps two watches however many sets, and each callback gets the
  full `CutKey`, whose `set_name` says which set. `held(cut)`
  answers the version the replica's index names; `landed(cut, version)` is called when a note is above it (read that
  one cut's listing there). When a skipped cut's claim ends (released, or expired under a dead holder) without landing
  what the skip wanted, `reclaim(cut)` is called once: record the cut and wake the next pass, which claims it through
  the same claims. It runs on the follow's task, so it must not block or do the work.
- The leases bucket's declarer turns on limit markers (`ensure_kv_bucket(name="leases",
  subject_delete_marker_ttl=...)`), so an expired claim is pushed to every watcher.

## Read a copy by key

`keyed_rows_job` runs in a `SharedArrowPool` worker over a leased version. You hand it the keys and it returns the
rows found and the keys absent. `keyed_prefix_rows_job` returns every row whose key starts with a given prefix (the
key's first k columns), such as one customer's orders. `keyed_reads_job` reads several tables in one job. It can
borrow keys already in shared memory from an earlier job's result, and it returns a refused table as that table's
answer while reading the others.

```python
    version = shop.version()
    asked = keys_of([("east", 7, 3), ("west", 2, 5), ("west", 2, 6)])
    with shop.store.lease(version):
        done = await shop.reads.run(
            keyed_rows_job,
            str(shop.store.root),
            version,
            RULE,
            None,
            read=False,
            tables={KEYED_READ_TABLES[0]: asked},
            result_bytes=1 << 20,
        )
    assert done.segment is not None
    try:
        found, absent = done.segment.tables[KEYED_READ_TABLES[1]], done.segment.tables[KEYED_READ_TABLES[2]]
        print(f"found: {found.to_pylist()}")
        print(f"absent (safe to treat as deleted): {absent.to_pylist()}")
        print(f"parts mapped: {done.value.parts_mapped} of {len(REGIONS)}; rows taken: {done.value.taken}")
    finally:
        done.segment.close()
```

```python
    customer = pa.table({"region": ["east"], "customer": pa.array([7], pa.int64())})
    with shop.store.lease(version):
        group = await shop.reads.run(
            keyed_prefix_rows_job,
            str(shop.store.root),
            version,
            RULE,
            ("order_id", "amount"),
            read=False,
            tables={KEYED_PREFIX_TABLES[0]: customer},
            result_bytes=1 << 20,
        )
```

```text
found: [{'region': 'east', 'customer': 7, 'order_id': 3, 'amount': 999}, {'region': 'west', 'customer': 2, 'order_id': 5, 'amount': 55}]
absent (safe to treat as deleted): [{'region': 'west', 'customer': 2, 'order_id': 6}]
parts mapped: 2 of 4; rows taken: 2
east customer 7: 21 orders, 2989 in all
```

What it costs, as `test_keyed_parts.py` and `test_keyed_prefix_reads.py` assert: only the asked keys' parts are
mapped, and each key costs about `log2` of its part's rows in compares per key column. The build plan measured 5 keys
at 1,000,000 rows as 3 parts and about 231 compares, where a hash of the whole table reads all 1,000,000 rows. For a
table keyed without its scope column, the part is found through its locator by binary search: 4,080 compares at most
for 5 keys over 51 parts (`keyed_parts` module docstring). A prefix read of 5 groups of 40 rows at 1,000,000 rows was
measured at 186 compares within one part and 6,236 across all 51 parts when the prefix does not name the scope.

`CopyQueries(store).lookup` answers the same question for a query worker. It reads by key from the key-ordered parts,
using the part rule recorded in the version it reads. A table with no part files and no recorded rule (a copy's first
version, published empty by the consumer) answers no rows. A table with part files and no recorded rule is refused
with a typed error.

## Follow delta files from any position

The epoch log keeps records for a limited time. The durable delta list keeps every record for as long as its delta
file exists, so a reader any distance behind reads the same way as one a second behind. Hold your place as
`(token, list position)`. If you hold only a token (a full's), find its list position once with
`delta_list_position`, then read ranges with `delta_file_ranges_at`. Read each named file's keys with
`read_delta_key_rows`, which decodes only the key columns, the scope column and the delete flag. Pass the range to
`delta_range_keys` to learn whether its keys are `known`, `unknown` or a `wait`.

```python
async def follow(shop: Shop, since: str) -> None:
    print("== follow delta files from any position")
    place = await delta_list_position(shop.log, shop.volume, TABLE, since, workers=shop.files)
    assert place.position is not None, place.reason
    (span,) = await delta_file_ranges_at(
        shop.log, shop.volume, {TABLE: (place.position, shop.log.head())}, workers=shop.files
    )
    print(f"from {since}: {len(span.span.records)} record(s), {span.blocks_read} list block(s) read")
    reads = {}
    for record in span.span.records:
        assert record.file is not None
        # a small file read in a thread; a range of many goes through moved_keys, which reads in a worker
        reads[record.file] = await asyncio.to_thread(
            read_delta_key_rows, shop.volume / record.file, state_column="region"
        )
        moved = reads[record.file].rows
        print(f"  {record.token}: {moved.num_rows} key(s) moved, {sum(moved[DELETED_COLUMN].to_pylist())} deleted")
    assert span.reached is not None
    print(f"keys: {delta_range_keys(span.span, reads).outcome}; next read starts after {position_text(span.reached)}")
```

```text
from log:1: 1 record(s), 1 list block(s) read
  log:2: 4 key(s) moved, 1 deleted
keys: known; next read starts after log:2@2
```

The file's delete flag is not authoritative: a rebuilt file carries L3's flags as of the rebuild. Decide upsert or
delete by reading the key from the copy, as the file-set pass does. To file keys under cuts in one worker job, use
`moved_keys` (`MovedKeys`, `MovedTable`, `CutRule`), which wraps these four calls. A range that stops at a wait
returns everything before the stop (`DeltaListRange.held`), so the next read continues from there and never opens the
same blocks again.

## Recovery

| What goes wrong | What 3tears does | What you get | What is not done |
|---|---|---|---|
| A delta file is missing or unreadable | The pass requests it by name (`FileAsk.named_file`); the writer rebuilds it from L3 by key under the same name | The range stops at that record (`waiting: {'file_unread': 1}`); the next pass reads the file and writes the cut | No L3 read by the reader; no table rebuild. An answer that it will never be rebuilt makes the table's keys unknown |
| A rebuilt file is marked partial, so its keys may be fewer than the commit's | Nothing more | The table's keys are unknown (`recreated_partial`) | The file is not used as complete |
| The list has a gap: the log dropped records before the fold recorded them | The fold records the span as a gap entry | The table's keys are unknown (`list_gap`); its cuts get no file; the set's position stays where it was | The gap is not filled or guessed, and nothing is republished. A later change to the table still cannot be published past it |
| The copy's part is the wrong shape for its rule, or not marked in key order | The read refuses the part. The copy repairs an unmarked part on its own (a one-part reorder) | `MisshapenTableError` or `PartNotInKeyOrderError`, raised as itself across the worker; in a pass, `CannotAdvanceKind.COPY_REFUSED` with nothing written; the next pass reads the same keys again | Keys are never answered absent, and nothing is sorted on read |
| A whole-table reset | A reset that names its file is applied as a clear of every row (the empty prefix) followed by its rows | Every cut but the shared one gets one file: the clear, then the rows | A reset that names no file is not rebuilt: the writer's start raises `FilelessResetError`, and a reader gets keys unknown (`reset`) |
| The list is not readable yet, the log is being restored, or a file is owed or unconfirmed | Nothing; these are waits | The range stops at the last listed position and the next pass continues from there | Not treated as unknown |

On a per-cut pass (`update_cut`, `update_cuts`), a table that cannot advance is listed in `CutWrite.cannot_advance`.
On a set pass (`update_set`), a table whose keys are unknown names no cut, so it shows up only as a count by reason
in `SetUpdate.read_costs.cannot_advance`, and the set's position stays where it was. Either way the count is in
`CutUpdateCosts.cannot_advance`, counted by the typed reason. Read the reason from `CannotAdvance.reason`; `why` is
text for a log, never parsed. The sample reads it this way:

```python
        for stuck in write.cannot_advance:
            print(f"  {stuck.table} cannot advance: {stuck.kind} ({stuck.reason}); nothing written in its place")
```

```python
    print("== recovery: a gap in the list")
    shop.log.lost_span()
    changed = orders([("south", 4, 2, 77)])
    shop.log.commit(changed)
    await shop.copy.apply([ChangePage(ROWS, TABLE, changed)])
    gapped = await one_pass(shop, positions, leases)
    print(f"cannot advance: {dict(gapped.read_costs.cannot_advance)}; cuts named: {list(gapped.named)}")
    print(f"the set's position held: {gapped.reached == gapped.start}")
```

```text
== recovery: a lost delta file
asked for: ['orders orders/w3.arrow at log:3']; waiting: {'file_unread': 1}; cuts named: []
cuts named: ['north']; changes read once: 1 delta file(s)
  north: written, 1 row(s) in 1 file(s), 1 copy part(s) read, 0 L3 request(s)
== recovery: a part the keyed read refuses
refused, never answered absent: MisshapenTableError for orders
cuts named: ['east']; changes read once: 1 delta file(s)
  east: written, 1 row(s) in 1 file(s), 1 copy part(s) read, 0 L3 request(s)
== recovery: a gap in the list
cannot advance: {'list_gap': 1}; cuts named: []
the set's position held: True
```

No automatic repair exists today for a table whose keys are unknown: its cuts stay where they are, and each pass counts
it. A lost set position is the one thing rebuilt automatically. It is re-derived from the cuts' own listings (one
`live.json` read per cut, no data file opened) and counted in `file_set_position_rederived_total`.

Every failure and repair above is a Prometheus counter, so a dashboard can show it. Alerting is set up in Grafana;
3tears adds no alert rules. Each counter is incremented where the outcome is decided, in the serving process. Labels
take values from fixed sets only, each set an enum's members. A value this version does not know is counted as
`unrecognised`, and logged where it is read.

| Counter | Labels | Counts |
|---|---|---|
| `file_set_cut_claims_total` | `outcome`: `advanced`, `current`, `unchanged`, `held_elsewhere`, `lost`, `failed` | Every claim of a cut. `lost`: the lease went mid-work. `failed`: the work raised, or listed something other than what it reported. A later pass tries the cut again |
| `file_set_cut_passes_total` | `wrote`: `written`, `nothing_moved`, `cannot_advance`, `no_file`, `reset`, `behind` | Every pass of a claimed cut, by what it wrote |
| `file_set_cut_failed_recorded_total` | none | Failed cuts recorded (created, or replaced for a newer version or another code). Minus `file_set_cut_failed_cleared_total`, summed over replicas, the cuts failed now; the difference skews across process restarts |
| `file_set_cut_failed_cleared_total` | none | Failed cuts' records deleted once the cut's build succeeded |
| `moved_keys_unknown_total` | `table`; `reason`: `no_list`, `before_list`, `thinned`, `list_gap`, `list_behind_log`, `incarnation`, `reset`, `no_file`, `file_unread`, `recreated_partial`, `unnamed_reach`, `unrecognised` | Tables whose moved keys are unknown, counted once per read (a set's one read, or a cut's own) |
| `moved_keys_waits_total` | `table`; `reason`: `unconfirmed`, `owed`, `file_unread`, `record_missing`, `log_restoring`, `list_not_started` | Tables whose range stopped short. The next pass continues from where it stopped |
| `moved_keys_file_asks_total` | `table`; `answer`: `recreated`, `present`, `pending`, `superseded`, `no_writer`, `failed`, `covered`, `record_not_in_log`, `keys_not_listed`, `no_bracket`, `recovering`, `unrecognised` | Unreadable delta files a pass requested by name, by the writer's answer |
| `moved_rows_cannot_advance_total` | `table`; `reason`: `part_not_in_key_order`, `misshapen_table`, `unrecorded_rule`, `key_prefix`, `lookup`, `unrecognised`, `prefix_unsayable` | Tables with known keys that still cannot advance: the copy refused the keyed read, or a cleared prefix cannot be said in the file-set key |
| `delta_file_recreated_partial_total` | `table`; `why`: `unbounded`, `past_log`, `owed_bracket` | Delta files the writer rebuilt marked partial. Each one is also a `recreated` in `delta_file_recreations_total` |
| `shared_copy_parts_reordered_total` | `when`: `apply`, `settle`, `merge` | Copy parts repaired into key order, one part at a time |
| `copy_lookup_failures_total` | `why`: `part_not_in_key_order`, `misshapen_table`, `unrecorded_rule`, `key_prefix`, `lookup`, `unrecognised` | Keyed lookups (`CopyQueries.lookup`) that raised in their worker |
| `threetears_owed_file_holds_total` | `table`; `event`: `placed`, `confirmed`, `confirmed_absent`, `released` | Owed-file cleanup holds placed, confirmed by their owner, or released when their table is dropped |

These sit beside the counters that already existed: `delta_file_recreations_total` (the writer's answers to
recreate requests), `delta_list_rounds_total` (the list writer's rounds, `gap` among them),
`delta_fold_fileless_resets_total`, and the copy follower's `copy_follower_delta_file_waits_total`,
`copy_follower_delta_file_recreate_requests_total` and `copy_follower_full_requests_total`.

## How this page is kept true

`packages/core/tests/unit/collections/test_orders_file_sets_sample.py` runs the sample. It checks that every Python
block on this page appears verbatim in the sample file, and that every line of every `text` block is a line the
sample printed. The cost figures quoted above come from the named tests' assertions and from the 3tears build plan's
measurements. The page restates none of them as a new promise.
