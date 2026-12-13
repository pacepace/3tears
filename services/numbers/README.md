# numbers: the number service

Gives out the number and order of each change. Each log has a name and its own sequence 1, 2, 3, and so on. An
entry points to a file. It never holds data.

Three copies run together. Each copy is one Go program with the whole etcd server (`go.etcd.io/etcd/server/v3/embed`,
upstream v3.7.4, pinned in `go.mod`) running inside it. etcd's own client port is never opened. The program
talks to etcd in-process. Only the peer port (between copies) and this service's HTTP port listen.

## API (HTTP and JSON)

Every `/v1` call needs the caller token and every `/admin` door the operator token, as `Authorization: Bearer
<token>`; anything else answers 401. Each token is given by reference, `-caller-token-ref` and
`-operator-token-ref`, as `env://NAME` or `file:///path`: never on the command line, never logged. The two must
differ and be at least 32 characters. The comparison is constant-time. `/healthz`, `/readyz` and `/metrics` need no
token.

| Call | Body | Answers |
|---|---|---|
| `POST /v1/claim` | `log`, `writer_id`, `ttl_seconds` (2-60) | 200 `claimed` with `token` and `head`; 409 `writer_held` |
| `POST /v1/renew` | `log`, `token` | 200 `renewed`; 409 `not_writer` |
| `POST /v1/release` | `log`, `token` | 200 `released`; 409 `not_writer` |
| `POST /v1/append` | `log`, `expect_head`, `token`, `request_id`, `tables`, `file`, `sha256`, `ranges` | 200 `committed` with `number` and `revision`; 409 `head_moved` or `not_writer` with `head` |
| `POST /v1/read` | `log`, `after`, `limit` (max 1000), `wait_seconds` (max 60) | 200 with the first `entries` after `after`, in order, `head` and `pruned_through` |
| `GET /healthz` | | 200 while the process runs |
| `GET /readyz` | | 200 when this copy serves (below), has a leader, can answer a linearizable read and no restore waits for its floors; otherwise 503 and why |
| `GET /metrics` | | Prometheus text: `numbers_*` and etcd's own metrics |

- **One transaction per append.** The head must still equal `expect_head`, and the writer key's create revision
  must still equal `token`. If both hold, the service writes head N+1 and the entry in that one transaction.
- **The token fences a stale writer.** The token is the writer key's create revision. A new claim always gets a
  larger token, so an old one never matches again, even if the old writer thinks its lease is still good.
- **An append is safe to repeat.** If entry N+1 already holds the same `request_id` and token, a repeat answers
  `committed` again. A 503 `unknown` means the caller must repeat the same request or read the entry back. It
  must never assume the append failed.
- **A read steps over gaps.** A floor or a prune leaves numbers with no entry; a read returns the next entries
  there are, each with its number. `pruned_through` says how far a log was pruned: a reader behind it catches up
  from the files.
- **A copy serves only after one clean peer comparison.** After it starts, a copy answers every `/v1` call with 503
  `not_ready` until it has compared its store hash with at least one peer's, at its own revision, and found them
  equal (the same peer call and rule as etcd's initial check: `etcdserver.HashByRev` against the peer's
  `/members/hashkv`). etcd's own initial check compares nothing when no peer answers it, which is what happens when
  all three copies start at once. If a peer differs, the copy keeps refusing, `/readyz` names the peer, and the copy
  raises etcd's CORRUPT alarm as etcd's own periodic check would (naming the copy in the minority when that is
  clear). A CORRUPT alarm closes every copy: no reads, no appends, until the damaged copy is replaced. Late, not
  wrong. `numbers_serving` is 1 while a copy serves.
- **Keys.** `/n/<log>/head`, `/n/<log>/writer`, `/n/<log>/pruned` and `/n/<log>/log/<N, 20 digits>`; after a restore,
  `/numbers/floor_needed` and `/numbers/restores/<id>`.

## Operator doors (operator token only)

Each has a script under `scripts/numbers/` that runs dry unless given `--apply`; the steps are in
`docs/runbook-number-service.md`.

| Door | Body | Does | Script |
|---|---|---|---|
| `POST /admin/prune` | `log`, `through` | drops entries at or below `through` (never above the head) | `prune.sh` |
| `POST /admin/set_floor` | `log`, `at_least` | raises the head to `at_least`; never lowers it | `set-floor.sh` |
| `POST /admin/floor_done` | `{}` | lets appends in after a restore | `restore-floor.sh` |
| `GET /admin/snapshot` | | streams a snapshot of the whole store | `snapshot.sh` |
| `POST /admin/replace_member` | `name`, `peer_url` | removes the copy and adds it back under a new identity; safe to repeat | `replace-member.sh` |
| `GET /admin/status` | | members, leader, alarms, whether this copy serves and why not | `alarms.sh` |
| `POST /admin/clear_alarms` | `{}` | disarms every alarm, only once this copy compares equal with every peer | `alarms.sh --clear` |

Two steps run offline against files, with the service binary: `numbers restore` (etcd's own restore, every revision
bumped by at least 1,000,000,000 and marked compacted, leaving a marker so that appends answer `floor_not_set`
cluster-wide until `restore-floor.sh` sets every log's floor) and `numbers snapshot-status` (`restore.sh`,
`snapshot.sh`).

## What it refuses

- **Anything outside a log's own keys.** Any other key, prefix or etcd operation. Rewriting or deleting an entry.
  Appending without the head check and a valid token. Unknown JSON fields.
- **Bad names and big entries.** Log names that are not plain identifiers (`[A-Za-z_][A-Za-z0-9_]{0,63}`). Stored
  entries over 4 KiB.
- **At startup, each with a message that names the fix:**
  - unsafe no-fsync
  - a plain (non-https) peer address
  - a missing or unreadable peer certificate, key or CA
  - quota over 8 GiB
  - turning off the periodic corruption check
  - a failed initial corruption check, meaning this copy's data differs from its peers
    (`scripts/numbers/replace-member.sh`)
  - cluster state `existing` with an empty data directory and no replace in progress: a copy that lost its disk must
    not rejoin under its old identity (`scripts/numbers/replace-member.sh`)
  - a missing, unreadable or short caller or operator token, a token given as a value instead of a reference, or the
    same token for both
- **After a restore, appends until the floors are set.** The copies start and serve reads and the operator doors,
  but every append answers `floor_not_set` and `/readyz` names `scripts/numbers/restore-floor.sh`. The process
  cannot refuse to start here: the floor script needs it running.
- **The test-only setting outside loopback.** `-TEST-ONLY-plain-loopback-peers` lets tests run plain peers. It is
  refused unless every peer address is on loopback.

## What it does about running etcd inside a program

- **Corruption checks are on.** `InitialCorruptCheck` and `CompactHashCheck` are on, with a periodic check every 3 h.
  Auto-compaction runs every hour.
- **The process exits when etcd stops.** etcd may stop on its own, for example on a critical error or when this
  member is removed. A handler panic also exits the process.
- **Logs never block the server.** They go to stdout through a queue that drops lines rather than block.
  `numbers_log_lines_dropped_total` counts the dropped lines.
- **Every etcd call has a deadline.** The in-process client has no retry of its own: etcd's call options do nothing
  through it. So every call is bounded at 5 s, and the caller's repeat rule replaces retries.

## Tests

```
cd services/numbers
go vet ./...
go test ./...          # about 90 s; three copies on loopback inside the test process
go test -race ./...
```

The Go release is the `toolchain` line in `go.mod` (`go1.26.12`): etcd 3.7.4's Go minor (its own `go.mod` says
`go 1.26.0`, `toolchain go1.26.11`) at the newest patch. The tests that drive the operator scripts need bash, curl and
jq.

`TestDamagedDiskAlarmRefusalAndReplacementByScript` is the damaged-disk proof: one bit of one entry flipped in a
running copy's store file, the CORRUPT alarm, every copy refusing reads and appends, the damaged copy refused at its
next start, `replace-member.sh` and `alarms.sh --clear`, and every acknowledged number on every copy afterwards (run
it with `-v` to see each step). `TestDamagedCopyThatEtcdLetsInIsCaughtByThePeerComparison` shows a damaged copy that
etcd's initial check lets in, caught by the service's own comparison.

## CI, the image and the local check

**The local check.** `scripts/numbers/check.sh` runs exactly what CI runs; run it before you push. With no argument it
runs every part in a row (about 9 minutes on a laptop); `check.sh <part>` runs one.

| Part | Runs |
|---|---|
| `static` | the Go release is `go.mod`'s `toolchain` line and the Dockerfile's; `gofmt -l` lists nothing; `go mod tidy -diff`; `go mod verify`; `go vet`; `bash -n` and `shellcheck` on `scripts/numbers/*.sh`; the licence scan; `govulncheck` |
| `test` | `go test -count=1 ./...` |
| `race` | `go test -race -count=1 ./...` |
| `rig` | `go run ./rig`, the default 20 rounds and the damaged restart |
| `image` | `docker buildx bake threetears-numbers` for linux/amd64 and linux/arm64, with no output: it builds, nothing is pushed |

It sets `GOTOOLCHAIN` to the `toolchain` line, so a newer local Go downloads and runs that exact release. It needs go,
jq, curl, bash, shellcheck, and docker with buildx for `image`. `govulncheck` runs at a pinned version through
`go run`. `NUMBERS_VULNDB` points it at another copy of the Go vulnerability database (`file:///dir` with
`https://vuln.go.dev/vulndb.zip` unpacked in it); CI leaves it unset.

**The licence scan.** `scripts/numbers/licences.sh` builds the binary and reads, from `go version -m`, every module
compiled into it. Every licence file at each module's root must read as Apache-2.0, MIT, BSD-2-Clause, BSD-3-Clause
or ISC, or the scan fails. A copyleft text (GPL, LGPL, AGPL, MPL, EPL and the like), an unreadable licence or a
module with no licence file is refused. `licences.sh classify FILE...` shows what it reads in a file.

**CI.** `.github/workflows/numbers.yml` runs only when `services/numbers/**`, `scripts/numbers/**` or the workflow
itself changes, on pull requests into develop or main and on pushes to develop. It runs one job per part, side by
side, each `scripts/numbers/check.sh <part>`. Go comes from `actions/setup-go` reading the same `toolchain` line. The
job is not a required status, so its path filter cannot leave a pull request waiting.

**The image.** `services/numbers/Dockerfile` builds the binary with `CGO_ENABLED=0` (static) in a Go stage. The Go
stage runs on the build machine's platform and cross-compiles. The binary goes into
`gcr.io/distroless/static-debian13:nonroot`, run as uid 65532, with no shell and no other tools. Both bases are pinned
by tag and digest. The image is about 10 MB compressed; the binary is about 24 MB. `docker-bake.hcl`'s
`threetears-numbers` target builds it for linux/amd64 and linux/arm64, the same platforms as every image there. A 3tears
release publishes it to `ghcr.io/<owner>/threetears-numbers:<version>` and `:latest`. The job is `numbers-image` in
`.github/workflows/release.yml`, after `pypi-publish`, as the nodriver sidecar's image is published.

**The operator scripts run from an operator's machine, not from the image.** The image holds only the service. The
scripts need bash, curl and jq and reach a copy over HTTP. `snapshot.sh` and `restore.sh` also need the binary:
build it with `go build -o numbers ./cmd/numbers` at the release's tag. The steps that touch a copy's disk
(`restore.sh`, and `replace-member.sh --data-dir`) run where that disk is mounted; the deployment step sets that up.

## The kill-everything rig

`rig/` is a test program, not part of the service. It builds the real binary, runs three copies as separate
processes on loopback, each with its own data directory and peer TLS certificate, and appends from several writers
through the HTTP API while it breaks things at random. It is not a Go test: it runs for minutes and kills processes.

```
cd services/numbers
go run ./rig                       # 20 rounds and the damaged restart, about 3 to 4 minutes; prints its seed first
go run ./rig -seed 20261213        # replay a seed (the rig prints the full replay line)
go run ./rig -rounds 300           # a soak
```

| Flag | Default | Meaning |
|---|---|---|
| `-rounds` | 20 | fault rounds; one fault per round, then 1 to 3 s of steady load |
| `-seed` | from the clock | seed for the schedule of faults; always printed |
| `-rate` | 20 | appends per second on each log |
| `-writers` | 4 | writers; writer k appends to log k mod `-logs`, so the extra writers wait to take a pass over |
| `-logs` | 2 | logs |
| `-dir` | a new temporary directory | binary, certificates, data directories and each copy's log |
| `-keep` | off | keep the directory after a clean run; it is always kept after a failure |
| `-src` | `.` | the `services/numbers` directory to build from |

It exits 0 and prints `PASS` when every check held, or 1 and `FAIL` with the seed, the replay line and the kept
directory. Ctrl-C stops every copy before the rig exits.

**The faults, one per round, chosen from the seed:**

- **kill -9 a copy**, half the time the leader, for 0.5 to 3 s.
- **Kill a writer in the middle of an append.** Its request is cut 1 µs to 5 ms after it starts and the writer is
  gone without learning the answer. A new writer takes its place and must wait out the dead one's pass.
- **The stale writer.** Every writer on one log is paused, one of them holding the pass. Once that pass runs out
  the rig claims a newer one, checks its token is larger, appends one entry with it and gives it up. With every
  writer of the log paused, the log is quiet and its head stays put. Then the old pass is tried again: its next
  append as it would have sent it, the same append at the log's current head (so only the token check stands in
  the way), a renew and a release. The quiet log matters: while another writer keeps appending, the head check
  alone refuses the stale append and a missing token check goes unseen (the first version of the rig passed with
  the token check removed for exactly that reason).
- **Restart everything at once:** kill -9 all three copies, then start all three.
- **Restart the copies one by one,** each with kill -9 or a clean stop, each ready before the next.

**The repeat rule.** Every append that gets a 503 `unknown`, a timeout (the rig's client waits 2 s) or a cut
connection is sent again, with the same request id, expected head and token, to the next copy, until the answer is
`committed`, `head_moved` or `not_writer`. After any repeat that ends in a refusal, the rig reads the entry at that
number back and compares the request id: if it is there, the service refused a repeat of a committed request.

**The checks.** The rig records every request before it sends it and every definite answer. A checker reads each
log from a random running copy four times a second; the same checks run again on the whole log after the last full
restart.

| Check | Fails when |
|---|---|
| In order | entry k of a log does not say number k, or sits at a number other than the one its request asked for |
| Not lost | an acknowledged number holds another request; a read's head is below a number acknowledged before the read began; the head goes back; the head is past the last entry (a hole) |
| Not doubled | one request id appears at two numbers, or two requests are acknowledged at one number |
| Nothing made up | an entry holds a request the rig never sent, or with a file or sha256 that does not match it |
| Refusals hold | a request the service refused (`head_moved`, `not_writer`) appears in the log |
| Stale pass refused | any of the four stale calls answers anything but `not_writer`; along a log the tokens go down |
| Claims see the past | a claim answers a head below a number already acknowledged |
| No head moved under a pass | a writer holding a valid pass is told `head_moved` |
| Copies stay up | a copy exits without the rig stopping it (for example a startup refusal or a fatal stop) |
| No append before the peer comparison | in a full restart, a copy commits an append before the time it logged its clean peer comparison. Each copy gets a probe log and pass before the kill; from its start a prober appends to that copy alone until it commits |
| A damaged copy never serves | in the damaged restart (below), the damaged copy commits an append, a copy's `/readyz` never names the CORRUPT alarm, or the replacement by script fails |
| Progress | a log gains nothing for 60 s after a fault (late is allowed; stuck is not) |
| After a full restart | the rig stops the writers, kill -9s all three copies and starts them; each copy's whole log must be byte-identical to the others', pass every check above from the start, hold every acknowledged commit, and keep unchanged every entry the checker read during the run |

The appends of killed writers have no known answer. The final check accepts each one either committed once at its
own number or not at all, and reports how many of each.

A seed replays the same schedule of faults and waits. The timing between the processes still differs from run to
run, so a replay repeats the schedule, not the exact interleaving.

The copies run with the periodic corruption check every 15 s, so the stores' hashes are compared many times in a
run. Seen with the rig: when all three copies start at once, each one's initial corruption check cannot reach its
peers (they are in the same check), waits 7 s per peer, and passes without comparing anything. A full restart
therefore takes about 15 s. The service's own peer comparison closes that gap: no copy accepts an append until it
has compared its data with a peer, and the rig checks it at every full restart.

**The damaged restart, once per run** after the last round (outside the seeded schedule, so a seed still replays
the same rounds): one copy is killed and falls behind while the writers carry on, the other two are killed, one bit
of one stored entry is flipped on the first copy's disk, and it starts alone (etcd's start check finds no peer up),
then the other two (their checks cannot compare with a copy behind them). etcd lets all three in. The service's own
comparison then finds the difference and raises CORRUPT. The damaged copy must refuse every append a prober sends
it, and every copy's `/readyz` must name the alarm. The rig then runs `scripts/numbers/replace-member.sh --apply`,
starts the copy with `-cluster-state existing`, runs `scripts/numbers/alarms.sh --clear --apply`, and the writers
go on; the scripts' output is in `scripts.log` in the rig's directory.

The rig passes the copies a caller and an operator token, each written to a file it creates and given by
reference.

`rig/faults/no-peer-comparison.patch` removes the service's own peer comparison (the copy serves as soon as etcd is
ready, as before). With it applied, the rig fails at the damaged restart: `rig/faults/no-peer-comparison.out.txt`.

```
git apply rig/faults/no-peer-comparison.patch
go run ./rig -seed 9 -rounds 1
git apply -R rig/faults/no-peer-comparison.patch
```

**The rig fails when the service is wrong.** `rig/faults/no-token-check.patch` removes the token check from the
append transaction. With it applied, the rig fails at its first stale-writer round:
`rig/faults/no-token-check.out.txt` is that run. To see it again:

```
git apply rig/faults/no-token-check.patch
go run ./rig -seed 9 -rounds 5          # round 1 is a stale-writer round
git checkout -- store.go
```
