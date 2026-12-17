# Runbook: the number service's operator steps

Every operator step on the number service (`services/numbers`) is one script under `scripts/numbers/`. Each script
runs dry unless given `--apply`: it prints what it will change, the check that it worked and the way back, and
changes nothing. Run it dry, read it, then run it again with `--apply`.

## Facts every step uses

| What | Value |
|---|---|
| Copy to talk to | `--url http://<copy>:<port>` or `NUMBERS_URL`. Any healthy copy, unless the step says otherwise. |
| Operator token | `--operator-token-ref env://NAME` or `file:///path`, or `NUMBERS_OPERATOR_TOKEN_REF`. Never the token itself. The script sends it in a header it feeds to curl on stdin, so it never shows in a process list, and nothing prints it. |
| Caller token | Only the loaders and readers hold it. It cannot open any `/admin` door, and the operator token cannot make a log call. |
| Tools | bash, curl and jq. `snapshot.sh` and `restore.sh` also need the service binary (`--numbers-bin`, default `numbers` on the PATH). |
| Where the scripts run | An operator's machine, not the service's image: the image holds only the service, with no shell. Build the binary for `--numbers-bin` with `go build -o numbers ./cmd/numbers` in `services/numbers` at the release's tag. `restore.sh`, and `replace-member.sh --data-dir`, run where that copy's disk is mounted. |
| Status | `GET /admin/status` (operator token): members, leader, alarms, whether this copy serves and why not, and whether a restore waits for its floors. |
| Readiness | `/readyz` answers 200 only when the copy serves. Otherwise its body says why: waiting for its peer comparison, a copy's data differs, a CORRUPT alarm, or a restore waiting for its floors. |
| Metrics | `numbers_serving` (1 when the copy serves), `numbers_alarm{type}`, `numbers_append_total{result}`. Alerting on them is set up in Grafana, not here. |

## Which step, when

| You see | Do |
|---|---|
| `numbers_alarm{type="CORRUPT"} 1`, or `/readyz` says a copy's data differs | Step 6, then step 7 |
| A copy refuses to start: "the initial corruption check found this copy's data differs" | Step 6, then step 7 |
| A copy refuses to start: "the cluster state is existing but the data dir holds no data" | Step 6 (its disk was lost) |
| `numbers_alarm{type="NOSPACE"} 1`, or the store is near its quota | Step 1, then step 7 |
| All three disks lost or damaged | Step 4 on each copy, start all three, then step 5 |
| Before a risky change, or on the backup schedule | Step 3 |

## 1. Prune a log

```bash
scripts/numbers/prune.sh --log <log> --through <N> --url <copy> --operator-token-ref <ref> [--apply]
```

- **Changes:** deletes the log's entries from the first unpruned one through N. Only prune what every reader has
  applied: no higher than the smaller of L3's applied number for the log and the volume list's durable number.
- **Check:** the answer's `pruned_through` is N. Reads after that start past N and answer `pruned_through: N`.
- **Way back:** none in the service. The entries' files stay on the volume, and a reader behind N catches up from
  there.

## 2. Set one log's floor

```bash
scripts/numbers/set-floor.sh --log <log> --at-least <F> --url <copy> --operator-token-ref <ref> [--apply]
```

- **Changes:** raises the log's head to F, so the next append is F+1. A head never goes back; a floor at or below
  the head changes nothing. A writer holding the pass gets `head_moved` and re-reads.
- **Check:** the answer's head is F.
- **Way back:** none: a head never goes back. A floor set too high only skips numbers.

## 3. Save a snapshot

```bash
scripts/numbers/snapshot.sh --out <file> --numbers-bin <path> --url <copy> --operator-token-ref <ref> [--apply]
```

- **Changes:** writes the whole store, in etcd's own snapshot format with its checksum, to the file. The service
  does not change.
- **Check:** the script reads the file back with `numbers snapshot-status` (revision, key count, hash) before it
  moves it into place. A file that does not read back is removed and the script fails.
- **Way back:** delete the file.

## 4. Restore a copy from a snapshot (offline, on each copy's host)

```bash
scripts/numbers/restore.sh --snapshot <file> --data-dir <dir> --name <copy> \
  --peer-advertise https://<host>:<port> --initial-cluster <name>=https://<host>:<port>,... \
  --numbers-bin <path> [--bump 1000000000] [--apply]
```

Stop the copy first. Run it for all three copies with the same snapshot and the same bump.

- **Changes:** moves the old data directory aside (kept, never deleted) and makes a new one from the snapshot. Every
  revision is bumped by at least 1,000,000,000 and marked compacted, so no writer's pass from before can match
  again. The new directory holds a `numbers-restored` marker with the restore id.
- **Check:** start all three copies. `/readyz` answers 503 "restored from a snapshot: appends are refused until
  scripts/numbers/restore-floor.sh sets every log's floor", and every append answers `floor_not_set`. Reads work.
- **Way back:** with the copy stopped, move the new directory away and the old one back.

## 5. Set every log's floor after a restore

```bash
scripts/numbers/restore-floor.sh --floor <log>=<highest seen> [--floor ...] [--margin 1000] \
  --url <copy> --operator-token-ref <ref> [--apply]
```

For each log, "highest seen" is the larger of L3's applied number for that log and the highest N in the volume's file
names for it. Name every log that has ever been written: a log left out could hand out a number twice.

- **Changes:** sets each log's head to at least its highest seen plus the margin, then lets appends in on every copy.
- **Check:** `/admin/status` says `floor_needed: false` and `/readyz` answers 200 on every copy.
- **Way back:** none needed: a floor only skips numbers, and nothing was appended before this step.

## 6. Replace a damaged copy

```bash
scripts/numbers/replace-member.sh --copy <name> --url <a HEALTHY copy> [--data-dir <its data dir>] \
  --operator-token-ref <ref> [--apply]
```

Stop the damaged copy first. Give `--data-dir` when the script runs where that copy's disk is mounted. Without it,
do the same by hand on that host: move the data directory aside and create it empty, with an empty file named
`numbers-replacing` in it.

- **Changes:** removes the copy from the cluster and adds it back at the same peer address under a new identity.
  Moves its data directory aside (kept for inspection) and leaves an empty one with the replace marker. Then start
  the copy with `-cluster-state existing`: it copies the store from its peers.
- **Check:** `/admin/status` lists the copy by name again. Step 7 then compares every copy and clears the alarm.
- **Way back:** the old identity cannot come back once removed. To undo, run this step again.

## 7. List and clear alarms

```bash
scripts/numbers/alarms.sh --url <copy> --operator-token-ref <ref>                              # list
scripts/numbers/alarms.sh --clear [--wait 120] --url <copy> --operator-token-ref <ref> [--apply]  # clear
```

A CORRUPT alarm stops every read and append on every copy until it is cleared: late, not wrong.

- **Changes:** disarms every alarm, but only once this copy's data compares equal with every peer. It keeps trying
  for `--wait` seconds while a replaced copy catches up, and refuses if a copy still differs.
- **Check:** the alarm list is empty and `/readyz` answers 200 on every copy.
- **Way back:** none needed: etcd's periodic check raises CORRUPT again if any copy still differs.

## Why a copy may refuse log calls after it starts

A copy accepts no read or append until it has compared its data with at least one peer and found it equal, since
this process started. etcd's own check at start compares nothing when no peer can answer it, which is what happens
when all three copies start at once. While it waits, `/readyz` says "waiting to compare this copy's data with a
peer". If a copy's data differs, the copy that finds it raises the CORRUPT alarm and every copy closes: replace the
damaged copy (step 6), then clear the alarm (step 7).
