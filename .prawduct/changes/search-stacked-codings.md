---
schema: 1
type: fix
scope: search-stacked-codings
date: 2026-12-25
title: A fetched body's cap bounds what each content coding hands the next, not only the decoded body
---
A response coded twice (`Content-Encoding: gzip, gzip`) could decode to a small page and still cost far more than the
read's cap allows: the bytes between the two codings were never counted, and zero padding or empty gzip members there
leave no output. `threetears.search.received.received_body` now counts every form of the body against the cap, and
refuses a response that names more than five codings.

## Consumer note
A fetch whose body passes `max_bytes` between two content codings is refused with `LocalCapExceeded`, as one that
passes it decoded already was. A response naming more than five content codings is recorded as undecodable, with why.
Nothing changes for a body with one coding or none.
