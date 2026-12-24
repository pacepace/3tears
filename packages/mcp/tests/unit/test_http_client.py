"""unit tests for :class:`threetears.mcp.http_client.PlatformHttpClient`.

every test runs against ``httpx.MockTransport`` so no real network is
involved. covers JWT login envelope, refresh-on-401, error mapping,
and the env-var convenience constructor.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest
from threetears.mcp.http_client import PlatformHttpClient, PlatformHttpError


# parity-exempt: httpx.AsyncBaseTransport stand-in for unit-testing the MCP http client; full transport surface includes connection-pool primitives the tests do not exercise
class _FakeTransport:
    """httpx.MockTransport-ish, with a recorded request log."""

    def __init__(self, responder: Callable[[httpx.Request], httpx.Response]) -> None:
        """capture responder callable shaped like httpx.MockTransport.

        :param responder: callable taking httpx.Request returning httpx.Response
        :ptype responder: Callable[[httpx.Request], httpx.Response]
        """
        self.requests: list[httpx.Request] = []
        self._responder = responder

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """record + dispatch."""
        self.requests.append(request)
        return self._responder(request)


def _build_client(transport: httpx.MockTransport) -> PlatformHttpClient:
    """build a client with the supplied mock transport injected."""
    return PlatformHttpClient(
        base_url="http://test.example",
        email="admin@example.org",
        password="hunter2",
        transport=transport,
    )


class TestLogin:
    """``POST login_path`` happy path + error mapping."""

    @pytest.mark.asyncio
    async def test_login_caches_token_from_default_field(self) -> None:
        """successful login captures access_token from the response."""

        def responder(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/v1/auth/login"
            body = json.loads(request.content)
            assert body == {"email": "admin@example.org", "password": "hunter2"}
            return httpx.Response(200, json={"access_token": "deadbeef"})

        transport = httpx.MockTransport(responder)
        client = _build_client(transport)
        try:
            token = await client.login()
            assert token == "deadbeef"
            assert client.token == "deadbeef"
        finally:
            await client.aclose()

    @pytest.mark.asyncio
    async def test_login_failure_raises_platform_http_error(self) -> None:
        """401 from login surfaces as PlatformHttpError with status."""

        def responder(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"detail": "bad creds"})

        transport = httpx.MockTransport(responder)
        client = _build_client(transport)
        try:
            with pytest.raises(PlatformHttpError) as exc_info:
                await client.login()
            assert exc_info.value.status_code == 401
            assert b"bad creds" in exc_info.value.body
        finally:
            await client.aclose()

    @pytest.mark.asyncio
    async def test_login_missing_token_field_raises(self) -> None:
        """200 response without access_token surfaces as PlatformHttpError."""

        def responder(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"refresh_token": "x"})

        transport = httpx.MockTransport(responder)
        client = _build_client(transport)
        try:
            with pytest.raises(PlatformHttpError, match="missing"):
                await client.login()
        finally:
            await client.aclose()

    @pytest.mark.parametrize(
        ("value", "why"),
        [
            (12345, "a number would be stored and then fail inside an Authorization header"),
            ({"jwt": "x"}, "a nested object stringifies into a header that is not a token"),
            ([], "an empty list is falsy but is not a missing field"),
            ("", "an empty string is present and useless"),
        ],
    )
    @pytest.mark.asyncio
    async def test_login_rejects_a_token_that_is_not_a_non_empty_string(self, value: object, why: str) -> None:
        """A 200 whose token field is present but not a usable string must be rejected here.

        The field is decoded JSON, so it is whatever the server chose to put there. The
        original check was a bare truthiness test, which accepts a number or a nested object
        and caches it as the bearer token -- the failure then surfaces much later, inside an
        Authorization header, with nothing pointing back at the login response that caused it.

        The pre-existing missing-field test could not catch this: it asserted on the substring
        "missing", which the absent-key path produced anyway, so the type check was never
        exercised by anything.
        """

        def responder(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"access_token": value})

        transport = httpx.MockTransport(responder)
        client = _build_client(transport)
        try:
            with pytest.raises(PlatformHttpError, match="not a string"):
                await client.login()
        finally:
            await client.aclose()
        assert client.token is None, f"rejected token was cached anyway: {why}"


class TestRequestWithRefreshOn401:
    """authenticated request flow + refresh-on-401 retry semantics."""

    @pytest.mark.asyncio
    async def test_first_request_logs_in_then_proceeds(self) -> None:
        """no token cached -> client logs in, then sends Authorization header."""
        login_calls = 0

        def responder(request: httpx.Request) -> httpx.Response:
            nonlocal login_calls
            if request.url.path == "/api/v1/auth/login":
                login_calls += 1
                return httpx.Response(200, json={"access_token": "tok"})
            assert request.headers.get("Authorization") == "Bearer tok"
            return httpx.Response(200, json={"ok": True})

        transport = httpx.MockTransport(responder)
        client = _build_client(transport)
        try:
            response = await client.get("/api/v1/admin/conversations")
            assert response.status_code == 200
            assert login_calls == 1
        finally:
            await client.aclose()

    @pytest.mark.asyncio
    async def test_refresh_on_401_retries_once_with_new_token(self) -> None:
        """first request returns 401 -> client re-logins, retries with fresh token."""
        seen_tokens: list[str] = []
        login_count = 0

        def responder(request: httpx.Request) -> httpx.Response:
            nonlocal login_count
            if request.url.path == "/api/v1/auth/login":
                login_count += 1
                return httpx.Response(200, json={"access_token": f"tok-{login_count}"})
            seen_tokens.append(request.headers.get("Authorization", ""))
            # first call (with tok-1) returns 401; second (with tok-2) succeeds.
            if login_count == 1:
                return httpx.Response(401, json={"detail": "expired"})
            return httpx.Response(200, json={"ok": True})

        transport = httpx.MockTransport(responder)
        client = _build_client(transport)
        try:
            response = await client.get("/api/v1/admin/sessions")
            assert response.status_code == 200
            assert login_count == 2
            assert seen_tokens == ["Bearer tok-1", "Bearer tok-2"]
        finally:
            await client.aclose()

    @pytest.mark.asyncio
    async def test_persistent_401_after_refresh_raises(self) -> None:
        """second 401 after refresh -> PlatformHttpError(status=401)."""

        def responder(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/auth/login":
                return httpx.Response(200, json={"access_token": "x"})
            return httpx.Response(401, json={"detail": "deactivated"})

        transport = httpx.MockTransport(responder)
        client = _build_client(transport)
        try:
            with pytest.raises(PlatformHttpError) as exc_info:
                await client.get("/api/v1/me")
            assert exc_info.value.status_code == 401
            assert b"deactivated" in exc_info.value.body
        finally:
            await client.aclose()

    @pytest.mark.asyncio
    async def test_non_401_status_passed_through_unraised(self) -> None:
        """500 etc. is returned to the caller, NOT raised by .request."""

        def responder(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/auth/login":
                return httpx.Response(200, json={"access_token": "x"})
            return httpx.Response(500, text="boom")

        transport = httpx.MockTransport(responder)
        client = _build_client(transport)
        try:
            response = await client.get("/api/v1/admin/health")
            assert response.status_code == 500
        finally:
            await client.aclose()


class TestVerbHelpers:
    """get / post / patch / delete forward to .request with the right method."""

    @pytest.mark.asyncio
    async def test_post_sends_json_body(self) -> None:
        """post(path, json=...) puts the body on the wire."""

        def responder(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/auth/login":
                return httpx.Response(200, json={"access_token": "x"})
            assert request.method == "POST"
            assert json.loads(request.content) == {"key": "value"}
            return httpx.Response(200, json={"ok": True})

        transport = httpx.MockTransport(responder)
        client = _build_client(transport)
        try:
            response = await client.post("/api/v1/admin/things", json={"key": "value"})
            assert response.status_code == 200
        finally:
            await client.aclose()

    @pytest.mark.asyncio
    async def test_get_sends_query_params(self) -> None:
        """get(path, params=...) puts the params on the wire."""

        def responder(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/auth/login":
                return httpx.Response(200, json={"access_token": "x"})
            assert request.method == "GET"
            assert request.url.params.get("limit") == "10"
            return httpx.Response(200, json={"ok": True})

        transport = httpx.MockTransport(responder)
        client = _build_client(transport)
        try:
            response = await client.get("/api/v1/admin/conversations", params={"limit": 10})
            assert response.status_code == 200
        finally:
            await client.aclose()


class TestFromEnv:
    """env-var constructor reads conventional MCP_* vars."""

    @pytest.mark.asyncio
    async def test_from_env_picks_up_overrides(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """env-var values flow through to the client config.

        observed on the wire: the login POST goes to the overridden URL and
        carries the overridden credentials. ``from_env`` builds through
        ``cls(...)``, so a subclass that only adds a transport sees exactly
        the configuration ``from_env`` resolved.
        """
        monkeypatch.setenv("THREETEARS_MCP_E2E_URL", "http://override.example")
        monkeypatch.setenv("THREETEARS_MCP_ADMIN_EMAIL", "ops@example.org")
        monkeypatch.setenv("THREETEARS_MCP_ADMIN_PASSWORD", "topsecret")
        seen: list[httpx.Request] = []

        def responder(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"access_token": "tok"})

        class _MockTransportClient(PlatformHttpClient):
            """routes through a MockTransport; configuration untouched."""

            def __init__(self, *, base_url: str, email: str, password: str) -> None:
                super().__init__(
                    base_url=base_url,
                    email=email,
                    password=password,
                    transport=httpx.MockTransport(responder),
                )

        client = _MockTransportClient.from_env()
        try:
            await client.login()
            assert len(seen) == 1
            assert str(seen[0].url) == "http://override.example/api/v1/auth/login"
            assert json.loads(seen[0].content) == {"email": "ops@example.org", "password": "topsecret"}
        finally:
            await client.aclose()


class TestUpload:
    """multipart/form-data POST with refresh-on-401 semantics."""

    @pytest.mark.asyncio
    async def test_upload_sends_multipart_with_file(self) -> None:
        """upload(path, file_data=..., filename=..., content_type=...) puts a
        multipart body on the wire with the file under the named field."""
        captured: dict[str, object] = {}

        def responder(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/auth/login":
                return httpx.Response(200, json={"access_token": "x"})
            assert request.method == "POST"
            content_type = request.headers.get("content-type", "")
            assert content_type.startswith("multipart/form-data")
            captured["body"] = request.content
            captured["filename_marker"] = b'filename="readme.md"' in request.content
            captured["field_marker"] = b'name="file"' in request.content
            captured["bytes_marker"] = b"# Doc\n" in request.content
            return httpx.Response(
                200,
                json={"media_id": "019dff00-aaaa-bbbb-cccc-ddddeeeeffff"},
            )

        transport = httpx.MockTransport(responder)
        client = _build_client(transport)
        try:
            response = await client.upload(
                "/api/v1/media/upload",
                file_field="file",
                file_data=b"# Doc\nHello world",
                filename="readme.md",
                content_type="text/markdown",
            )
            assert response.status_code == 200
            assert captured["filename_marker"] is True
            assert captured["field_marker"] is True
            assert captured["bytes_marker"] is True
        finally:
            await client.aclose()

    @pytest.mark.asyncio
    async def test_upload_refresh_on_401_retries_once(self) -> None:
        """a 401 on the first upload triggers re-login and one retry."""
        login_calls = {"n": 0}

        def responder(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/auth/login":
                login_calls["n"] += 1
                token = f"tok-{login_calls['n']}"
                return httpx.Response(200, json={"access_token": token})
            # first upload returns 401, second returns 200
            if request.headers.get("Authorization") == "Bearer tok-1":
                return httpx.Response(401, json={"detail": "stale"})
            return httpx.Response(200, json={"ok": True})

        transport = httpx.MockTransport(responder)
        client = _build_client(transport)
        try:
            response = await client.upload(
                "/api/v1/media/upload",
                file_field="file",
                file_data=b"x",
                filename="x.txt",
                content_type="text/plain",
            )
            assert response.status_code == 200
            assert login_calls["n"] == 2  # initial + force-refresh
        finally:
            await client.aclose()

    @pytest.mark.asyncio
    async def test_upload_persistent_401_raises(self) -> None:
        """a second 401 after refresh raises PlatformHttpError."""

        def responder(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/auth/login":
                return httpx.Response(200, json={"access_token": "x"})
            return httpx.Response(401, json={"detail": "no"})

        transport = httpx.MockTransport(responder)
        client = _build_client(transport)
        try:
            with pytest.raises(PlatformHttpError):
                await client.upload(
                    "/api/v1/media/upload",
                    file_field="file",
                    file_data=b"x",
                    filename="x.txt",
                    content_type="text/plain",
                )
        finally:
            await client.aclose()

    @pytest.mark.asyncio
    async def test_upload_includes_extra_form_fields(self) -> None:
        """extra_form= mapping lands as additional form fields on the wire."""
        seen: dict[str, bool] = {}

        def responder(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/auth/login":
                return httpx.Response(200, json={"access_token": "x"})
            seen["has_label"] = b'name="label"' in request.content
            seen["has_value"] = b"important" in request.content
            return httpx.Response(200, json={"ok": True})

        transport = httpx.MockTransport(responder)
        client = _build_client(transport)
        try:
            await client.upload(
                "/api/v1/media/upload",
                file_field="file",
                file_data=b"x",
                filename="x.txt",
                content_type="text/plain",
                extra_form={"label": "important"},
            )
            assert seen.get("has_label") is True
            assert seen.get("has_value") is True
        finally:
            await client.aclose()
