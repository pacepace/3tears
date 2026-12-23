"""Tests for the upload-side helper: sign a client upload under the verified customer, and recognise one.

Covers the upload seam: a tool asks for a presigned PUT through the store that rides the per-call
:class:`ToolCallScope`, the key is built from the VERIFIED ``customer_id`` under the uploads category, and a key
handed back later is held to the customer's uploads layout. The fail-closed paths (no scope / no store / a store that
cannot sign uploads / no customer) are exercised explicitly.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import AsyncIterator
from uuid import UUID

import pytest

from threetears.agent.tools.call_scope import ToolCallScope, enter_call_scope
from threetears.agent.tools.context_envelope import CallContext
from threetears.agent.tools.upload import (
    UploadError,
    UploadTicket,
    presign_upload,
    require_own_upload,
)
from threetears.interfaces.media import ObjectListing, PresignedUpload

_CUSTOMER = UUID("06a41d51-a6d5-7824-8000-29ab66754fc0")
_OTHER_CUSTOMER = UUID("06a41d51-a6d5-7824-8000-2222aaaa2222")
_CONVERSATION = UUID("019f1900-0000-7000-8000-000000000001")
_AGENT = UUID("019f1900-0000-7000-8000-000000000002")
_ENGAGEMENT = UUID("019f1900-0000-7000-8000-000000000003")
_OBJECT = UUID("019f1924-1a31-72d3-81b4-855415bd34ba")
_URL = "https://signed.example/secret-signature"
# headers no backend sends, so a ticket carrying them got them from the store and from nowhere else
_SIGNED_HEADERS = {"Content-Type": "video/mp4", "x-signed-by": "fake-store", "x-binds": "kind=upload"}


# parity-with: threetears.interfaces.media.ObjectStore
class _FakeStore:
    """An ObjectStore that cannot sign an upload (it has no presigned_put_url)."""

    async def put(
        self, key: str, body: AsyncIterator[bytes], *, content_type: str, size: int | None = None
    ) -> None:  # pragma: no cover
        raise NotImplementedError

    def open_read(self, key: str) -> AsyncIterator[bytes]:  # pragma: no cover
        raise NotImplementedError

    async def delete(self, key: str) -> None:  # pragma: no cover
        raise NotImplementedError

    async def delete_many(self, keys: list[str]) -> None:  # pragma: no cover
        raise NotImplementedError

    def list_keys(self, prefix: str | None = None) -> AsyncIterator[str]:  # pragma: no cover
        raise NotImplementedError

    def list_entries(self, prefix: str | None = None) -> AsyncIterator[ObjectListing]:  # pragma: no cover
        raise NotImplementedError

    async def presigned_get_url(self, key: str, *, expires_in: int = 300) -> str:  # pragma: no cover
        raise NotImplementedError


# parity-with: threetears.interfaces.media.PresignedUploadStore
class _FakeUploadStore(_FakeStore):
    """A store that signs uploads, recording what it was asked to sign and returning the headers it was given."""

    def __init__(self, headers: Mapping[str, str] = _SIGNED_HEADERS) -> None:
        self.signed: list[dict[str, object]] = []
        self._headers = headers

    async def presigned_put_url(
        self,
        key: str,
        *,
        content_type: str,
        size_bytes: int,
        expires_in: int = 300,
        tagging: str | None = None,
    ) -> PresignedUpload:
        self.signed.append(
            {
                "key": key,
                "content_type": content_type,
                "size_bytes": size_bytes,
                "expires_in": expires_in,
                "tagging": tagging,
            }
        )
        return PresignedUpload(url=_URL, headers=self._headers)


def _scope(store: object | None, context: CallContext) -> ToolCallScope:
    return ToolCallScope(context=context, object_store=store)  # type: ignore[arg-type]


def _context() -> CallContext:
    return CallContext(customer_id=_CUSTOMER, conversation_id=_CONVERSATION)


async def test_signs_under_the_verified_customer_and_returns_a_ticket() -> None:
    store = _FakeUploadStore()
    before = datetime.now(UTC)
    async with enter_call_scope(_scope(store, _context())):
        ticket = await presign_upload(
            filename="Interview 1.MP4",
            content_type="video/mp4",
            size_bytes=4096,
            expires_in=120,
            tagging="kind=upload",
        )
    after = datetime.now(UTC)

    assert isinstance(ticket, UploadTicket)
    assert ticket.url == _URL
    assert any(
        ticket.object_key.startswith(f"{_CUSTOMER}/conversation-{_CONVERSATION}/pending-uploads/{day:%Y/%m/%d}/")
        for day in (before, after)
    )
    assert ticket.object_key.endswith("/interview-1.mp4")
    assert store.signed == [
        {
            "key": ticket.object_key,
            "content_type": "video/mp4",
            "size_bytes": 4096,
            "expires_in": 120,
            "tagging": "kind=upload",
        }
    ]
    assert ticket.headers == _SIGNED_HEADERS
    assert ticket.expires_at.utcoffset() == timedelta(0)
    assert before + timedelta(seconds=120) <= ticket.expires_at <= after + timedelta(seconds=120)
    async with enter_call_scope(_scope(None, _context())):
        require_own_upload(ticket.object_key)


async def test_no_tag_and_the_default_expiry_reach_the_store() -> None:
    store = _FakeUploadStore()
    async with enter_call_scope(_scope(store, _context())):
        await presign_upload(filename="a.csv", content_type="text/csv", size_bytes=1)
    assert store.signed[0]["tagging"] is None
    assert store.signed[0]["expires_in"] == 300


@pytest.mark.parametrize("tagging", [None, "kind=upload"])
async def test_the_stores_signed_headers_reach_the_ticket_unchanged(tagging: str | None) -> None:
    signed = {"Content-Type": "text/csv", "Content-Length": "1", "x-amz-tagging": "kind=upload"}
    store = _FakeUploadStore(signed)
    async with enter_call_scope(_scope(store, _context())):
        ticket = await presign_upload(filename="a.csv", content_type="text/csv", size_bytes=1, tagging=tagging)
    assert ticket.headers == signed
    assert ticket.headers is not signed


async def test_a_non_s3_stores_own_header_reaches_the_ticket_with_no_s3_header_added() -> None:
    # an Azure Blob store binds x-ms-blob-type and none of S3's names
    azure = {"x-ms-blob-type": "BlockBlob", "x-ms-tags": "kind=upload", "Content-Type": "text/csv"}
    store = _FakeUploadStore(azure)
    async with enter_call_scope(_scope(store, _context())):
        ticket = await presign_upload(filename="a.csv", content_type="text/csv", size_bytes=1, tagging="kind=upload")
    assert ticket.headers == azure
    assert not any(name.lower().startswith("x-amz-") for name in ticket.headers)
    assert "Content-Length" not in ticket.headers


async def test_the_scope_label_follows_the_engagement_then_conversation_then_agent() -> None:
    store = _FakeUploadStore()
    cases = {
        f"engagement-{_ENGAGEMENT}": CallContext(
            customer_id=_CUSTOMER, engagement_id=_ENGAGEMENT, conversation_id=_CONVERSATION, agent_id=_AGENT
        ),
        f"conversation-{_CONVERSATION}": CallContext(
            customer_id=_CUSTOMER, conversation_id=_CONVERSATION, agent_id=_AGENT
        ),
        f"agent-{_AGENT}": CallContext(customer_id=_CUSTOMER, agent_id=_AGENT),
    }
    for label, context in cases.items():
        async with enter_call_scope(_scope(store, context)):
            ticket = await presign_upload(filename="a.csv", content_type="text/csv", size_bytes=1)
        assert ticket.object_key.startswith(f"{_CUSTOMER}/{label}/pending-uploads/")


async def test_the_url_is_not_in_the_ticket_repr_or_the_log(caplog: pytest.LogCaptureFixture) -> None:
    store = _FakeUploadStore()
    with caplog.at_level("DEBUG"):
        async with enter_call_scope(_scope(store, _context())):
            ticket = await presign_upload(filename="a.csv", content_type="text/csv", size_bytes=1)
    assert _URL not in repr(ticket)
    assert "secret-signature" not in caplog.text
    assert ticket.object_key not in caplog.text


async def test_fail_closed_outside_scope() -> None:
    with pytest.raises(UploadError, match="outside a ToolServer call scope"):
        await presign_upload(filename="a.csv", content_type="text/csv", size_bytes=1)


async def test_fail_closed_when_no_store_wired() -> None:
    async with enter_call_scope(_scope(None, _context())):
        with pytest.raises(UploadError, match="no object store"):
            await presign_upload(filename="a.csv", content_type="text/csv", size_bytes=1)


async def test_fail_closed_when_the_store_cannot_sign_uploads() -> None:
    async with enter_call_scope(_scope(_FakeStore(), _context())):
        with pytest.raises(UploadError, match="cannot sign uploads"):
            await presign_upload(filename="a.csv", content_type="text/csv", size_bytes=1)


async def test_fail_closed_when_no_verified_customer() -> None:
    store = _FakeUploadStore()
    async with enter_call_scope(_scope(store, CallContext(conversation_id=_CONVERSATION))):
        with pytest.raises(UploadError, match="no verified customer_id"):
            await presign_upload(filename="a.csv", content_type="text/csv", size_bytes=1)
    assert store.signed == []


async def test_fail_closed_when_no_owning_context() -> None:
    store = _FakeUploadStore()
    async with enter_call_scope(_scope(store, CallContext(customer_id=_CUSTOMER))):
        with pytest.raises(UploadError, match="engagement, conversation, or agent"):
            await presign_upload(filename="a.csv", content_type="text/csv", size_bytes=1)
    assert store.signed == []


_SCOPE = f"conversation-{_CONVERSATION}"
_OWN = f"{_CUSTOMER}/{_SCOPE}/pending-uploads/2026/06/30/{_OBJECT}/a.csv"


@pytest.mark.parametrize(
    "key",
    [
        _OWN,
        f"{_CUSTOMER}/engagement-{_ENGAGEMENT}/pending-uploads/2026/06/30/{_OBJECT}/video.mp4",
    ],
)
async def test_own_upload_keys_pass(key: str) -> None:
    async with enter_call_scope(_scope(None, _context())):
        require_own_upload(key)


@pytest.mark.parametrize(
    "key",
    [
        f"{_CUSTOMER}/{_SCOPE}/exports/2026/06/30/{_OBJECT}/a.csv",  # an export of the same customer
        f"{_OTHER_CUSTOMER}/{_SCOPE}/pending-uploads/2026/06/30/{_OBJECT}/a.csv",  # another customer's upload
        f"{_CUSTOMER}/pending-uploads/exports/2026/06/30/{_OBJECT}/a.csv",  # the category in the scope position
        f"{_CUSTOMER}/{_SCOPE}/exports/pending-uploads/06/30/{_OBJECT}/a.csv",  # the category later in the path
        f"{_CUSTOMER}/{_SCOPE}/exports/2026/06/30/{_OBJECT}/pending-uploads",  # the category as the filename
        f"{_CUSTOMER}/{_SCOPE}/exports/2026/06/30/pending-uploads/a.csv",  # the category where the object id goes
        f"x/{_CUSTOMER}/{_SCOPE}/pending-uploads/2026/06/30/{_OBJECT}/a.csv",  # shifted by a leading segment
        f"{_CUSTOMER}/{_SCOPE}/pending-uploads/2026/06/30/{_OBJECT}/sub/a.csv",  # too deep
        f"{_CUSTOMER}/{_SCOPE}/pending-uploads/2026/06/30/{_OBJECT}",  # no filename
        f"{_CUSTOMER}/{_SCOPE}/pending-uploads/2026/06/30/{_OBJECT}/..",  # traversal as the filename
        f"{_CUSTOMER}/{_SCOPE}/pending-uploads/../../30/{_OBJECT}/a.csv",  # traversal in the date
        f"{_CUSTOMER}/{_SCOPE}/pending-uploads/2026/06/30/not-a-uuid/a.csv",
        f"{_CUSTOMER}/{_SCOPE}/pending-uploads/26/6/3/{_OBJECT}/a.csv",
        f"{_CUSTOMER}//pending-uploads/2026/06/30/{_OBJECT}/a.csv",  # empty scope
        f"{_CUSTOMER}/../pending-uploads/2026/06/30/{_OBJECT}/a.csv",  # traversal as the scope
        f"{_CUSTOMER}/{_SCOPE}/pending-uploads/2026/06/30/{_OBJECT}/a%2e%2e.csv",  # a character the builder never emits
        f"{_CUSTOMER}/{_SCOPE}/pending-uploads/2026/06/30/{_OBJECT.hex}/a.csv",  # a UUID not in its canonical spelling
        f"{_CUSTOMER}/{_SCOPE}/uploads/2026/06/30/{_OBJECT}/a.csv",  # the hub's own cataloged uploads
        f"{_CUSTOMER}x/{_SCOPE}/pending-uploads/2026/06/30/{_OBJECT}/a.csv",  # customer prefix that merely starts the same
        "",
        "pending-uploads",
    ],
)
async def test_other_keys_fail(key: str) -> None:
    async with enter_call_scope(_scope(None, _context())):
        with pytest.raises(UploadError, match="not one of the verified customer's uploads"):
            require_own_upload(key)


async def test_require_own_upload_fails_closed_without_scope_or_customer() -> None:
    with pytest.raises(UploadError, match="outside a ToolServer call scope"):
        require_own_upload(_OWN)
    async with enter_call_scope(_scope(None, CallContext(conversation_id=_CONVERSATION))):
        with pytest.raises(UploadError, match="no verified customer_id"):
            require_own_upload(_OWN)


@pytest.mark.parametrize(
    ("key", "details"),
    [
        (f"{_OTHER_CUSTOMER}/{_SCOPE}/pending-uploads/2026/06/30/{_OBJECT}/a.csv", {"reason": "other_customer"}),
        (f"{_CUSTOMER}/{_SCOPE}/exports/2026/06/30/{_OBJECT}/a.csv", {"reason": "not_an_upload"}),
        (f"{_CUSTOMER}/a.csv", {"reason": "malformed"}),
        ("x" * 5000, {"reason": "other_customer", "claimed_prefix": "x" * 64}),
    ],
    ids=["another-customer", "an-export", "too-short", "oversized-claim-is-cut"],
)
async def test_a_refused_key_logs_why_and_never_the_key(
    key: str, details: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING"):
        async with enter_call_scope(_scope(None, _context())):
            with pytest.raises(UploadError):
                require_own_upload(key)
    (record,) = caplog.records
    logged = record.__dict__["extra_data"]
    assert logged["verified_customer_id"] == str(_CUSTOMER)
    assert details.items() <= logged.items()
    assert key not in str(logged)
