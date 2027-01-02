"""
the pieces around the broker: the request tables' migration, a conversation's yolo switch, the
timeout dispatch, the NATS bodies, typed words and answer shapes.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid7

import pytest

from threetears.conversations import Conversation
from threetears.conversations.requests import (
    Address,
    AnswerShape,
    AnswerShapeType,
    ConversationRequestsCollection,
    RequestAnswersCollection,
    RequestDeliveriesCollection,
    RequestRefused,
    read_yes_no,
    register_requests,
)
from threetears.core.data.migrations import MigrationRunner, MigrationScope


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
        assert set(platform.versions) == {1, 2, 3, 4, 5, 6, 7, 8}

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
    async def test_v004_adds_the_dedupe_key_and_its_pending_unique_index_idempotently(self) -> None:
        store = _RecordingStore()
        await register_requests(MigrationRunner()).versions[4](store)  # type: ignore[arg-type]
        assert store.executed == [
            "ALTER TABLE conversation_requests ADD COLUMN IF NOT EXISTS dedupe_key TEXT",
            store.executed[1],
        ]
        index = store.executed[1]
        assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_conv_requests_pending_dedupe" in index
        assert index.endswith(
            "ON conversation_requests (customer_id, dedupe_key) WHERE status = 'pending' AND dedupe_key IS NOT NULL"
        )

    @pytest.mark.asyncio
    async def test_v005_builds_the_unclosed_key_index_before_dropping_v004s(self) -> None:
        store = _RecordingStore()
        await register_requests(MigrationRunner()).versions[5](store)  # type: ignore[arg-type]
        build, drop = store.executed
        assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_conv_requests_unclosed_dedupe" in build
        assert build.endswith(
            "ON conversation_requests (customer_id, dedupe_key)"
            " WHERE status = 'pending' AND dedupe_key IS NOT NULL AND closed_by IS NULL"
        )
        assert drop == "DROP INDEX IF EXISTS uq_conv_requests_pending_dedupe"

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


class TestWordsAndShapes:
    """typed words read strictly; an answer must fit its shape."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [("Approve.", True), ("ok, go", True), ("no!", False), ("yes no", None), ("maybe", None), ("", None)],
    )
    def test_read_yes_no(self, text: str, expected: bool | None) -> None:
        assert read_yes_no(text) is expected

    @pytest.mark.parametrize(
        "text",
        [
            "don't run it",
            "do not proceed",
            "not yes",
            "not ok",
            "never run that",
            "yes, but only if the tests pass",
            "Yes, but not today",
            "run it after that",
            "run it on staging",
            "don't stop",
            "you run it",
            "do you approve this",
            "you approve it, thank you",
            "after all that, run it",
            "ok?",
            "run it?",
            "go ahead? no",
            "please",
            "do it",
        ],
    )
    def test_a_negation_a_condition_or_a_question_is_unclear(self, text: str) -> None:
        """a yes-word among other words was taken for a yes: a refusal approved what it refused."""
        assert read_yes_no(text) is None

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Go ahead, please!", True),
            ("yes, do it now. Thank you", True),
            ("ok, go ahead and run it", True),
            ("yes after all", True),
            ("Yes, after all.", True),
            ("thank you, approved", True),
            ("no, thanks", False),
            ("stop it now", False),
            ("No... cancel that.", False),
        ],
    )
    def test_politeness_changes_nothing(self, text: str, expected: bool) -> None:
        assert read_yes_no(text) is expected

    def test_shapes(self) -> None:
        pick = AnswerShape(type=AnswerShapeType.PICK, choices=("a", "b", "c"), min_picks=1, max_picks=2)
        assert pick.check_value(["a", "c"]) == ["a", "c"]
        with pytest.raises(RequestRefused, match="answer_does_not_fit"):
            pick.check_value(["a", "b", "c"])
        with pytest.raises(RequestRefused, match="bad_answer_shape"):
            AnswerShape(type=AnswerShapeType.CHOOSE_ONE, choices=("only",))
        text = AnswerShape(type=AnswerShapeType.TEXT, max_length=3)
        assert text.check_value("  hel ") == "hel"
        with pytest.raises(RequestRefused, match="answer_too_long"):  # never cut: nobody would know what was left out
            text.check_value("hell")
        assert AnswerShape.from_json(pick.to_json()) == pick
