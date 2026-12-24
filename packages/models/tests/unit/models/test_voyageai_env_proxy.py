"""a VoyageAI embedding's async calls go through the proxy the environment names.

voyageai's async client opens a bare aiohttp session per request, which reads no proxy setting,
so behind a mandatory egress proxy every ``aembed_*`` failed while the sync path worked. Each
case here serves a fake Voyage API and a recording HTTP proxy on loopback, points the embedding
at the fake API through its public ``base_url`` and sets the proxy variables, then asserts which
server the request reached and that the vector came back.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
import pytest
import voyageai
from threetears.models import DEFAULT_EMBEDDING_MODEL
from threetears.models.providers._voyageai_proxy import env_proxy_for
from threetears.models.providers.voyageai import create_voyageai_embedding

#: every variable the stdlib, requests or aiohttp read for a proxy or its credentials; a host running these
#: tests may set any of them (a sandbox's egress proxy does), so each case starts from none
_PROXY_VARIABLES = (
    "http_proxy",
    "HTTP_PROXY",
    "https_proxy",
    "HTTPS_PROXY",
    "all_proxy",
    "ALL_PROXY",
    "no_proxy",
    "NO_PROXY",
    "NETRC",
    "REQUEST_METHOD",
)

_VECTOR = [0.5, 0.25]

#: how often a served server's ``serve_forever`` looks for a shutdown request (the stdlib default is half a second)
_SHUTDOWN_POLL_S = 0.01


@dataclass
class _Seen:
    """the requests one loopback server answered: each request line's target and its headers."""

    targets: list[str] = field(default_factory=list)
    headers: list[dict[str, str]] = field(default_factory=list)


@contextlib.contextmanager
def _embeddings_server() -> Iterator[tuple[str, _Seen]]:
    """serve a Voyage embeddings answer on a loopback port, recording every request it gets.

    The same server stands in for the Voyage API and for an HTTP proxy: a proxy is sent the
    absolute URL as the request target (``POST http://host:port/v1/embeddings``), the API only
    the path, so the recorded targets say which role each request reached it in.

    :return: the server's ``http://127.0.0.1:port`` and what it saw
    :rtype: Iterator[tuple[str, _Seen]]
    """
    seen = _Seen()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 -- the stdlib's dispatch name
            self.rfile.read(int(self.headers["content-length"]))
            seen.targets.append(self.path)
            seen.headers.append({name.lower(): value for name, value in self.headers.items()})
            body = json.dumps(
                {
                    "object": "list",
                    "data": [{"object": "embedding", "embedding": _VECTOR, "index": 0}],
                    "model": DEFAULT_EMBEDDING_MODEL,
                    "usage": {"total_tokens": 1},
                }
            ).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": _SHUTDOWN_POLL_S}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def no_proxy_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    """clear every proxy variable and point netrc at an empty file, so the host's own settings reach no case.

    :param monkeypatch: pytest's environment patcher
    :ptype monkeypatch: pytest.MonkeyPatch
    :param tmp_path: a directory for the empty netrc
    :ptype tmp_path: Path
    :return: the patcher, for the case to set its own variables
    :rtype: pytest.MonkeyPatch
    """
    for name in _PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    empty = tmp_path / "netrc"
    empty.write_text("")
    monkeypatch.setenv("NETRC", str(empty))
    return monkeypatch


async def _embed(api: str, call: str) -> list[float]:
    """one async embed through the factory's model, by ``aembed_query`` or ``aembed_documents``.

    :param api: the fake API's base URL
    :ptype api: str
    :param call: ``query`` or ``documents``
    :ptype call: str
    :return: the vector the API answered
    :rtype: list[float]
    """
    model = create_voyageai_embedding("pa-test-key", model_name=DEFAULT_EMBEDDING_MODEL, base_url=f"{api}/v1")
    if call == "query":
        return await model.aembed_query("a question")
    [vector] = await model.aembed_documents(["a document"])
    return vector


@pytest.mark.parametrize("call", ["query", "documents"])
async def test_an_async_embed_goes_through_the_proxy_the_environment_names(
    no_proxy_settings: pytest.MonkeyPatch, call: str
) -> None:
    with _embeddings_server() as (api, api_seen), _embeddings_server() as (proxy, proxy_seen):
        no_proxy_settings.setenv("HTTP_PROXY", proxy)

        vector = await _embed(api, call)

    assert vector == _VECTOR
    assert proxy_seen.targets == [f"{api}/v1/embeddings"], "the request did not go through the proxy"
    assert proxy_seen.headers[0]["authorization"] == "Bearer pa-test-key"
    assert api_seen.targets == [], "the request went around the proxy"


async def test_a_host_no_proxy_names_is_reached_directly(no_proxy_settings: pytest.MonkeyPatch) -> None:
    with _embeddings_server() as (api, api_seen), _embeddings_server() as (proxy, proxy_seen):
        no_proxy_settings.setenv("HTTP_PROXY", proxy)
        no_proxy_settings.setenv("NO_PROXY", "127.0.0.1")

        vector = await _embed(api, "query")

    assert vector == _VECTOR
    assert api_seen.targets == ["/v1/embeddings"]
    assert proxy_seen.targets == []


async def test_with_no_proxy_set_the_call_connects_directly(no_proxy_settings: pytest.MonkeyPatch) -> None:
    del no_proxy_settings
    with _embeddings_server() as (api, api_seen):
        vector = await _embed(api, "query")

    assert vector == _VECTOR
    assert api_seen.targets == ["/v1/embeddings"]


async def test_a_netrc_entry_for_the_api_host_does_not_break_the_call(
    no_proxy_settings: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # a session reading the environment wholesale (aiohttp's trust_env) also takes netrc credentials for
    # the API host, and aiohttp refuses those beside the Authorization header voyageai sends
    netrc = tmp_path / "netrc-with-entry"
    netrc.write_text("machine 127.0.0.1 login someone password secret\n")
    with _embeddings_server() as (api, api_seen), _embeddings_server() as (proxy, proxy_seen):
        no_proxy_settings.setenv("NETRC", str(netrc))
        no_proxy_settings.setenv("HTTP_PROXY", proxy)

        vector = await _embed(api, "query")

    assert vector == _VECTOR
    assert proxy_seen.headers[0]["authorization"] == "Bearer pa-test-key"
    assert api_seen.targets == []


async def test_a_session_the_caller_set_is_used_as_it_is(no_proxy_settings: pytest.MonkeyPatch) -> None:
    with _embeddings_server() as (api, api_seen), _embeddings_server() as (proxy, proxy_seen):
        no_proxy_settings.setenv("HTTP_PROXY", proxy)
        async with aiohttp.ClientSession() as callers:
            token = voyageai.aiosession.set(callers)
            try:
                vector = await _embed(api, "query")
                assert voyageai.aiosession.get() is callers
                assert not callers.closed, "the caller's session was closed under it"
            finally:
                voyageai.aiosession.reset(token)

    assert vector == _VECTOR
    assert api_seen.targets == ["/v1/embeddings"], "the caller's session, which names no proxy, was not used"
    assert proxy_seen.targets == []


async def test_the_call_leaves_no_session_behind(no_proxy_settings: pytest.MonkeyPatch) -> None:
    with _embeddings_server() as (api, _), _embeddings_server() as (proxy, _):
        no_proxy_settings.setenv("HTTP_PROXY", proxy)
        await _embed(api, "query")

    assert voyageai.aiosession.get() is None


@pytest.mark.parametrize(
    ("variables", "url", "expected"),
    [
        ({"HTTPS_PROXY": "http://proxy:3128"}, "https://api.voyageai.com/v1", "http://proxy:3128"),
        ({"https_proxy": "http://user:pw@proxy:3128"}, "https://ai.mongodb.com/v1", "http://user:pw@proxy:3128"),
        ({"HTTP_PROXY": "http://proxy:3128"}, "https://api.voyageai.com/v1", None),
        ({"HTTPS_PROXY": "http://proxy:3128", "NO_PROXY": "api.voyageai.com"}, "https://api.voyageai.com/v1", None),
        ({"HTTPS_PROXY": "http://proxy:3128", "NO_PROXY": ".voyageai.com"}, "https://api.voyageai.com/v1", None),
        (
            {"HTTPS_PROXY": "http://proxy:3128", "NO_PROXY": "other.example"},
            "https://api.voyageai.com/v1",
            "http://proxy:3128",
        ),
        ({}, "https://api.voyageai.com/v1", None),
    ],
)
def test_the_proxy_is_the_one_the_environment_names_for_the_url(
    no_proxy_settings: pytest.MonkeyPatch, variables: dict[str, str], url: str, expected: str | None
) -> None:
    for name, value in variables.items():
        no_proxy_settings.setenv(name, value)

    assert env_proxy_for(url) == expected
