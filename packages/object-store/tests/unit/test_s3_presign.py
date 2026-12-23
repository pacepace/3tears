"""S3ObjectStore.presigned_get_url signs off the event loop, with one client built once and kept.

Opening an aiobotocore client for each presign built a whole botocore client class on the loop each time: ~100 ms a
URL on cobalt dev's shared CPU, a stall per file of a load's partitions. A store that opened its own session signs
on a worker thread with one synchronous client, and its URLs are the ones the aiobotocore client signs.
"""

from __future__ import annotations

import threading
from typing import Any
from urllib.parse import parse_qs, urlsplit

import botocore.session  # type: ignore[import-untyped]
import pytest
from botocore.config import Config as BotoConfig  # type: ignore[import-untyped]
from aiobotocore.session import get_session  # type: ignore[import-untyped]

from threetears.object_store.s3 import S3ObjectStore

_ENDPOINT = "http://minio:9000"


def _store() -> S3ObjectStore:
    return S3ObjectStore(endpoint_url=_ENDPOINT, access_key="AKIATEST", secret_key="secret", bucket="exports")


def _without_time(url: str) -> tuple[str, str, dict[str, list[str]]]:
    """the URL's host, path and query, less what the signing time moves."""
    parts = urlsplit(url)
    query = {k: v for k, v in parse_qs(parts.query).items() if k not in ("X-Amz-Date", "X-Amz-Signature")}
    return parts.netloc, parts.path, query


async def test_presigns_on_a_worker_thread_with_one_client_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[int] = []
    signed_on: list[int] = []
    create = botocore.session.Session.create_client

    def creating(self: Any, *args: Any, **kwargs: Any) -> Any:
        built.append(threading.get_ident())
        client = create(self, *args, **kwargs)
        sign = client.generate_presigned_url

        def signing(*a: Any, **k: Any) -> str:
            signed_on.append(threading.get_ident())
            url: str = sign(*a, **k)
            return url

        client.generate_presigned_url = signing
        return client

    monkeypatch.setattr(botocore.session.Session, "create_client", creating)
    store = _store()
    urls = [await store.presigned_get_url(f"part-{n}.parquet", expires_in=60) for n in range(20)]

    loop_thread = threading.get_ident()
    assert len(built) == 1
    assert loop_thread not in built
    assert len(signed_on) == 20
    assert loop_thread not in signed_on
    assert len(set(urls)) == 20


async def test_its_urls_are_the_ones_the_async_client_signs() -> None:
    store = _store()
    url = await store.presigned_get_url("lsf/part-0.parquet", expires_in=60)
    async with get_session().create_client(
        "s3",
        endpoint_url=_ENDPOINT,
        aws_access_key_id="AKIATEST",
        aws_secret_access_key="secret",
        region_name="us-east-1",
        config=BotoConfig(signature_version="s3v4", read_timeout=900.0),
    ) as client:
        expected = await client.generate_presigned_url(
            "get_object", Params={"Bucket": "exports", "Key": "lsf/part-0.parquet"}, ExpiresIn=60
        )

    assert _without_time(url) == _without_time(expected)
    host, path, query = _without_time(url)
    assert (host, path) == ("minio:9000", "/exports/lsf/part-0.parquet")
    assert query["X-Amz-Expires"] == ["60"]
    assert "X-Amz-Signature" in parse_qs(urlsplit(url).query)


def _signed_headers(url: str) -> list[str]:
    return parse_qs(urlsplit(url).query)["X-Amz-SignedHeaders"][0].split(";")


async def test_put_url_signs_size_type_and_tag() -> None:
    store = _store()
    signed = await store.presigned_put_url(
        "cust/uploads/a.csv", content_type="text/csv", size_bytes=1234, expires_in=60, tagging="kind=upload"
    )

    host, path, query = _without_time(signed.url)
    assert (host, path) == ("minio:9000", "/exports/cust/uploads/a.csv")
    assert query["X-Amz-Expires"] == ["60"]
    assert _signed_headers(signed.url) == ["content-length", "content-type", "host", "x-amz-tagging"]


async def test_put_url_without_a_tag_signs_no_tag_header() -> None:
    signed = await _store().presigned_put_url("k", content_type="text/csv", size_bytes=5)

    assert _signed_headers(signed.url) == ["content-length", "content-type", "host"]
    assert parse_qs(urlsplit(signed.url).query)["X-Amz-Expires"] == ["300"]
    assert signed.headers == {"Content-Type": "text/csv", "Content-Length": "5"}


@pytest.mark.parametrize("tagging", [None, "kind=upload&owner=a%20b"])
async def test_put_url_returns_the_headers_its_signature_binds(tagging: str | None) -> None:
    signed = await _store().presigned_put_url("k", content_type="text/csv", size_bytes=1234, tagging=tagging)

    # every signed header but host (which every HTTP client sends) is returned, and nothing else is
    assert sorted(name.lower() for name in signed.headers) == [h for h in _signed_headers(signed.url) if h != "host"]
    expected = {"Content-Type": "text/csv", "Content-Length": "1234"}
    if tagging is not None:
        expected["x-amz-tagging"] = tagging
    assert dict(signed.headers) == expected


async def test_the_put_url_is_not_in_the_repr() -> None:
    signed = await _store().presigned_put_url("k", content_type="text/csv", size_bytes=5)

    assert "X-Amz-Signature" not in repr(signed)


async def test_put_url_differs_by_size_and_type() -> None:
    store = _store()
    urls = {
        (await store.presigned_put_url("k", content_type=ct, size_bytes=size)).url.rsplit("X-Amz-Signature=", 1)[1][:16]
        for ct, size in (("text/csv", 5), ("text/csv", 6), ("text/plain", 5))
    }
    assert len(urls) == 3


@pytest.mark.parametrize("size_bytes", [0, -1, 5 * 1024**3 + 1])
async def test_put_url_refuses_a_size_s3_would_not_take(size_bytes: int) -> None:
    with pytest.raises(ValueError, match="size_bytes"):
        await _store().presigned_put_url("k", content_type="text/csv", size_bytes=size_bytes)


@pytest.mark.parametrize("expires_in", [0, -1, 604801])
async def test_put_url_refuses_an_expiry_s3_would_not_sign(expires_in: int) -> None:
    with pytest.raises(ValueError, match="expires_in"):
        await _store().presigned_put_url("k", content_type="text/csv", size_bytes=5, expires_in=expires_in)


async def test_put_url_signs_on_a_worker_thread_with_the_get_paths_kept_client(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[int] = []
    signed_on: list[int] = []
    create = botocore.session.Session.create_client

    def creating(self: Any, *args: Any, **kwargs: Any) -> Any:
        built.append(threading.get_ident())
        client = create(self, *args, **kwargs)
        sign = client.generate_presigned_url

        def signing(*a: Any, **k: Any) -> str:
            signed_on.append(threading.get_ident())
            url: str = sign(*a, **k)
            return url

        client.generate_presigned_url = signing
        return client

    monkeypatch.setattr(botocore.session.Session, "create_client", creating)
    store = _store()
    await store.presigned_get_url("a")
    await store.presigned_put_url("b", content_type="text/csv", size_bytes=5)
    await store.presigned_put_url("c", content_type="text/csv", size_bytes=5)

    assert len(built) == 1
    assert len(signed_on) == 3
    assert threading.get_ident() not in built + signed_on


# parity-exempt: aiobotocore client stub recording only the presign calls an injected-session store makes
class _FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], int]] = []

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def generate_presigned_url(self, operation: str, *, Params: dict[str, Any], ExpiresIn: int) -> str:
        self.calls.append((operation, Params, ExpiresIn))
        return "https://signed.example/x"


# parity-exempt: aiobotocore session stub handing out the one recording client an injected-session store opens
class _FakeSession:
    def __init__(self, client: _FakeClient) -> None:
        self._client = client

    def create_client(self, *args: Any, **kwargs: Any) -> _FakeClient:
        return self._client


async def test_put_url_through_an_injected_session_signs_on_the_loop() -> None:
    client = _FakeClient()
    store = S3ObjectStore(
        endpoint_url=_ENDPOINT, access_key="k", secret_key="s", bucket="exports", session=_FakeSession(client)
    )

    signed = await store.presigned_put_url("k1", content_type="text/csv", size_bytes=7, expires_in=30, tagging="a=b")

    assert signed.url == "https://signed.example/x"
    assert signed.headers == {"Content-Type": "text/csv", "Content-Length": "7", "x-amz-tagging": "a=b"}
    assert client.calls == [
        (
            "put_object",
            {"Bucket": "exports", "Key": "k1", "ContentType": "text/csv", "ContentLength": 7, "Tagging": "a=b"},
            30,
        )
    ]
