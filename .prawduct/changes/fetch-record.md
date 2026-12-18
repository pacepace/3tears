---
schema: 1
type: feature
scope: fetch-record
date: 2026-12-11
title: Each fetch records what it received, and what made it text
closes: [pacepace/3tears#1469]
---

Extract leaves a typed `FetchRecord` for every carrier whose response it received (#1469): the decoded body's SHA-256,
length and completeness (its identity); the bytes as received, content coding kept, as a base32 SHA-1 (the web-archive
lookup key), their length and `Content-Encoding` codings, stated by a transport that sees the wire; when it arrived and
how it was got; and the converter, decoding and coverage of the text made from it. A body the transport could not
decode is recorded as what was received, with why. `ContentSlot.fetch` is the record of the slot's own text;
`Candidate.fetches` holds every carrier the latest read received, a followed frame or `citation_pdf_url` linked to its
page. A revalidation carries the reused fetch's facts forward; a provider's text names the provider and holds no body
facts. Build plan: `.prawduct/artifacts/build-plan-fetch-record.md`.

## Consumer note

`CarrierReader` requires a `converter` with a version, and `CarrierText` a keyword `whole`: a host that builds a reader
adds both. `page_article` and `page_written` answer one more value (where the charset came from).
