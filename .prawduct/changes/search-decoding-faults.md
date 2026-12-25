---
schema: 1
type: fix
scope: search-decoding-faults
date: 2026-12-24
title: Search content decoding refuses only what it cannot decode, and its failures stay typed
closes: [pacepace/3tears#1623, pacepace/3tears#1624, pacepace/3tears#1625]
---
All three were found by code review; each case was reproduced first by a failing test (22 red before the fix).

**#1623.** `_robots_verdict` (`extract.py`) parsed the empty body `StandaloneTransport.fetch` answers for bytes it could
not decode as a robots file with no rules, so `can_fetch` allowed everything. After the status checks it now answers
`(False, "it could not be decoded: ...")`, and the host's `robots_unreadable` decides. Tested over a socket, for `br`
and a cut gzip body, under `deny` (the page is not requested) and `allow` (the page is read, the note says why).

**#1624.** `StandaloneTransport._read_capped` runs `received_body` in the host's pool; a dead worker's
`BrokenProcessPool` passed every handler (`_attempts`, `_robots_verdict` and the carrier read catch `SearchFailure`
and httpx errors only). It is now `TransportFailed` with remediation "try again", raised from that job, stamped like
every other failure, settled with no breaker verdict (the worker died, not the upstream) and logged at WARNING.
3tears-core's `ProcessWorkers` already replaces a broken pool at its next job (`process_workers.py`, `_answers`), so
the search package adds no recovery of its own. The tests use a real `ProcessWorkers` whose worker exits (`os._exit`)
on the first `received_body` job: the fetch fails typed and the next fetch on the same transport and pool decodes; in
one `extract()` call the robots file's worker dies and, under `allow`, the page's body is decoded and read by the
replaced pool.

**#1625.** (1) httpx 0.28.1's `_get_content_decoder` skips a token it has no decoder for and returns the body; its
`SUPPORTED_DECODERS` has no `x-gzip`, so it returned an `x-gzip` body still compressed. `_ContentDecoder` now refuses
only a coding in the IANA HTTP Content Coding Registry it cannot undo (`aes128gcm`, `br`, `compress`, `dcb`, `dcz`,
`exi`, `pack200-gzip`, `x-compress`, `zstd`), reads `x-gzip` as `gzip` (RFC 9110 §8.4.1.3), and reads past any other
token. The record's `content_encoding` keeps the header's tokens as sent. (2) zlib leaves bytes after a finished
stream in `unused_data`, and httpx's decoder drops them (it decodes only the first gzip member). `_next_member` now
starts another member only where the rest begins `1f 8b`; any other bytes end the body, for every later chunk too,
and a lone `1f` at a chunk's end waits for the next byte. Bytes after a deflate stream's end are still refused: that
is the contract `test_bytes_after_a_deflate_stream_s_end_are_recorded_as_received_with_why` holds, though httpx keeps
the page there too. (3) `_perform` raises "could not be decoded" only for a 2xx; a non-2xx `request` answer comes back
with its status, headers, an empty body and `content_undecodable`, so SearXNG's adapter raises `RateLimited` (with
`Retry-After`), `AuthFailed` or `TransportFailed(status=503)` as for any such answer. (4) `_unrecorded_why`
(`extract.py`) says why an undecodable carrier leaves no record: a rendered page (it never crossed the wire, so its
received facts are no record's), or a transport that stated no received facts. `_undecodable` and the non-2xx path both
read it, so a heavy fetcher's undecodable answer with received facts is a failed read, not a `ValidationError`.

Siblings checked: every reader of `content_undecodable` (`_robots_verdict`, the carrier read's non-2xx path,
`_undecodable`, `_digested`, `_Arrival.record`), and every caller of a worker job (`_read_capped`, and Extract's
`page_written`, `page_article`, `page_pointer` and `body_sha256` jobs, which already catch `BrokenProcessPool`).
`web_fetch` and the scrape page finder reach the transport only through `extract`, and `build_fetch_transport`
builds a `StandaloneTransport`, so the transport fix covers them. Streams read through httpx's own decoder
(`aiter_bytes`) and are unchanged.

Mutations, each watched red and restored: no refusal of a lacking coding (9 red), no `x-gzip` alias (1), every token
taken as a coding (4), stray bytes taken as a member (4), no hold of a lone `1f` (1), stray bytes not sticking for later
chunks (1), raising for every status (4), the dead worker not caught (3), robots ignoring `content_undecodable` (4), a
rendered answer treated as recordable (2).

## Consumer note
Nothing to change. A search adapter now sees an error status whose body did not decode as that status where it saw
`TransportFailed`.
