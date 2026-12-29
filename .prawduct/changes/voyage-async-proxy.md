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

Only an `http://` or `https://` proxy is handed to aiohttp, whose `proxy=` speaks no other kind: a `socks5://` one is
logged at WARNING (the API host and the proxy's scheme, never its URL) and the call connects directly, as every async
call did before. `ALL_PROXY` is not read for the same reason: it is usually SOCKS. requests honours both on the sync
path, so a host whose only proxy is SOCKS keeps the sync-works, async-fails split; that is the stated limit. A DEBUG
line names the API host and the proxy's host and port, never its credentials (review rev-20261224T152245Z-8ff0f630
observations).

Floors, read from each release's source: voyageai 0.4.1 has the `aiosession` variable and `get_default_base_url`;
aiohttp 3.11.0 has `ClientSession(proxy=)`, and 3.10.0 does not; langchain-voyageai 0.4.1 has the `base_url` field the
API URL is read from, and 0.3.0 does not, so the extra's floor moves from 0.3 to 0.4.1 (the lock already resolves
0.4.1). The `voyageai` extra declares voyageai and aiohttp, since the module imports them. The lock gains only those
requirement lines; it was edited by hand because the local uv (0.11.32) rewrites the lock's revision and option order,
and `uv lock --check` passes.

Tests serve a fake Voyage API and a recording HTTP proxy on loopback, point the factory's model at the API through
`base_url` and set the variables: through the proxy (both calls), `NO_PROXY` reaching the API directly, no proxy
connecting directly, a netrc entry for the API host, a caller's session, the variable reset after the call, a failed
call leaving no session and the next call working, a SOCKS proxy logged and bypassed, and the DEBUG line without
credentials. Two cases reach the real default hosts (`api.voyageai.com`, and `ai.mongodb.com` for an `al-` key)
through a loopback proxy that records the `CONNECT` target and refuses the tunnel, so nothing leaves the machine. An
autouse fixture counts one token per text in `voyageai.client.Client.tokenize`, since langchain-voyageai sizes batches
with a tokenizer it downloads from the Hugging Face hub, which the test pool (`HF_HUB_OFFLINE`) cannot reach: the
first suite record failed all seven loopback cases there (review R-1), and the test's import of the private module
failed `test_private_binding` (R-2), so the lookup is now tested only through the factory. Mutations, each watched
red: no proxy on the session fails 3, `trust_env=True` fails the netrc case, ignoring the caller's session fails 1,
no reset fails 1, the plain `VoyageAIEmbeddings` from the factory fails 3, a reset outside `finally` fails the failed-call
case, a SOCKS proxy handed to aiohttp fails its case, and the proxy's full netloc in the DEBUG line fails its case.

## Consumer note
Nothing to change. A deployment without a proxy connects as before.
