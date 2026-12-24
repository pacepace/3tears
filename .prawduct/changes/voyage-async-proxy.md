---
schema: 1
type: fix
scope: voyage-async-proxy
date: 2026-12-24
title: A VoyageAI embedding's async calls go through the proxy the environment names
---
Raised by scriob: behind the aidc sandbox's mandatory egress proxy every `aembed_query` raised
`APIConnectionError: Error communicating with Voyage`, while the same key through urllib, which reads the proxy, got
200. voyageai's `AioHTTPSession.__aenter__` (`api_resources/api_requestor.py`) takes the `voyageai.aiosession` context
variable if one is set and otherwise opens a bare `aiohttp.ClientSession()`, which has no `trust_env` and so reads no
proxy variable. The request passes `proxy=None` unless the process-wide `voyageai.proxy` is set.

The factory now returns `EnvProxiedVoyageAIEmbeddings` (private, `models.providers._voyageai_proxy`), a
`VoyageAIEmbeddings` whose `aembed_documents` and `aembed_query` run with a session of their own in
`voyageai.aiosession`: `aiohttp.ClientSession(proxy=...)`, its proxy the stdlib's reading of the environment for the
API URL (`getproxies` for the scheme, `proxy_bypass` for `NO_PROXY`, the reading `requests` shares), looked up off the
loop. The API URL is the configured `base_url`, else voyageai's default for the key (`get_default_base_url`: a
MongoDB key goes to another host). The session lives for the call and is closed after it, as voyageai's own
per-request session is, and the context variable is reset. A session the caller set is used as is.

Not `trust_env=True`: it also reads `~/.netrc` for the API host, and aiohttp refuses netrc credentials beside the
Authorization header voyageai sends (`Cannot combine AUTHORIZATION header with AUTH argument`). Not the process-wide
`voyageai.proxy`: it would ignore `NO_PROXY` and change every caller in the process.

Floors, read from each release's source: voyageai 0.4.1 has the `aiosession` variable and `get_default_base_url`;
aiohttp 3.11.0 has `ClientSession(proxy=)`, and 3.10.0 does not. The `voyageai` extra declares both, since the module
imports them. The lock gains only those requirement lines.

Tests serve a fake Voyage API and a recording HTTP proxy on loopback, point the factory's model at the API through
`base_url` and set the variables: through the proxy (both calls), `NO_PROXY` reaching the API directly, no proxy
connecting directly, a netrc entry for the API host, a caller's session, the variable reset after the call, and the
proxy lookup over https URLs. Mutations, each watched red: no proxy on the session fails 3, `trust_env=True` fails the
netrc case, ignoring the caller's session fails 1, no reset fails 1, the plain `VoyageAIEmbeddings` from the factory
fails 3, and skipping `NO_PROXY` fails 2.

## Consumer note
Nothing to change. A deployment without a proxy connects as before.
