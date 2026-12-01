"""
the pieces around the broker: the request tables' migration, a conversation's yolo switch, the
timeout dispatch, the NATS bodies, typed words and answer shapes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid7

import pytest
from pydantic import ValidationError

from threetears.conversations import Conversation
from threetears.conversations.requests import (
    EXPIRY_JOB_KIND,
    Address,
    AnswerShape,
    AnswerShapeType,
    ConversationRequestsCollection,
    MemoryRequestStore,
    NewRequest,
    RequestAnswersCollection,
    RequestBroker,
    RequestDeliveriesCollection,
    RequestKind,
    RequestRecordBody,
    RequestRefused,
    RequestResolveBody,
    RequestStatus,
    SessionVerifier,
    StaticAddressResolver,
    expiry_dispatch,
    expiry_job_payload,
    read_yes_no,
    register_requests,
)
from threetears.core.data.migrations import MigrationRunner, MigrationScope
from threetears.scheduled_jobs import JobTrigger


class _RecordingStore:
    """keeps every statement a migration function executes."""

    def __init__(self) -> None:
        self.executed: list[str] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append(" ".join(sql.split()))
        return "OK"


class TestRequestTablesMigration:
    """the request tables are their own migration package, placed in the scope the consumer picks."""

    def test_registers_in_either_scope(self) -> None:
        agent = register_requests(MigrationRunner())
        assert agent.name == "conversation_requests" and agent.scope is MigrationScope.AGENT
        assert agent.depends_on == ()
        platform = register_requests(MigrationRunner(), scope=MigrationScope.PLATFORM)
        assert platform.scope is MigrationScope.PLATFORM
        assert set(platform.versions) == {1, 2, 3}

    @pytest.mark.asyncio
    async def test_v002_adds_the_life_columns_idempotently(self) -> None:
        store = _RecordingStore()
        await register_requests(MigrationRunner()).versions[2](store)  # type: ignore[arg-type]
        assert store.executed and all("ADD COLUMN IF NOT EXISTS" in sql for sql in store.executed)
        joined = "\n".join(store.executed)
        for column in ("revision", "closers", "closed_by", "date_closed", "close_note"):
            assert f"conversation_requests ADD COLUMN IF NOT EXISTS {column} " in joined
        assert "conversation_request_answers ADD COLUMN IF NOT EXISTS revision " in joined
        assert "conversation_request_answers ADD COLUMN IF NOT EXISTS details " in joined

    @pytest.mark.asyncio
    async def test_v003_adds_the_listing_indexes_idempotently(self) -> None:
        store = _RecordingStore()
        await register_requests(MigrationRunner()).versions[3](store)  # type: ignore[arg-type]
        assert store.executed and all("CREATE INDEX IF NOT EXISTS" in sql for sql in store.executed)
        joined = "\n".join(store.executed)
        for index in (
            "idx_conv_requests_addressed",
            "idx_conv_request_deliveries_pending",
            "idx_conv_request_deliveries_unread",
        ):
            assert index in joined

    @pytest.mark.asyncio
    async def test_creates_three_tables_idempotently_and_unqualified(self) -> None:
        store = _RecordingStore()
        await register_requests(MigrationRunner()).versions[1](store)  # type: ignore[arg-type]
        creates = [sql for sql in store.executed if "CREATE " in sql]
        assert len(creates) == 6
        assert all("IF NOT EXISTS" in sql for sql in creates)
        joined = "\n".join(store.executed)
        for table in ("conversation_requests", "conversation_request_answers", "conversation_request_deliveries"):
            assert f"CREATE TABLE IF NOT EXISTS {table} (" in joined
        assert "PRIMARY KEY (customer_id, request_id)" in joined
        assert "PRIMARY KEY (customer_id, request_id, answer_id)" in joined
        assert "PRIMARY KEY (customer_id, request_id, recipient)" in joined
        assert "REFERENCES" not in joined

    @pytest.mark.asyncio
    async def test_the_collections_declare_every_created_column(self) -> None:
        store = _RecordingStore()
        package = register_requests(MigrationRunner())
        for version in sorted(package.versions):
            await package.versions[version](store)  # type: ignore[arg-type]
        joined = "\n".join(store.executed)
        for collection in (ConversationRequestsCollection, RequestAnswersCollection, RequestDeliveriesCollection):
            for column in collection.schema.columns:
                assert f" {column.name} " in joined, column.name


class TestConversationYolo:
    """the switch is stored with the conversation: who turned it on, and when."""

    def test_on_and_off(self) -> None:
        conversation = Conversation({"conversation_id": uuid7(), "agent_id": uuid7()})
        assert not conversation.yolo.on
        owner = Address.user(uuid7())
        conversation.turn_yolo_on(owner)
        assert conversation.yolo.on and conversation.yolo.by == owner
        assert conversation.yolo_since is not None
        conversation.turn_yolo_off()
        assert conversation.yolo_by is None and conversation.yolo_since is None
        assert not conversation.yolo.on


class TestExpiryDispatch:
    """a scheduled timeout fire settles the request through the broker and hands back its resume value."""

    @pytest.mark.asyncio
    async def test_fire_expires_and_reports(self) -> None:
        now = [datetime(2026, 11, 24, tzinfo=UTC)]
        broker = RequestBroker(
            store=MemoryRequestStore(),
            resolver=StaticAddressResolver(),
            verifier=SessionVerifier(),
            clock=lambda: now[0],
        )
        customer = uuid7()
        request = await broker.record(
            NewRequest(
                customer_id=customer,
                kind=RequestKind.QUESTION,
                asker=Address.agent(uuid7()),
                to=[Address.user(uuid7())],
                expires_at=now[0] + timedelta(hours=1),
                interrupt_id="q",
            )
        )
        seen: list[Any] = []

        async def on_expired(result: Any) -> None:
            seen.append(result.resume)

        dispatch = expiry_dispatch(broker, on_expired)
        trigger = JobTrigger(
            job_id=uuid7(),
            partition_key=customer,
            kind=EXPIRY_JOB_KIND,
            schedule_type="once",
            fired_at=now[0],
            scheduled_fire_at=now[0],
            payload=expiry_job_payload(request),
        )
        early = await dispatch(trigger, uuid7())
        assert early.status == "failed" and early.error == "not_due"
        now[0] += timedelta(hours=2)
        fired = await dispatch(trigger, uuid7())
        assert fired.status == "succeeded"
        assert seen == [{"q": {"request_id": str(request.request_id), "status": "expired", "answers": []}}]
        stored = await broker.get(customer, request.request_id)
        assert stored is not None and stored.status is RequestStatus.EXPIRED


class TestWireBodies:
    """the widened bodies still read what older senders send, and refuse identity a body may not carry."""

    def test_the_old_record_body_still_reads(self) -> None:
        body = RequestRecordBody.model_validate(
            {
                "identity_token": "t",
                "correlation_id": str(uuid7()),
                "conversation_id": str(uuid7()),
                "tools": [{"name": "pentest.zap", "version": "1"}],
                "interrupt_id": None,
                "prompt": "Approve?",
                "a_field_from_a_newer_sender": 1,
            }
        )
        assert body.kind == "approval" and body.tools[0].name == "pentest.zap"

    def test_identity_cannot_ride_the_body(self) -> None:
        with pytest.raises(ValidationError):
            RequestRecordBody.model_validate(
                {
                    "identity_token": "t",
                    "correlation_id": str(uuid7()),
                    "conversation_id": str(uuid7()),
                    "customer_id": str(uuid7()),
                }
            )

    def test_the_old_resolve_body_still_reads(self) -> None:
        body = RequestResolveBody.model_validate(
            {
                "correlation_id": str(uuid7()),
                "conversation_id": str(uuid7()),
                "agent_id": str(uuid7()),
                "reply_text": "approve",
            }
        )
        assert body.request_id is None and body.reply_text == "approve"


class TestWordsAndShapes:
    """typed words read strictly; an answer must fit its shape."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [("Approve.", True), ("ok, go", True), ("no!", False), ("yes no", None), ("maybe", None), ("", None)],
    )
    def test_read_yes_no(self, text: str, expected: bool | None) -> None:
        assert read_yes_no(text) is expected

    def test_shapes(self) -> None:
        pick = AnswerShape(type=AnswerShapeType.PICK, choices=("a", "b", "c"), min_picks=1, max_picks=2)
        assert pick.check_value(["a", "c"]) == ["a", "c"]
        with pytest.raises(RequestRefused, match="answer_does_not_fit"):
            pick.check_value(["a", "b", "c"])
        with pytest.raises(RequestRefused, match="bad_answer_shape"):
            AnswerShape(type=AnswerShapeType.CHOOSE_ONE, choices=("only",))
        text = AnswerShape(type=AnswerShapeType.TEXT, max_length=3)
        assert text.check_value("  hello ") == "hel"
        assert AnswerShape.from_json(pick.to_json()) == pick
