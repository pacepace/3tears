"""Tests for the upload-side helper: sign a client upload under the verified customer, and recognise one.

Covers the upload seam: a tool asks for a presigned PUT through the store that rides the per-call
:class:`ToolCallScope`, the key is built from the VERIFIED ``customer_id`` under the uploads category, and a key
handed back later is held to the customer's uploads layout. The fail-closed paths (no scope / no store / a store that
cannot sign uploads / no customer) are exercised explicitly.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import AsyncIterator
from uuid import UUID

import pytest

from threetears.agent.tools.call_scope import ToolCallScope, enter_call_scope
from threetears.agent.tools.context_envelope import CallContext
from threetears.agent.tools.upload import (
    UPLOADS_CATEGORY,
    UploadError,
    UploadTicket,
    is_upload_key,
    presign_upload,
    require_own_upload,
)
from threetears.interfaces.media import ObjectListing

_CUSTOMER = UUID("06a41d51-a6d5-7824-8000-29ab66754fc0")
_OTHER_CUSTOMER = UUID("06a41d51-a6d5-7824-8000-2222aaaa2222")
_CONVERSATION = UUID("019f1900-0000-7000-8000-000000000001")
_AGENT = UUID("019f1900-0000-7000-8000-000000000002")
_ENGAGEMENT = UUID("019f1900-0000-7000-8000-000000000003")
_OBJECT = UUID("019f1924-1a31-72d3-81b4-855415bd34ba")
_CREATED = datetime(2026, 6, 30, 14, 5, 0, tzinfo=UTC)
_URL = "https://signed.example/secret-signature"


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
    """A store that signs uploads, recording what it was asked to sign."""

    def __init__(self) -> None:
        self.signed: list[dict[str, object]] = []

    async def presigned_put_url(
        self,
        key: str,
        *,
        content_type: str,
        size_bytes: int,
        expires_in: int = 300,
        tagging: str | None = None,
    ) -> str:
        self.signed.append(
            {
                "key": key,
                "content_type": content_type,
                "size_bytes": size_bytes,
                "expires_in": expires_in,
                "tagging": tagging,
            }
        )
        return _URL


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
            created=_CREATED,
        )
    after = datetime.now(UTC)

    assert isinstance(ticket, UploadTicket)
    assert ticket.url == _URL
    assert ticket.object_key.startswith(f"{_CUSTOMER}/conversation-{_CONVERSATION}/{UPLOADS_CATEGORY}/2026/06/30/")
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
    assert ticket.headers == {"Content-Type": "video/mp4", "Content-Length": "4096", "x-amz-tagging": "kind=upload"}
    assert ticket.expires_at.utcoffset() == timedelta(0)
    assert before + timedelta(seconds=120) <= ticket.expires_at <= after + timedelta(seconds=120)
    assert is_upload_key(ticket.object_key, _CUSTOMER)


async def test_no_tag_means_no_tag_header() -> None:
    store = _FakeUploadStore()
    async with enter_call_scope(_scope(store, _context())):
        ticket = await presign_upload(filename="a.csv", content_type="text/csv", size_bytes=1)
    assert ticket.headers == {"Content-Type": "text/csv", "Content-Length": "1"}
    assert store.signed[0]["tagging"] is None
    assert store.signed[0]["expires_in"] == 300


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
        assert ticket.object_key.startswith(f"{_CUSTOMER}/{label}/{UPLOADS_CATEGORY}/")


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


async def test_the_error_carries_no_url() -> None:
    async with enter_call_scope(_scope(_FakeStore(), _context())):
        with pytest.raises(UploadError) as raised:
            await presign_upload(filename="a.csv", content_type="text/csv", size_bytes=1)
    assert _URL not in str(raised.value)


_SCOPE = f"conversation-{_CONVERSATION}"
_OWN = f"{_CUSTOMER}/{_SCOPE}/uploads/2026/06/30/{_OBJECT}/a.csv"


@pytest.mark.parametrize(
    "key",
    [
        _OWN,
        f"{_CUSTOMER}/engagement-{_ENGAGEMENT}/uploads/2026/06/30/{_OBJECT}/video.mp4",
    ],
)
def test_own_upload_keys_pass(key: str) -> None:
    assert is_upload_key(key, _CUSTOMER)


@pytest.mark.parametrize(
    "key",
    [
        f"{_CUSTOMER}/{_SCOPE}/exports/2026/06/30/{_OBJECT}/a.csv",  # an export of the same customer
        f"{_OTHER_CUSTOMER}/{_SCOPE}/uploads/2026/06/30/{_OBJECT}/a.csv",  # another customer's upload
        f"{_CUSTOMER}/uploads/exports/2026/06/30/{_OBJECT}/a.csv",  # `uploads` in the scope position
        f"{_CUSTOMER}/{_SCOPE}/exports/uploads/06/30/{_OBJECT}/a.csv",  # `uploads` later in the path
        f"{_CUSTOMER}/{_SCOPE}/exports/2026/06/30/{_OBJECT}/uploads",  # `uploads` as the filename
        f"{_CUSTOMER}/{_SCOPE}/exports/2026/06/30/uploads/a.csv",  # `uploads` where the object id goes
        f"x/{_CUSTOMER}/{_SCOPE}/uploads/2026/06/30/{_OBJECT}/a.csv",  # shifted by a leading segment
        f"{_CUSTOMER}/{_SCOPE}/uploads/2026/06/30/{_OBJECT}/sub/a.csv",  # too deep
        f"{_CUSTOMER}/{_SCOPE}/uploads/2026/06/30/{_OBJECT}",  # no filename
        f"{_CUSTOMER}/{_SCOPE}/uploads/2026/06/30/{_OBJECT}/..",  # traversal as the filename
        f"{_CUSTOMER}/{_SCOPE}/uploads/../../30/{_OBJECT}/a.csv",  # traversal in the date
        f"{_CUSTOMER}/{_SCOPE}/uploads/2026/06/30/not-a-uuid/a.csv",
        f"{_CUSTOMER}/{_SCOPE}/uploads/26/6/3/{_OBJECT}/a.csv",
        f"{_CUSTOMER}//uploads/2026/06/30/{_OBJECT}/a.csv",  # empty scope
        f"{_CUSTOMER}x/{_SCOPE}/uploads/2026/06/30/{_OBJECT}/a.csv",  # customer prefix that merely starts the same
        "",
        "uploads",
    ],
)
def test_other_keys_fail(key: str) -> None:
    assert not is_upload_key(key, _CUSTOMER)


async def test_require_own_upload_reads_the_verified_customer() -> None:
    async with enter_call_scope(_scope(None, _context())):
        require_own_upload(_OWN)
        with pytest.raises(UploadError, match="not one of the verified customer's uploads"):
            require_own_upload(f"{_OTHER_CUSTOMER}/{_SCOPE}/uploads/2026/06/30/{_OBJECT}/a.csv")
        with pytest.raises(UploadError, match="not one of the verified customer's uploads"):
            require_own_upload(f"{_CUSTOMER}/{_SCOPE}/exports/2026/06/30/{_OBJECT}/a.csv")


async def test_require_own_upload_fails_closed_without_scope_or_customer() -> None:
    with pytest.raises(UploadError, match="outside a ToolServer call scope"):
        require_own_upload(_OWN)
    async with enter_call_scope(_scope(None, CallContext(conversation_id=_CONVERSATION))):
        with pytest.raises(UploadError, match="no verified customer_id"):
            require_own_upload(_OWN)
