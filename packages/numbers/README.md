# 3tears-numbers

The async client for the number service (`services/numbers` in this repository). The service gives out the number
and order of each change, one log per name. An entry points to a file; it never holds data.

Client only. It depends on httpx, 3tears-observe and 3tears-interfaces, and nothing else of the platform.

## Use

```python
from threetears.numbers import EntryContent, HeadMovedError, NumbersClient

async with NumbersClient(
    ["http://numbers-0.numbers:8080", "http://numbers-1.numbers:8080", "http://numbers-2.numbers:8080"],
    caller_token_ref="env://NUMBERS_CALLER_TOKEN",
) as numbers:
    writer = await numbers.claim("enr_2026", writer_id="loader-1", ttl_seconds=15)
    commit = await numbers.append(
        "enr_2026",
        expect_head=writer.head,
        token=writer.token,
        request_id="load-0192f3",
        entry=EntryContent(tables=("results",), file="enr_2026/results/n1-w7-0192f3", sha256="0" * 64),
    )
    page = await numbers.read("enr_2026", after=0, limit=1000, wait_seconds=30)
    await numbers.release("enr_2026", writer.token)
```

| Call | Answers | Named errors |
|---|---|---|
| `claim(log, writer_id, ttl_seconds)` | `WriterPass` (token, head) | `WriterHeldError`, `OutcomeUnknownError` |
| `renew(log, token)` | nothing | `NotWriterError`, `OutcomeUnknownError` |
| `release(log, token)` | nothing | `NotWriterError`, `OutcomeUnknownError` |
| `append(log, expect_head, token, request_id, entry)` | `Committed` (number, head, revision, read_back) | `HeadMovedError`, `NotWriterError`, `FloorNotSetError`, `EntryTooLargeError`, `AppendOutcomeUnknownError` |
| `read(log, after, limit, wait_seconds)` | `ReadPage` (entries, head, pruned_through) | |

Every call may also raise `NumbersUnavailableError` (no copy took it; `NotReadyError` when every copy answered
`not_ready`), `UnauthorizedError`, `BadRequestError` or `UnexpectedAnswerError`. Each error is a `NumbersError`
and crosses a process boundary as itself.

## The repeat rule

A timeout, a dropped connection or a 503 on an append means the outcome is **unknown**, never that it failed. The
client sends the same request (same request id, expected head and token) again to the next copy, with a growing
pause, a bounded number of times; the service answers a repeat of a committed append `committed` again. If that does
not settle it, the client reads entry `expect_head + 1` back and compares its request id and token. It answers
committed (`Committed.read_back` is true) or not committed (`HeadMovedError`, `NotWriterError`) only when it knows;
otherwise it raises `AppendOutcomeUnknownError`, and sending the same append again is safe. It never repeats an
append under a new request id.

`head_moved` and `not_writer` are never repeated: the writer stops and re-plans. A read, a renew and a release are
repeated after an unknown answer; a claim is not, since the first may have taken the pass. Any call moves to the next
copy when a connection fails or a copy is not ready.

## The caller token

Given by reference, `env://NAME` or `file:///path`, the same two forms the service takes, and read at each attempt.
It is never logged and never in an error or a `repr`. A reference of another shape is refused without being shown,
in case it is the token itself.

## The entry limit

The service refuses an entry over 4 KiB once stored. The client writes the entry exactly as the service stores it
and refuses it before sending. Only the time is stamped by the service, so the client counts it at its longest and may
refuse up to 10 bytes earlier than the service would, never later.

## Tests

```bash
./scripts/test.sh numbers                     # the unit tests, against a fake HTTP transport
```

The test against the real service builds the `numbers` binary from `services/numbers` (Go is needed; the testament
pool's image has none), starts one copy on loopback with its tokens, and runs claim, append, read and a stale token
refused. It is not collected by the suites; run it on a machine with Go:

```bash
TESTAMENT=off TESTAMENT_OFF_REASON="builds the Go number service; the pool image has no Go" \
  ./scripts/test.sh numbers packages/numbers/tests/live/number_service_live.py
```
