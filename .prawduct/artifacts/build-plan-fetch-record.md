---
artifact: build-plan
version: 1
scope: fetch-record
branch: feat/search-fetch-record
base: develop
working-branches: []
last_validated: 2026-12-11
depends_on:
  - artifact: api-contract
governed_by:
  - artifact: project-preferences
    dispositions:
      - "lockstep family versions; API growth ships in a MINOR → conforms: no version bump in this work (work PRs never bump; 0.97.0 is unreleased, latest tag v0.96.7)"
      - "leading underscores are a stability contract (no public API only for a test) → conforms: every new exported name has a production caller (extract, the Tavily adapter, agent-tools' PDF reader); the one method no production code reads yet, Decoding.declared, answers the issue's declared-or-detected question for consumers"
      - "a failure reaches the caller or is recorded (docs/exceptions.md) → conforms: no new broad handler; an inconsistent record raises at construction"
      - "test fakes declare parity → conforms: test_fetch_record's _Renderer declares parity-with HeavyFetcher; its _DyingWorkers, like the same-named double in test_extract_reads_the_web, is no Fake-named class"
      - "inner-loop verification on testament (owner 2026-11-22) → conforms: ./scripts/test.sh search / agent/tools"
partition: "single session, no delegates: one package's contract and its one in-family reader"
---

# Build plan: each fetch records what it received

## Goals

**Response taken:** Proceed, citing it. The requirement is pacepace/3tears#1469, which the owner wrote with a table of
facts, test vectors and the rules for revalidation, provider text and bytes never read. The owner asked for it built
as one PR into develop (relayed 2026-12-11).

**Product:** after Extract, a consumer holds, for every carrier whose response arrived, a typed record of what arrived
(fingerprints of the body, its length and completeness), how it was got, and what turned it into text (converter name,
version and settings; the charset and how it was chosen; how much of the carrier the text covers). Nothing in it names
any consumer or its wire format (#1469 principle 1).

**Out of scope (per the issue):** the bytes themselves; a text-to-byte position map; OCR; calling a web archive; the
request's own headers.

**Decisions made mid-build:**
- **Where the record lives: both places, each answering a different question.** `ContentSlot.fetch` is the record of
  the carrier the slot's text came from: it travels with the text, so whoever keeps the text keeps its source, and a
  revalidation finds the record to carry forward there. `Candidate.fetches` is every carrier the latest Extract call
  received, in order: the page, then a frame or `citation_pdf_url` it followed. A carrier that arrived but made no
  text (a refused PDF, a thin page whose frame was not read, a 404's body) has no slot, so its record can only live on
  the candidate. A record is in `fetches` and also `content.fetch` exactly when its text is the content.
- **An attempt with no response leaves no record.** A timeout, a refusal before the body (the content-type gate, a
  declared length past the cap), robots: no status, no URL that answered, no bytes. The facets keep saying why, as
  today. "A carrier received" (#1469's Done-when) is read as "a response arrived".
- **One typed acquisition field, with the issue's four values** (`served`, `rendered`, `provider-supplied`,
  `revalidated`). A revalidation carries forward the reused record's body facts, fetched-at time and converter, and
  adds `revalidated_at`. It also keeps how the reused bytes were got (`reused_acquisition`), because a fingerprint of a
  rendered DOM never matches an archive and "revalidated" alone would hide that. With no prior record (a caller who
  sent only its validators, as agent-tools' `web_fetch` does), the carried-forward facts are absent, not invented.
- **Body completeness comes from the transport** (`TransportResponse.body_complete`, default True): the fetch
  contracts refuse an overrun rather than cutting it, so every conformant body today is whole, and a transport or
  renderer that cuts says so there, where it happens. Text from an incomplete body is never recorded as whole.
- **Converter names are what can be run again**: 3tears' own steps by qualified name and the version of the package
  holding them (`threetears.search.page_read.page_written`, `threetears.agent.tools.document.parse_document`), a
  library by its distribution (`trafilatura`), a provider by its id (`tavily`). Settings are the options passed, read
  from the same constant the call uses, so they cannot drift. A provider states no version; `version` is None only
  there, which the record refuses for anything else.
- **`CarrierReader` takes a required `converter`**, and `CarrierText` a required `whole` plus optional page counts:
  only the reader knows whether it read all of its carrier, and a default of "whole" would let a reader that stops at
  page 50 claim otherwise. This changes the seam hosts implement; the CHANGELOG says so.
- **A held text is revalidated at the carrier it came from.** Text a thin page's frame or `citation_pdf_url`
  supplied carries that carrier's validators, so the conditional request goes to that URL (robots asked for it),
  and the 304's record keeps the link to the page. Sent to the page, a 304 would have pinned the frame's fingerprints
  to the page's URL. A changed carrier read again there is not followed further.
- **Two states the record refuses beyond the acquisition's own**: text coverage marked whole from a body marked cut,
  and a decoding with no converter.
- **trafilatura's first read is paid before any test runs** (root `conftest.py`, `pytest_collection_finish`), in a
  process that imported it: 0.269 s of CPU on the first page, 0.002 s after a small warm-up page (devcontainer,
  2026-12-11). On this host's bind-mounted venv it held a test's loop 1.07 s, past the stall guard's limit, for
  whichever test read a page first.
- **Field names say which bytes they are over** (`body_sha256`, `body_length`, `body_complete` over the decoded body;
  `received_sha1_base32`, `received_length`, `content_encoding` over the bytes as received): the coming evals line adds
  a SHA-256 over extracted TEXT, and a host must never join the two (coordinator, 2026-12-11).
- **The archive key is the SHA-1 of the bytes as received, not as decoded** (coordinator, 2026-12-11, from a test of
  28 CDX captures: the 14 received gzip-encoded are indexed by the SHA-1 of the compressed bytes; WARC 1.1 §5.9). The
  field was renamed from `body_sha1_base32` rather than redefined, since the module promised both digests covered the
  same bytes; the PR was unmerged and unconsumed. The received facts are optional at the seam: a transport that cannot
  see the wire states None, and the record carries no archive key rather than a false one; rendered pages and provider
  text have none. `StandaloneTransport` reads `aiter_raw()` (public httpx API) and decodes gzip and deflate with zlib,
  asking for only those: `br` and `zstd` would need a dependency the package does not declare, so one sent unasked is
  recorded as received, with why. Its cap counts both the received and the decoded bytes. A body that will not decode
  is recorded as its received facts and a reason, with no body facts: the one served record without them.

**Level:** Medium: a contract addition in one package, a seam change one in-family host implements.

## Build Chunks

### Chunk 01: The fetch record, filled on every path through Extract

- **Description:** a `FetchRecord` contract (search/contracts/fetch_record.py) with `Converter`, `Decoding`,
  `TextCoverage`; `ContentSlot.fetch`, `Candidate.fetches`, `TransportResponse.body_complete`; Extract builds a record
  for every response it receives; page_read reports how it chose the charset; the Tavily adapter records its text;
  `CarrierReader`/`CarrierText` carry converter and coverage; agent-tools' PDF reader declares them.
- **Depends on:** none
- **Deliverables:** the contract types, exported; Extract, page_read, Tavily and web_fetch filling them; CHANGELOG
  Unreleased entry naming the seam change; search-spec note.
- **Tests:** the four test vectors (the gzip one served gzip-encoded through `StandaloneTransport` and a local
  server, the example.com body committed as a fixture); one test per path: web page, text as written, a
  `CarrierReader`, a followed frame and a followed `citation_pdf_url`, a rendered fetch, provider-supplied text, a
  revalidation with and without a prior record, a carrier received but not read (non-2xx, over the page cap, reader
  refusal, no readable text); the record's invariants refuse bad states.
- **Acceptance criteria:** every path through Extract that receives a response leaves a record with the facts #1469
  lists; the vectors pass; existing facets unchanged; `CarrierReader` cannot be built without a converter.
- **Type:** cumulative-final
- **Done when:**
  1. Acceptance criteria met and tests pass
  2. Committed, then `/prawduct:critic` run and blocking findings resolved
