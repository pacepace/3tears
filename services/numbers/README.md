# numbers: the number service

Gives out the number and order of each change. Each log has a name and its own sequence 1, 2, 3, and so on. An
entry points to a file. It never holds data.

Three copies run together. Each copy is one Go program with the whole etcd server (`go.etcd.io/etcd/server/v3/embed`,
upstream v3.7.4, pinned in `go.mod`) running inside it. etcd's own client port is never opened. The program
talks to etcd in-process. Only the peer port (between copies) and this service's HTTP port listen.

## API (HTTP and JSON)

| Call | Body | Answers |
|---|---|---|
| `POST /v1/claim` | `log`, `writer_id`, `ttl_seconds` (2-60) | 200 `claimed` with `token` and `head`; 409 `writer_held` |
| `POST /v1/renew` | `log`, `token` | 200 `renewed`; 409 `not_writer` |
| `POST /v1/release` | `log`, `token` | 200 `released`; 409 `not_writer` |
| `POST /v1/append` | `log`, `expect_head`, `token`, `request_id`, `tables`, `file`, `sha256`, `ranges` | 200 `committed` with `number` and `revision`; 409 `head_moved` or `not_writer` with `head` |
| `POST /v1/read` | `log`, `after`, `limit` (max 1000), `wait_seconds` (max 60) | 200 with `entries` in order and `head` |
| `GET /healthz` | | 200 while the process runs |
| `GET /readyz` | | 200 when this copy has a leader and can answer a linearizable read |
| `GET /metrics` | | Prometheus text: `numbers_*` and etcd's own metrics |

- **One transaction per append.** The head must still equal `expect_head`, and the writer key's create revision
  must still equal `token`. If both hold, the service writes head N+1 and the entry in that one transaction.
- **The token fences a stale writer.** The token is the writer key's create revision. A new claim always gets a
  larger token, so an old one never matches again, even if the old writer thinks its lease is still good.
- **An append is safe to repeat.** If entry N+1 already holds the same `request_id` and token, a repeat answers
  `committed` again. A 503 `unknown` means the caller must repeat the same request or read the entry back. It
  must never assume the append failed.
- **Keys.** `/n/<log>/head`, `/n/<log>/writer` and `/n/<log>/log/<N, 20 digits>`.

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
    (`scripts/numbers/replace-member.sh`, to come with the operator doors)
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
go test ./...          # about 30 s; three copies on loopback inside the test process
go test -race ./...    # about 45 s
```

The Go version matches etcd 3.7.4's `go.mod` (`go 1.26.0`).
