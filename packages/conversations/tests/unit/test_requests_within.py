"""
the broker's caller-transaction seam and the one-pending-per-key rule, on the in-memory tier.

what is pinned here: a broker given no ``within`` calls its store exactly as before the seam existed (no
``conn`` keyword at all), so a store written without the parameter keeps working; the in-memory tier refuses a
``conn`` rather than ignoring it; and ``dedupe_key`` refuses a second pending request with the key in a tenant,
naming the first, until the first stops pending. what needs a database (the commit, the rollback, the savepoint,
the race) is pinned in ``tests/integration/test_requests_within.py``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid7

import pytest

from threetears.conversations.requests import (
    Address,
    Answer,
    Answerer,
    ConversationRequest,
    Delivery,
    DuplicatePendingError,
    MemoryRequestStore,
    NewRequest,
    RequestBroker,
    RequestKind,
    RequestRefused,
    RequestStatus,
    SessionVerifier,
)
from threetears.conversations.requests.store import duplicate_pending
from threetears.core.collections import CallerTransaction

from .static_resolver import StaticAddressResolver

_CUSTOMER = UUID("01930000-0000-7000-8007-000000000001")
_OTHER_CUSTOMER = UUID("01930000-0000-7000-8007-000000000002")
_AGENT = Address.agent(UUID("01930000-0000-7000-8007-000000000003"))
_PEER = Address.agent(UUID("01930000-0000-7000-8007-000000000004"))
_ALICE = Address.user(UUID("01930000-0000-7000-8007-000000000005"))


class _StoreBeforeConn:
    """a store with the write and read signatures every store had before ``conn``: no such keyword.

    it keeps its rows in a :class:`MemoryRequestStore` and adds nothing; a call handed ``conn`` fails with
    ``TypeError`` here, as it would on any store written before the parameter.
    """

    def __init__(self) -> None:
        self._inner = MemoryRequestStore()
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def insert(self, request: ConversationRequest, deliveries: Sequence[Delivery]) -> None:
        self.calls.append("insert")
        await self._inner.insert(request, deliveries)

    async def get(self, customer_id: UUID, request_id: UUID) -> ConversationRequest | None:
        self.calls.append("get")
        return await self._inner.get(customer_id, request_id)

    async def replace(self, request: ConversationRequest, *, expected: datetime) -> ConversationRequest:
        self.calls.append("replace")
        return await self._inner.replace(request, expected=expected)

    async def add_answer(self, answer: Answer) -> bool:
        self.calls.append("add_answer")
        return await self._inner.add_answer(answer)

    async def answers(self, customer_id: UUID, request_id: UUID) -> list[Answer]:
        self.calls.append("answers")
        return await self._inner.answers(customer_id, request_id)


def _broker(store: Any) -> RequestBroker:
    return RequestBroker(store=store, resolver=StaticAddressResolver(), verifier=SessionVerifier())


def _question(**overrides: Any) -> NewRequest:
    fields: dict[str, Any] = {
        "customer_id": _CUSTOMER,
        "kind": RequestKind.QUESTION,
        "asker": _AGENT,
        "to": [_PEER],
        "text": "talk?",
    }
    fields.update(overrides)
    return NewRequest(**fields)


class TestNoWithinCallsTheStoreAsBefore:
    """without ``within`` the broker hands its store no ``conn``: a store without the parameter works unchanged."""

    @pytest.mark.asyncio
    async def test_record_answer_and_settle_on_a_store_without_conn(self) -> None:
        store = _StoreBeforeConn()
        broker = _broker(store)
        request = await broker.record(_question())
        result = await broker.answer(
            _CUSTOMER, request.request_id, Answerer(address=_PEER, proved_by="session"), text="yes"
        )
        assert result.settled and result.request.status is RequestStatus.ANSWERED
        # every method the seam threads conn through was called, each without it
        assert {"insert", "get", "add_answer", "answers", "replace"} <= set(store.calls)

    @pytest.mark.asyncio
    async def test_within_hands_the_store_the_transactions_connection(self) -> None:
        """the other half of the rule: given ``within``, the store is handed ``conn`` (here refused, see below)."""
        store = _StoreBeforeConn()
        broker = _broker(store)
        with pytest.raises(TypeError, match="conn"):
            await broker.record(_question(), within=CallerTransaction(object()))


class TestMemoryStoreRefusesConn:
    """the in-memory tier cannot roll back with a caller, so it refuses a ``conn`` instead of ignoring one."""

    @pytest.mark.asyncio
    async def test_record_within_is_refused_and_stores_nothing(self) -> None:
        store = MemoryRequestStore()
        broker = _broker(store)
        with pytest.raises(ValueError, match="cannot join a caller's transaction"):
            await broker.record(_question(), within=CallerTransaction(object()))
        assert await store.addressed_to(_CUSTOMER, None, [RequestStatus.PENDING]) == []

    @pytest.mark.asyncio
    async def test_answer_within_is_refused_before_anything_is_written(self) -> None:
        store = MemoryRequestStore()
        broker = _broker(store)
        request = await broker.record(_question())
        with pytest.raises(ValueError, match="cannot join a caller's transaction"):
            await broker.answer(
                _CUSTOMER,
                request.request_id,
                Answerer(address=_PEER, proved_by="session"),
                text="yes",
                within=CallerTransaction(object()),
            )
        assert await store.answers(_CUSTOMER, request.request_id) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["insert", "get", "replace", "add_answer", "answers"])
    async def test_every_joining_method_refuses(self, operation: str) -> None:
        store = MemoryRequestStore()
        request = await _broker(store).record(_question())
        calls: dict[str, Any] = {
            "insert": lambda: store.insert(request, (), conn=object()),
            "get": lambda: store.get(_CUSTOMER, request.request_id, conn=object()),
            "replace": lambda: store.replace(request, expected=request.version, conn=object()),
            "add_answer": lambda: store.add_answer(
                Answer(
                    customer_id=_CUSTOMER,
                    request_id=request.request_id,
                    answer_id=uuid7(),
                    answerer=_PEER,
                    fills=_PEER,
                    proved_by="session",
                    decisions=None,
                    value="yes",
                    text=None,
                    date_created=datetime.now(UTC),
                ),
                conn=object(),
            ),
            "answers": lambda: store.answers(_CUSTOMER, request.request_id, conn=object()),
        }
        with pytest.raises(ValueError, match=f"MemoryRequestStore.{operation} cannot join"):
            await calls[operation]()


class TestDedupeKey:
    """one pending request per ``dedupe_key`` in a tenant; the refusal names the pending one."""

    @pytest.mark.asyncio
    async def test_a_second_pending_request_with_the_key_is_refused_naming_the_first(self) -> None:
        store = MemoryRequestStore()
        broker = _broker(store)
        first = await broker.record(_question(dedupe_key="knock:a:b"))
        assert first.dedupe_key == "knock:a:b"
        with pytest.raises(RequestRefused) as refused:
            await broker.record(_question(asker=_PEER, to=[_AGENT], dedupe_key="knock:a:b"))
        assert refused.value.code == "duplicate_pending"
        assert refused.value.existing_request_id == first.request_id
        assert isinstance(refused.value.__cause__, DuplicatePendingError)
        pending = await store.addressed_to(_CUSTOMER, None, [RequestStatus.PENDING])
        assert [request.request_id for request in pending] == [first.request_id]

    @pytest.mark.asyncio
    async def test_the_key_is_free_once_the_first_settles(self) -> None:
        broker = _broker(MemoryRequestStore())
        first = await broker.record(_question(dedupe_key="knock:a:b"))
        await broker.answer(_CUSTOMER, first.request_id, Answerer(address=_PEER, proved_by="session"), text="no")
        second = await broker.record(_question(dedupe_key="knock:a:b"))
        assert second.request_id != first.request_id and second.status is RequestStatus.PENDING

    @pytest.mark.asyncio
    async def test_the_key_is_free_once_the_first_is_withdrawn(self) -> None:
        broker = _broker(MemoryRequestStore())
        first = await broker.record(_question(dedupe_key="knock:a:b"))
        await broker.withdraw(_CUSTOMER, first.request_id, by=_AGENT)
        second = await broker.record(_question(dedupe_key="knock:a:b"))
        assert second.status is RequestStatus.PENDING

    @pytest.mark.asyncio
    async def test_no_key_and_other_keys_and_other_tenants_are_not_deduped(self) -> None:
        broker = _broker(MemoryRequestStore())
        await broker.record(_question())
        await broker.record(_question())
        await broker.record(_question(dedupe_key="knock:a:b"))
        await broker.record(_question(dedupe_key="knock:a:c"))
        other = await broker.record(_question(customer_id=_OTHER_CUSTOMER, dedupe_key="knock:a:b"))
        assert other.status is RequestStatus.PENDING

    @pytest.mark.asyncio
    async def test_a_message_takes_no_key(self) -> None:
        broker = _broker(MemoryRequestStore())
        with pytest.raises(RequestRefused) as refused:
            await broker.record(_question(kind=RequestKind.MESSAGE, dedupe_key="knock:a:b"))
        assert refused.value.code == "dedupe_needs_answer"

    @pytest.mark.asyncio
    async def test_the_store_raises_the_typed_error_itself(self) -> None:
        store = MemoryRequestStore()
        first = await _broker(store).record(_question(dedupe_key="k"))
        clash = await _broker(MemoryRequestStore()).record(_question(dedupe_key="k"))
        with pytest.raises(DuplicatePendingError) as raised:
            await store.insert(clash, ())
        assert raised.value.existing_request_id == first.request_id


def _peer_proof() -> Answerer:
    return Answerer(address=_PEER, proved_by="session")


class _HolderSettledStore(MemoryRequestStore):
    """refuses every insert as the production tier does when the pending holder settled before its read-back."""

    async def insert(self, request: ConversationRequest, deliveries: Sequence[Delivery], *, conn: Any = None) -> None:
        raise duplicate_pending(request.dedupe_key or "", None)


class TestDedupeKeyOnReopen:
    """a reopen moves a settled request back to pending: it may not take a key a newer pending request holds."""

    async def _settled_then_retaken(self, store: MemoryRequestStore) -> tuple[RequestBroker, Any, Any]:
        broker = _broker(store)
        first = await broker.record(_question(dedupe_key="knock:a:b"))
        await broker.answer(_CUSTOMER, first.request_id, _peer_proof(), text="no")
        second = await broker.record(_question(dedupe_key="knock:a:b"))
        return broker, first, second

    @pytest.mark.asyncio
    async def test_reopen_is_refused_naming_the_newer_holder(self) -> None:
        store = MemoryRequestStore()
        broker, first, second = await self._settled_then_retaken(store)
        with pytest.raises(RequestRefused) as refused:
            await broker.reopen(_CUSTOMER, first.request_id, _peer_proof())
        assert refused.value.code == "duplicate_pending"
        assert refused.value.existing_request_id == second.request_id
        assert isinstance(refused.value.__cause__, DuplicatePendingError)
        stored = await store.get(_CUSTOMER, first.request_id)
        assert stored is not None and stored.status is RequestStatus.ANSWERED
        pending = await store.addressed_to(_CUSTOMER, None, [RequestStatus.PENDING])
        assert [request.request_id for request in pending] == [second.request_id]

    @pytest.mark.asyncio
    async def test_revise_is_refused_the_same(self) -> None:
        store = MemoryRequestStore()
        broker, first, second = await self._settled_then_retaken(store)
        with pytest.raises(RequestRefused) as refused:
            await broker.revise(_CUSTOMER, first.request_id, _peer_proof(), text="yes after all")
        assert refused.value.code == "duplicate_pending"
        assert refused.value.existing_request_id == second.request_id
        assert len(await store.answers(_CUSTOMER, first.request_id)) == 1

    @pytest.mark.asyncio
    async def test_the_store_refuses_a_replace_that_leaves_two_pending(self) -> None:
        store = MemoryRequestStore()
        _, first, second = await self._settled_then_retaken(store)
        settled = await store.get(_CUSTOMER, first.request_id)
        assert settled is not None
        with pytest.raises(DuplicatePendingError) as raised:
            await store.replace(
                replace(settled, status=RequestStatus.PENDING, version=datetime.now(UTC)), expected=settled.version
            )
        assert raised.value.existing_request_id == second.request_id

    @pytest.mark.asyncio
    async def test_reopen_takes_the_key_back_when_nobody_holds_it(self) -> None:
        store = MemoryRequestStore()
        broker = _broker(store)
        first = await broker.record(_question(dedupe_key="knock:a:b"))
        await broker.answer(_CUSTOMER, first.request_id, _peer_proof(), text="no")
        reopened = await broker.reopen(_CUSTOMER, first.request_id, _peer_proof())
        assert reopened.request.status is RequestStatus.PENDING and reopened.request.dedupe_key == "knock:a:b"
        with pytest.raises(RequestRefused) as refused:
            await broker.record(_question(dedupe_key="knock:a:b"))
        assert refused.value.existing_request_id == first.request_id

    @pytest.mark.asyncio
    async def test_a_pending_request_rewritten_keeps_its_own_key(self) -> None:
        """the holder's own writes (its details, its settle) are never refused by the key it holds."""
        store = MemoryRequestStore()
        broker = _broker(store)
        held = await broker.record(_question(dedupe_key="knock:a:b"))
        changed = await broker.update_details(_CUSTOMER, held.request_id, {"note": "x"}, by=_AGENT)
        assert changed.status is RequestStatus.PENDING and changed.details == {"note": "x"}
        settled = await broker.answer(_CUSTOMER, held.request_id, _peer_proof(), text="yes")
        assert settled.settled


class TestDuplicatePendingWording:
    """a refusal whose holder settled before it was read back says so, rather than naming ``None``."""

    def test_the_store_error_names_the_holder_or_says_it_settled(self) -> None:
        holder = uuid7()
        assert str(holder) in str(duplicate_pending("k", holder))
        unnamed = duplicate_pending("k", None)
        assert unnamed.existing_request_id is None
        assert "None" not in str(unnamed) and "settled before it could be read back" in str(unnamed)

    @pytest.mark.asyncio
    async def test_the_broker_refusal_says_it_settled(self) -> None:
        with pytest.raises(RequestRefused) as refused:
            await _broker(_HolderSettledStore()).record(_question(dedupe_key="k"))
        assert refused.value.code == "duplicate_pending" and refused.value.existing_request_id is None
        assert "None" not in str(refused.value) and "settled before it could be named" in str(refused.value)


def _asker_proof() -> Answerer:
    return Answerer(address=_AGENT, proved_by="session")


class TestDedupeKeyOnClose:
    """a closed request stays pending but is done with: it holds no key, and reopening it takes the key back."""

    @pytest.mark.asyncio
    async def test_closing_a_keyed_request_frees_its_key(self) -> None:
        store = MemoryRequestStore()
        broker = _broker(store)
        first = await broker.record(_question(dedupe_key="knock:a:b"))
        closed = await broker.close(_CUSTOMER, first.request_id, _asker_proof(), note="talked elsewhere")
        assert closed.status is RequestStatus.PENDING and closed.is_closed
        second = await broker.record(_question(dedupe_key="knock:a:b"))
        assert second.status is RequestStatus.PENDING and second.request_id != first.request_id
        # the closed one's own writes take no key, so the newer holder refuses none of them
        changed = await broker.update_details(_CUSTOMER, first.request_id, {"note": "x"}, by=_AGENT)
        assert changed.is_closed and changed.details == {"note": "x"}
        await broker.close(_CUSTOMER, first.request_id, _asker_proof(), note="and again")

    @pytest.mark.asyncio
    async def test_reopening_a_closed_request_whose_key_a_newer_one_holds_is_refused(self) -> None:
        store = MemoryRequestStore()
        broker = _broker(store)
        first = await broker.record(_question(dedupe_key="knock:a:b"))
        await broker.close(_CUSTOMER, first.request_id, _asker_proof(), note="talked elsewhere")
        second = await broker.record(_question(dedupe_key="knock:a:b"))
        with pytest.raises(RequestRefused) as refused:
            await broker.reopen(_CUSTOMER, first.request_id, _peer_proof())
        assert refused.value.code == "duplicate_pending"
        assert refused.value.existing_request_id == second.request_id
        stored = await store.get(_CUSTOMER, first.request_id)
        assert stored is not None and stored.is_closed

    @pytest.mark.asyncio
    async def test_reopening_a_closed_request_takes_the_key_back(self) -> None:
        broker = _broker(MemoryRequestStore())
        first = await broker.record(_question(dedupe_key="knock:a:b"))
        await broker.close(_CUSTOMER, first.request_id, _asker_proof(), note="talked elsewhere")
        reopened = await broker.reopen(_CUSTOMER, first.request_id, _peer_proof())
        assert not reopened.request.is_closed
        with pytest.raises(RequestRefused) as refused:
            await broker.record(_question(dedupe_key="knock:a:b"))
        assert refused.value.existing_request_id == first.request_id
