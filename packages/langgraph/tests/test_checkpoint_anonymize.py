"""anonymizing a thread's stored checkpoints in place, for person erasure.

erasure keeps the conversation: every checkpoint, every pending write, every id and the
text of every message stay. what it changes is each stored field that identifies the
person -- a human message's ``name`` (the chat display name) and the turn metadata keys
in :data:`IDENTIFYING_METADATA_KEYS` -- which take :data:`ANONYMIZED_MARKER`.

the storage here is a real SQL engine (stdlib SQLite, in memory) running the saver's own
statements, and the blobs are written and read by the saver's own serializer, so a graph
built on the saver genuinely stores, reloads and resumes across the rewrite.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import re
import sqlite3
import time
from concurrent.futures.process import BrokenProcessPool
from typing import Annotated, Any, ClassVar, TypedDict
from uuid import UUID, uuid4

import pytest
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command, interrupt

from threetears.core.keyed import Dialect
from threetears.core.testing.calibrate import bare_loop_lateness, budget_problem
from threetears.core.testing.loop_lateness import HostTicker, Tick, trusted
from threetears.observe.erasure import ANONYMIZED_MARKER
from threetears.langgraph import anonymize_workers
from threetears.langgraph import (
    IDENTIFYING_METADATA_KEYS,
    KEPT_METADATA_KEYS,
    METADATA_CHANNEL,
    AsyncQueryExecutor,
    CheckpointAnonymization,
    CheckpointL1Cache,
    CheckpointL2Cache,
    CheckpointL2PrefixCache,
    CheckpointScope,
    MetadataKeyClassification,
    ThreeTierCheckpointSaver,
    anonymize_checkpoint_value,
    declare_identifying_metadata_keys,
    declare_kept_metadata_keys,
    merge_metadata,
    metadata_key_classification,
    unclassified_metadata_keys,
)
from threetears.langgraph.anonymize_workers import ANONYMIZE_WORKERS, anonymize_blobs, close_anonymize_workers
from threetears.langgraph.serde import UUIDSafeSerializer
from packages.core.tests.copy_workers_support import as_the_pool

_UNSCOPED = CheckpointScope.unscoped(reason="tests drive a single-tenant saver")
_THREAD = "thread-erase"
_OTHER_THREAD = "thread-keep"
_NAME = "Alice Liddell"
_EXTERNAL_ID = "U0ALICE"
_CONTENT = "please summarise the Q3 numbers for the board"

#: the checkpoint tables as the saver's v001 migration declares them, in SQLite's dialect.
_DDL = (
    "CREATE TABLE checkpoints (thread_id VARCHAR(255) NOT NULL, checkpoint_ns VARCHAR(255) NOT NULL DEFAULT '', "
    "checkpoint_id VARCHAR(255) NOT NULL, parent_checkpoint_id VARCHAR(255), type VARCHAR(255), "
    "checkpoint BLOB NOT NULL, metadata_ BLOB, PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id))",
    "CREATE TABLE checkpoint_writes (thread_id VARCHAR(255) NOT NULL, checkpoint_ns VARCHAR(255) NOT NULL "
    "DEFAULT '', checkpoint_id VARCHAR(255) NOT NULL, task_id VARCHAR(255) NOT NULL, task_path VARCHAR(255) "
    "NOT NULL DEFAULT '', idx INTEGER NOT NULL, channel VARCHAR(255) NOT NULL, type VARCHAR(255), blob BLOB "
    "NOT NULL, PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx))",
)

_PLACEHOLDER = re.compile(r"\$(\d+)")
#: a PostgreSQL cast (``$3::integer``), which SQLite does not spell: it compares by the column's own affinity
_CAST = re.compile(r"::\w+")


class SqliteQueryExecutor(AsyncQueryExecutor):
    """the saver's executor protocol over an in-memory SQLite database.

    ``$n`` placeholders become SQLite's ``?n`` and ``::type`` casts drop; everything else is the saver's own SQL,
    run by a real engine, so a statement the saver gets wrong fails here as it would on
    a server. It names its dialect as PostgreSQL's (the keyed pages' row comparison past a
    cursor, which SQLite reads the same), so a page is never asked the server's version.
    """

    sql_dialect = Dialect.POSTGRES

    def __init__(self) -> None:
        """create the database and the two checkpoint tables.

        :return: nothing
        :rtype: None
        """
        # any thread may use it, one at a time: the real-sized tests fill it on a thread (their setup, off the loop
        # the loop-stall guard watches), then the saver reads and writes it on the loop; never both at once
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        for statement in _DDL:
            self.db.execute(statement)
        self.statements: list[str] = []

    def _run(self, query: str, args: tuple[object, ...]) -> sqlite3.Cursor:
        """run one statement.

        :param query: the saver's SQL
        :ptype query: str
        :param args: its parameters
        :ptype args: tuple[object, ...]
        :return: the cursor
        :rtype: sqlite3.Cursor
        """
        self.statements.append(query)
        return self.db.execute(_CAST.sub("", _PLACEHOLDER.sub(r"?\1", query)), args)

    async def fetch(self, query: str, *args: object) -> list[dict[str, Any]]:
        """
        :param query: SQL
        :ptype query: str
        :param args: parameters
        :ptype args: object
        :return: every row, as dicts
        :rtype: list[dict[str, Any]]
        """
        return [dict(row) for row in self._run(query, args).fetchall()]

    async def fetchrow(self, query: str, *args: object) -> dict[str, Any] | None:
        """
        :param query: SQL
        :ptype query: str
        :param args: parameters
        :ptype args: object
        :return: the first row, or None
        :rtype: dict[str, Any] | None
        """
        row = self._run(query, args).fetchone()
        return dict(row) if row is not None else None

    async def execute(self, query: str, *args: object) -> str:
        """
        :param query: SQL
        :ptype query: str
        :param args: parameters
        :ptype args: object
        :return: an asyncpg-shaped status tag
        :rtype: str
        """
        cursor = self._run(query, args)
        self.db.commit()
        return f"UPDATE {cursor.rowcount}"

    def blobs(self) -> list[bytes]:
        """every stored checkpoint, metadata and pending-write blob, for a leak scan.

        :return: the raw blobs
        :rtype: list[bytes]
        """
        found: list[bytes] = []
        for row in self.db.execute("SELECT checkpoint, metadata_ FROM checkpoints"):
            found.extend(bytes(value) for value in row if value is not None)
        found.extend(bytes(row[0]) for row in self.db.execute("SELECT blob FROM checkpoint_writes"))
        return found


class DictL1Cache(CheckpointL1Cache):
    """a pod-local L1 over a dict, keyed as the protocol keys it."""

    def __init__(self) -> None:
        """start empty.

        :return: nothing
        :rtype: None
        """
        self.store: dict[tuple[str, str], bytes] = {}

    async def get(self, thread_id: str, checkpoint_ns: str) -> bytes | None:
        """
        :param thread_id: thread
        :ptype thread_id: str
        :param checkpoint_ns: namespace
        :ptype checkpoint_ns: str
        :return: the cached bundle, or None
        :rtype: bytes | None
        """
        return self.store.get((thread_id, checkpoint_ns))

    async def put(self, thread_id: str, checkpoint_ns: str, data: bytes) -> None:
        """
        :param thread_id: thread
        :ptype thread_id: str
        :param checkpoint_ns: namespace
        :ptype checkpoint_ns: str
        :param data: bundle
        :ptype data: bytes
        """
        self.store[(thread_id, checkpoint_ns)] = data

    async def delete(self, thread_id: str) -> None:
        """
        :param thread_id: thread whose every namespace is dropped
        :ptype thread_id: str
        """
        for key in [key for key in self.store if key[0] == thread_id]:
            del self.store[key]


class SweepingL2Cache(CheckpointL2Cache, CheckpointL2PrefixCache):
    """a shared L2 over a dict, with the optional prefix sweep."""

    def __init__(self) -> None:
        """start empty.

        :return: nothing
        :rtype: None
        """
        self.store: dict[tuple[str, str], bytes] = {}

    async def get(self, bucket: str, key: str) -> bytes | None:
        """
        :param bucket: bucket
        :ptype bucket: str
        :param key: key
        :ptype key: str
        :return: value, or None
        :rtype: bytes | None
        """
        return self.store.get((bucket, key))

    async def put(self, bucket: str, key: str, value: bytes) -> None:
        """
        :param bucket: bucket
        :ptype bucket: str
        :param key: key
        :ptype key: str
        :param value: value
        :ptype value: bytes
        """
        self.store[(bucket, key)] = value

    async def delete(self, bucket: str, key: str) -> None:
        """
        :param bucket: bucket
        :ptype bucket: str
        :param key: key
        :ptype key: str
        """
        self.store.pop((bucket, key), None)

    async def delete_prefix(self, bucket: str, prefix: str) -> None:
        """
        :param bucket: bucket
        :ptype bucket: str
        :param prefix: key prefix
        :ptype prefix: str
        """
        for key in [key for key in self.store if key[0] == bucket and key[1].startswith(prefix)]:
            del self.store[key]


class ExactKeyL2Cache(CheckpointL2Cache):
    """a shared L2 with only exact-key deletes, the shape most adapters have."""

    def __init__(self) -> None:
        """start empty.

        :return: nothing
        :rtype: None
        """
        self.store: dict[tuple[str, str], bytes] = {}

    async def get(self, bucket: str, key: str) -> bytes | None:
        """
        :param bucket: bucket
        :ptype bucket: str
        :param key: key
        :ptype key: str
        :return: value, or None
        :rtype: bytes | None
        """
        return self.store.get((bucket, key))

    async def put(self, bucket: str, key: str, value: bytes) -> None:
        """
        :param bucket: bucket
        :ptype bucket: str
        :param key: key
        :ptype key: str
        :param value: value
        :ptype value: bytes
        """
        self.store[(bucket, key)] = value

    async def delete(self, bucket: str, key: str) -> None:
        """
        :param bucket: bucket
        :ptype bucket: str
        :param key: key
        :ptype key: str
        """
        self.store.pop((bucket, key), None)


class ChatState(TypedDict):
    """the shape an agent graph's state has: messages plus the merged metadata channel."""

    messages: Annotated[list[AnyMessage], add_messages]
    metadata: Annotated[dict[str, Any], merge_metadata]


def _reply(state: ChatState) -> dict[str, Any]:
    """
    answer the last message, reading its text.

    :param state: graph state
    :ptype state: ChatState
    :return: the reply update
    :rtype: dict[str, Any]
    """
    return {"messages": [AIMessage(content=f"noted: {state['messages'][-1].content}")]}


def _approve(state: ChatState) -> dict[str, Any]:
    """
    pause for a human decision, then record it.

    :param state: graph state
    :ptype state: ChatState
    :return: the decision update
    :rtype: dict[str, Any]
    """
    decision = interrupt({"question": "send it?", "channel": state["metadata"].get("channel_ref")})
    return {"messages": [AIMessage(content=f"decision: {decision}")]}


def _graph(saver: ThreeTierCheckpointSaver, *, pause: bool = False) -> Any:
    """
    compile a two-node chat graph on the saver.

    :param saver: the checkpoint saver
    :ptype saver: ThreeTierCheckpointSaver
    :param pause: whether the second node interrupts for approval
    :ptype pause: bool
    :return: the compiled graph
    :rtype: Any
    """
    builder = StateGraph(ChatState)
    builder.add_node("reply", _reply)
    builder.add_edge(START, "reply")
    if pause:
        builder.add_node("approve", _approve)
        builder.add_edge("reply", "approve")
        builder.add_edge("approve", END)
    else:
        builder.add_edge("reply", END)
    return builder.compile(checkpointer=saver)


def _turn(content: str = _CONTENT) -> ChatState:
    """
    one channel turn as the SDK hands it to the graph.

    :param content: the message text
    :ptype content: str
    :return: the graph input
    :rtype: ChatState
    """
    return {
        "messages": [HumanMessage(content=content, name=_NAME)],
        "metadata": {
            "external_user_name": _NAME,
            "external_user_id": _EXTERNAL_ID,
            "channel_ref": "C0CHANNEL",
            "workspace_ref": "T0WORKSPACE",
            "surfaced_memory_ids": ["m-1", "m-2"],
        },
    }


def _config(thread: str = _THREAD) -> RunnableConfig:
    """
    :param thread: thread id
    :ptype thread: str
    :return: the run config for it
    :rtype: RunnableConfig
    """
    return {"configurable": {"thread_id": thread}}


def _leaks(executor: SqliteQueryExecutor) -> bool:
    """
    whether any stored blob still carries the person's name or external id.

    :param executor: the database
    :ptype executor: SqliteQueryExecutor
    :return: ``True`` when an identifying value survives anywhere in storage
    :rtype: bool
    """
    return any(_NAME.encode() in blob or _EXTERNAL_ID.encode() in blob for blob in executor.blobs())


@pytest.fixture()
def executor() -> SqliteQueryExecutor:
    """
    :return: a fresh database
    :rtype: SqliteQueryExecutor
    """
    return SqliteQueryExecutor()


class TestTheRule:
    """which fields identify the person: named in one place, applied everywhere a value can sit."""

    def test_the_identifying_metadata_keys_are_the_sender_identity_keys(self) -> None:
        """the channel router's two sender keys; channel and workspace references are not a person."""
        assert IDENTIFYING_METADATA_KEYS == frozenset({"external_user_name", "external_user_id"})

    def test_a_human_messages_name_is_anonymized_and_nothing_else_about_it(self) -> None:
        """content, id and type survive; only the display name changes."""
        message = HumanMessage(content=_CONTENT, name=_NAME, id="msg-1")

        (rewritten,) = anonymize_checkpoint_value([message])

        assert rewritten.name == ANONYMIZED_MARKER
        assert rewritten.content == _CONTENT
        assert rewritten.id == "msg-1"
        assert type(rewritten) is HumanMessage

    def test_an_ai_messages_name_is_the_agent_not_a_person(self) -> None:
        """only a human message carries the sender's name."""
        message = AIMessage(content="hi", name="support-agent", id="msg-2")

        assert anonymize_checkpoint_value(message) is message

    def test_identifying_keys_are_found_at_any_depth(self) -> None:
        """the metadata channel, the ``__start__`` input and a pending write all nest it differently."""
        value = {"__start__": {"metadata": {"external_user_id": _EXTERNAL_ID, "channel_ref": "C1"}}}

        assert anonymize_checkpoint_value(value) == {
            "__start__": {"metadata": {"external_user_id": ANONYMIZED_MARKER, "channel_ref": "C1"}}
        }

    def test_an_unknown_metadata_key_is_kept(self) -> None:
        """the metadata channel is working state the graph reads on resume; only named identity is changed."""
        value = {"surfaced_memory_ids": ["m-1"], "governed_knowledge_block": "text"}

        assert anonymize_checkpoint_value(value) == value

    def test_every_key_the_turn_fixture_carries_is_classified(self) -> None:
        """the fixture's turn metadata is fully classified, so a report from it means a new key."""
        assert set(_turn()["metadata"]) <= IDENTIFYING_METADATA_KEYS | KEPT_METADATA_KEYS
        assert not IDENTIFYING_METADATA_KEYS & KEPT_METADATA_KEYS, "a key cannot be both identifying and kept"

    def test_an_unclassified_turn_metadata_key_is_named_wherever_the_metadata_sits(self) -> None:
        """the metadata channel, the ``__start__`` input and a checkpoint's writes all nest it differently."""
        metadata = {"external_user_id": _EXTERNAL_ID, "channel_ref": "C1", "sender_email": "a@example.com"}
        checkpoint = {"channel_values": {"metadata": metadata, "messages": []}}
        start_input = {"__start__": {"metadata": metadata}}

        assert unclassified_metadata_keys(checkpoint) == {"sender_email"}
        assert unclassified_metadata_keys(start_input) == {"sender_email"}
        assert unclassified_metadata_keys(metadata, is_metadata=True) == {"sender_email"}

    def test_keys_outside_turn_metadata_are_not_reported(self) -> None:
        """a graph's own state keys, and keys nested under a classified metadata key, are not turn metadata."""
        value = {
            "channel_values": {
                "messages": [HumanMessage(content="x", name=_NAME)],
                "summary": {"anything": 1},
                "metadata": {"knowledge_injected_entries": [{"scope": "customer"}], "channel_ref": "C1"},
            }
        }

        assert unclassified_metadata_keys(value) == frozenset()
        assert unclassified_metadata_keys({"sender_email": "a@example.com"}) == frozenset()

    def test_none_stays_none(self) -> None:
        """a message with no name, and a metadata key holding None, carry nothing to anonymize."""
        message = HumanMessage(content="x")

        assert anonymize_checkpoint_value(message) is message
        assert anonymize_checkpoint_value({"external_user_name": None}) == {"external_user_name": None}

    def test_the_rule_is_idempotent(self) -> None:
        """a second pass changes nothing and returns the very objects it was given."""
        once = anonymize_checkpoint_value(
            {"messages": [HumanMessage(content="x", name=_NAME)], "external_user_id": "U"}
        )

        twice = anonymize_checkpoint_value(once)

        assert twice == once


class TestAnonymizingAThread:
    """the saver rewrites every stored blob of the named threads, and only theirs."""

    async def test_no_identifying_value_survives_in_storage(self, executor: SqliteQueryExecutor) -> None:
        """a byte scan of every checkpoint, metadata and write blob finds neither name nor external id."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        await _graph(saver).ainvoke(_turn(), _config())
        assert _leaks(executor)

        result = await saver.aanonymize_threads([_THREAD])

        assert not _leaks(executor)
        assert isinstance(result, CheckpointAnonymization)
        assert result.threads == 1
        assert result.checkpoints_rewritten > 0
        assert result.writes_rewritten > 0
        assert result.l2_prefix_swept is None, "no L2, so there was nothing to sweep"

    async def test_a_fully_classified_thread_reports_no_unclassified_key(self, executor: SqliteQueryExecutor) -> None:
        """a clean result must be earned: every key the turn carried is classified."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        await _graph(saver).ainvoke(_turn(), _config())

        result = await saver.aanonymize_threads([_THREAD])

        assert result.unclassified_metadata_keys == ()

    async def test_a_key_no_rule_classifies_is_reported_and_its_value_kept(self, executor: SqliteQueryExecutor) -> None:
        """a producer that starts sending a new sender field is told at erasure time, not never.

        the value is kept -- the rule changes only what it names -- so the report is the only
        thing standing between the operator and a false "complete".
        """
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        turn = _turn()
        turn["metadata"] = {**turn["metadata"], "sender_email": "alice@example.com"}
        await _graph(saver).ainvoke(turn, _config())

        result = await saver.aanonymize_threads([_THREAD])

        assert result.unclassified_metadata_keys == ("sender_email",)
        assert not result.unreadable
        assert any(b"alice@example.com" in blob for blob in executor.blobs()), "an unclassified value is kept"
        assert not _leaks(executor), "the classified identifying keys are still anonymized"

    async def test_a_key_only_a_pending_metadata_write_carries_is_reported(self, executor: SqliteQueryExecutor) -> None:
        """a pending write's whole value is turn metadata when it was written to the metadata channel.

        a write's blob is the bare mapping a node returned under ``metadata``, with no
        ``metadata`` key around it, so only the row's channel says it is turn metadata. here a
        node adds a key in the same step as a sibling that interrupts: its write is stored as a
        pending write and reaches no checkpoint, so the report can come from nowhere else.
        """
        pending_key = "sender_phone"

        def tag(state: ChatState) -> dict[str, Any]:
            """
            add a sender field to the turn metadata.

            :param state: graph state
            :ptype state: ChatState
            :return: the metadata update
            :rtype: dict[str, Any]
            """
            del state
            return {METADATA_CHANNEL: {pending_key: "+15550100"}}

        builder = StateGraph(ChatState)
        builder.add_node("tag", tag)
        builder.add_node("approve", _approve)
        builder.add_edge(START, "tag")
        builder.add_edge(START, "approve")
        builder.add_edge("tag", END)
        builder.add_edge("approve", END)
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        await builder.compile(checkpointer=saver).ainvoke(_turn(), _config())
        metadata_writes = [
            bytes(row[0])
            for row in executor.db.execute("SELECT blob FROM checkpoint_writes WHERE channel = ?", (METADATA_CHANNEL,))
        ]
        checkpoint_blobs = [
            bytes(value)
            for row in executor.db.execute("SELECT checkpoint, metadata_ FROM checkpoints")
            for value in row
            if value is not None
        ]
        assert any(pending_key.encode() in blob for blob in metadata_writes), "the fixture stored no pending write"
        assert not any(pending_key.encode() in blob for blob in checkpoint_blobs), "the key must be in no checkpoint"

        result = await saver.aanonymize_threads([_THREAD])

        assert result.unclassified_metadata_keys == (pending_key,)

    async def test_the_graph_loads_with_content_and_ids_intact(self, executor: SqliteQueryExecutor) -> None:
        """the state reloads through the real serializer: text and ids unchanged, identity masked."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        graph = _graph(saver)
        await graph.ainvoke(_turn(), _config())
        before = await graph.aget_state(_config())
        checkpoint_ids_before = [row[0] for row in executor.db.execute("SELECT checkpoint_id FROM checkpoints")]

        await saver.aanonymize_threads([_THREAD])
        after = await graph.aget_state(_config())

        human_before, ai_before = before.values["messages"]
        human_after, ai_after = after.values["messages"]
        assert human_after.name == ANONYMIZED_MARKER
        assert human_after.content == human_before.content == _CONTENT
        assert human_after.id == human_before.id
        assert ai_after == ai_before
        assert after.values["metadata"] == {
            **before.values["metadata"],
            "external_user_name": ANONYMIZED_MARKER,
            "external_user_id": ANONYMIZED_MARKER,
        }
        assert after.config["configurable"]["checkpoint_id"] == before.config["configurable"]["checkpoint_id"]
        assert [row[0] for row in executor.db.execute("SELECT checkpoint_id FROM checkpoints")] == checkpoint_ids_before

    async def test_the_graph_continues_after_anonymization(self, executor: SqliteQueryExecutor) -> None:
        """a later turn appends to the anonymized history and checkpoints normally."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        graph = _graph(saver)
        await graph.ainvoke(_turn(), _config())
        await saver.aanonymize_threads([_THREAD])

        state = await graph.ainvoke({"messages": [HumanMessage(content="and Q4?")]}, _config())

        assert [message.content for message in state["messages"]] == [
            _CONTENT,
            f"noted: {_CONTENT}",
            "and Q4?",
            "noted: and Q4?",
        ]
        assert state["messages"][0].name == ANONYMIZED_MARKER

    async def test_an_interrupted_graph_resumes_after_anonymization(self, executor: SqliteQueryExecutor) -> None:
        """pending writes (the interrupt among them) are rewritten and still drive the resume."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        graph = _graph(saver, pause=True)
        await graph.ainvoke(_turn(), _config())
        assert (await graph.aget_state(_config())).interrupts

        await saver.aanonymize_threads([_THREAD])
        assert not _leaks(executor)
        state = await graph.ainvoke(Command(resume="approve"), _config())

        assert state["messages"][-1].content == "decision: approve"

    async def test_a_second_run_rewrites_nothing(self, executor: SqliteQueryExecutor) -> None:
        """idempotent: the stored bytes after two runs equal those after one, and the second reports no rewrites."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        await _graph(saver).ainvoke(_turn(), _config())
        await saver.aanonymize_threads([_THREAD])
        after_one = sorted(executor.blobs())

        second = await saver.aanonymize_threads([_THREAD])

        assert sorted(executor.blobs()) == after_one
        assert (second.checkpoints_rewritten, second.writes_rewritten) == (0, 0)

    async def test_other_threads_are_untouched(self, executor: SqliteQueryExecutor) -> None:
        """only the named threads are rewritten."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        graph = _graph(saver)
        await graph.ainvoke(_turn(), _config())
        await graph.ainvoke(_turn(), _config(_OTHER_THREAD))

        await saver.aanonymize_threads([_THREAD])

        kept = await graph.aget_state(_config(_OTHER_THREAD))
        assert kept.values["messages"][0].name == _NAME
        assert kept.values["metadata"]["external_user_id"] == _EXTERNAL_ID

    async def test_small_batches_reach_every_row(self, executor: SqliteQueryExecutor) -> None:
        """paging by a batch smaller than the thread still rewrites every checkpoint and write."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        graph = _graph(saver)
        for content in ("one", "two", "three"):
            await graph.ainvoke(_turn(content), _config())

        await saver.aanonymize_threads([_THREAD], batch_size=1)

        assert not _leaks(executor)

    async def test_a_customer_scoped_saver_rewrites_its_own_keyspace(self, executor: SqliteQueryExecutor) -> None:
        """the customer prefix is folded into the key exactly as every other path folds it."""
        customer = UUID("11111111-1111-1111-1111-111111111111")
        saver = ThreeTierCheckpointSaver(executor, scope=CheckpointScope.for_customer(customer))
        await _graph(saver).ainvoke(_turn(), _config())

        await saver.aanonymize_threads([_THREAD])

        assert not _leaks(executor)

    async def test_a_bare_string_is_refused_before_any_statement(self, executor: SqliteQueryExecutor) -> None:
        """``aanonymize_threads("t-1")`` would iterate characters and rewrite nothing the caller meant."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)

        with pytest.raises(TypeError, match="bare string"):
            await saver.aanonymize_threads(_THREAD)

        assert executor.statements == []

    @pytest.mark.parametrize("batch_size", [0, -1])
    async def test_a_nonsensical_batch_is_refused(self, executor: SqliteQueryExecutor, batch_size: int) -> None:
        """a batch of nothing would page forever.

        :param batch_size: the refused size
        :ptype batch_size: int
        """
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)

        with pytest.raises(ValueError, match="batch_size"):
            await saver.aanonymize_threads([_THREAD], batch_size=batch_size)


class TestTheCachesAreEvicted:
    """a rewritten thread must not keep answering from a cached bundle that still names the person."""

    async def test_l1_and_l2_no_longer_serve_the_old_bundle(self, executor: SqliteQueryExecutor) -> None:
        """after the rewrite, the thread's cached bundles are gone and a read serves the anonymized state."""
        l1 = DictL1Cache()
        l2 = SweepingL2Cache()
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED, l1_cache=l1, l2_cache=l2)
        graph = _graph(saver)
        await graph.ainvoke(_turn(), _config())
        await graph.aget_state(_config())
        assert any(key[0] == _THREAD for key in l1.store)
        assert any(key[1] == _THREAD for key in l2.store)

        result = await saver.aanonymize_threads([_THREAD])

        assert not any(key[0] == _THREAD for key in l1.store)
        assert not any(key[1].startswith(_THREAD) for key in l2.store)
        assert result.l2_prefix_swept is True
        reread = await graph.aget_state(_config())
        assert reread.values["messages"][0].name == ANONYMIZED_MARKER

    async def test_an_l2_that_cannot_sweep_evicts_the_root_key_and_says_so(self, executor: SqliteQueryExecutor) -> None:
        """exact-key only: the root bundle goes, and the result reports the sweep did not happen."""
        l2 = ExactKeyL2Cache()
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED, l2_cache=l2)
        graph = _graph(saver)
        await graph.ainvoke(_turn(), _config())
        await graph.aget_state(_config())
        assert any(key[1] == _THREAD for key in l2.store)

        result = await saver.aanonymize_threads([_THREAD])

        assert not any(key[1] == _THREAD for key in l2.store)
        assert result.l2_prefix_swept is False

    async def test_a_failed_l2_eviction_fails_the_erasure(self, executor: SqliteQueryExecutor) -> None:
        """a shared cache still serving the name is the failure erasure exists to prevent, so it raises."""

        class BrokenL2(SweepingL2Cache):
            """an L2 whose delete fails the way a NATS timeout does."""

            async def delete(self, bucket: str, key: str) -> None:
                """
                :param bucket: bucket
                :ptype bucket: str
                :param key: key
                :ptype key: str
                :raises RuntimeError: always
                """
                raise RuntimeError("nats: timeout")

        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED, l2_cache=BrokenL2())
        await _graph(saver).ainvoke(_turn(), _config())

        with pytest.raises(RuntimeError, match="nats: timeout"):
            await saver.aanonymize_threads([_THREAD])


class _RefusingEncoder(UUIDSafeSerializer):
    """the saver's serializer, but one whose encoder refuses every value."""

    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        """
        :param obj: the value
        :ptype obj: Any
        :return: never
        :rtype: tuple[str, bytes]
        :raises ValueError: always
        """
        raise ValueError("value cannot be encoded")


class _RetaggingEncoder(UUIDSafeSerializer):
    """the saver's serializer, but one that stores a rewrite under another type tag."""

    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        """
        :param obj: the value
        :ptype obj: Any
        :return: the default encoding under the tag ``retagged``
        :rtype: tuple[str, bytes]
        """
        _type, blob = super().dumps_typed(obj)
        return "retagged", blob


class _FaultingRule(UUIDSafeSerializer):
    """the saver's serializer, made in a worker, which breaks one step of the rule there: a fault in the rule,
    raised in the worker the way a bug in it would be."""

    rule: ClassVar[str]
    fault: ClassVar[Exception]

    def __init__(self) -> None:
        """
        :return: nothing
        :rtype: None
        """
        super().__init__()
        if multiprocessing.parent_process() is None:
            return  # made by the test, to hand the saver its class: the rule breaks only where the worker makes it
        fault = self.fault

        def broken(*args: object, **kwargs: object) -> object:
            raise fault

        setattr(anonymize_workers, self.rule, broken)


class _FaultInTheMask(_FaultingRule):
    """the rule's anonymizing walk raises an ``AttributeError``."""

    rule = "anonymize_checkpoint_value"
    fault = AttributeError("'NoneType' object has no attribute 'model_copy'")


class _FaultInTheMessageWalk(_FaultingRule):
    """the rule's anonymizing walk raises a ``TypeError``."""

    rule = "anonymize_checkpoint_value"
    fault = TypeError("unhashable type: 'list'")


class _FaultInTheKeyReport(_FaultingRule):
    """the rule's unclassified-key report raises a ``KeyError``."""

    rule = "unclassified_metadata_keys"
    fault = KeyError("metadata")


class TestAFailedErasureCanBeFound:
    """an erasure over many threads that fails must say where, and a row that can never be
    rewritten must not stop every row after it."""

    async def test_an_undecodable_blob_is_reported_and_every_other_row_still_rewritten(
        self, executor: SqliteQueryExecutor, caplog: pytest.LogCaptureFixture
    ) -> None:
        """a blob that fails to decode fails on every run: failing the run on it stopped the erasure at
        that row forever, and nothing named which thread held it."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        await _graph(saver).ainvoke(_turn(), _config())
        await _graph(saver).ainvoke(_turn(), _config(_OTHER_THREAD))
        bad = executor.db.execute(
            "SELECT checkpoint_ns, checkpoint_id, task_id, idx FROM checkpoint_writes WHERE thread_id = ? "
            "ORDER BY checkpoint_ns, checkpoint_id, task_id, idx LIMIT 1",
            (_THREAD,),
        ).fetchone()
        # 0xc1 is never valid msgpack; the person's name still sits in the bytes after it
        executor.db.execute(
            "UPDATE checkpoint_writes SET blob = ? WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ? "
            "AND task_id = ? AND idx = ?",
            (b"\xc1" + _NAME.encode(), _THREAD, *bad),
        )

        with caplog.at_level("ERROR", logger="threetears.langgraph.checkpoint"):
            result = await saver.aanonymize_threads([_THREAD, _OTHER_THREAD])

        [reported] = result.unreadable
        assert (reported.thread_id, reported.table, reported.column) == (_THREAD, "checkpoint_writes", "blob")
        assert (reported.checkpoint_ns, reported.checkpoint_id, reported.task_id, reported.idx) == tuple(bad)
        assert result.threads == 2 and result.checkpoints_rewritten > 0, "every other row is still rewritten"
        survivors = [blob for blob in executor.blobs() if _NAME.encode() in blob or _EXTERNAL_ID.encode() in blob]
        assert survivors == [b"\xc1" + _NAME.encode()], "only the unreadable blob still holds the name"
        [logged] = [r for r in caplog.records if "cannot be anonymized" in r.getMessage()]
        assert logged.__dict__["extra_data"]["thread_id"] == _THREAD
        assert (
            logged.__dict__["extra_data"]["task_id"] == bad["task_id"]
            and logged.__dict__["extra_data"]["idx"] == bad["idx"]
        )

        again = await saver.aanonymize_threads([_THREAD])
        assert again.unreadable == (reported,), "a rerun names the same row, and only it"
        assert (again.checkpoints_rewritten, again.writes_rewritten) == (0, 0)

    async def test_a_failed_write_names_its_thread_and_stage_and_raises(
        self, executor: SqliteQueryExecutor, caplog: pytest.LogCaptureFixture
    ) -> None:
        """a failure a rerun can cure still raises -- with the thread and stage an operator needs."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        await _graph(saver).ainvoke(_turn(), _config())

        async def refuse(query: str, *args: object) -> str:
            raise sqlite3.OperationalError("database is locked")

        executor.execute = refuse  # type: ignore[method-assign]

        with caplog.at_level("ERROR", logger="threetears.langgraph.checkpoint"):
            with pytest.raises(sqlite3.OperationalError) as raised:
                await saver.aanonymize_threads([_THREAD])

        notes = "\n".join(getattr(raised.value, "__notes__", []))
        assert repr(_THREAD) in notes and "(checkpoints)" in notes
        assert "writing checkpoint ns=" in notes
        [logged] = [r for r in caplog.records if "anonymization failed" in r.getMessage()]
        assert (logged.__dict__["thread_id"], logged.__dict__["stage"]) == (_THREAD, "checkpoints")

    async def test_a_blob_the_serializer_cannot_re_encode_is_reported(
        self, executor: SqliteQueryExecutor, caplog: pytest.LogCaptureFixture
    ) -> None:
        """the encoder is the same serializer boundary as the decoder: its failure is one row reported."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        await _graph(saver).ainvoke(_turn(), _config())
        before = executor.blobs()
        saver.serde = _RefusingEncoder()

        with caplog.at_level("ERROR", logger="threetears.langgraph.checkpoint"):
            result = await saver.aanonymize_threads([_THREAD])

        assert result.unreadable, "every blob the rule changed is reported"
        assert {reported.error_type for reported in result.unreadable} == {"ValueError"}
        assert (result.checkpoints_rewritten, result.writes_rewritten) == (0, 0)
        assert executor.blobs() == before, "a blob that cannot be re-encoded is left as it is"
        assert any("cannot be anonymized" in record.getMessage() for record in caplog.records)

    async def test_a_re_encoding_that_changes_the_serde_type_is_reported(
        self, executor: SqliteQueryExecutor, caplog: pytest.LogCaptureFixture
    ) -> None:
        """a rewrite stored under another type tag would be read back with the wrong decoder."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        await _graph(saver).ainvoke(_turn(), _config())
        before = executor.blobs()
        saver.serde = _RetaggingEncoder()

        with caplog.at_level("ERROR", logger="threetears.langgraph.checkpoint"):
            result = await saver.aanonymize_threads([_THREAD])

        assert result.unreadable, "every blob the rule changed is reported"
        assert {reported.error_type for reported in result.unreadable} == {"ValueError"}
        assert (result.checkpoints_rewritten, result.writes_rewritten) == (0, 0)
        assert executor.blobs() == before, "a blob whose type would change is left as it is"
        logged = [record for record in caplog.records if "change its serde type" in record.getMessage()]
        assert len(logged) == len(result.unreadable)
        assert {record.__dict__["rewritten_type"] for record in logged} == {"retagged"}

    @pytest.mark.parametrize(
        ("rule", "fault"),
        [
            ("anonymize_checkpoint_value", AttributeError("'NoneType' object has no attribute 'model_copy'")),
            ("anonymize_checkpoint_value", TypeError("unhashable type: 'list'")),
            ("unclassified_metadata_keys", KeyError("metadata")),
        ],
    )
    def test_a_fault_in_the_rule_raises_out_of_the_job_instead_of_reporting_the_blob(
        self, executor: SqliteQueryExecutor, monkeypatch: pytest.MonkeyPatch, rule: str, fault: Exception
    ) -> None:
        """a bug in the rule is not an unreadable blob: reporting it would name every row as unreadable
        and hide the bug behind a per-row report. The job a worker runs, run here, raises the rule's own fault."""
        serde = UUIDSafeSerializer()
        blob = serde.dumps_typed({"messages": [HumanMessage(content=_CONTENT, name=_NAME)]})

        def broken(*args: object, **kwargs: object) -> object:
            raise fault

        monkeypatch.setattr(f"threetears.langgraph.anonymize_workers.{rule}", broken)
        classification = metadata_key_classification()

        with pytest.raises(type(fault)) as raised:
            as_the_pool(
                anonymize_blobs, UUIDSafeSerializer, classification.identifying, classification.kept, [(*blob, False)]
            )

        assert raised.value is fault

    @pytest.mark.parametrize("serde", [_FaultInTheMask, _FaultInTheMessageWalk, _FaultInTheKeyReport])
    async def test_a_fault_in_the_rule_raises_instead_of_reporting_the_row(
        self, executor: SqliteQueryExecutor, serde: type[_FaultingRule]
    ) -> None:
        """the same, through the saver: the fault raised in the worker reaches the caller, noted with the thread and
        stage, and no row of the page is written."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        await _graph(saver).ainvoke(_turn(), _config())
        saver.serde = serde()

        try:
            with pytest.raises(type(serde.fault)) as raised:
                await saver.aanonymize_threads([_THREAD])
        finally:
            # the serializer broke the rule in the workers it was made in: start the next test on fresh ones
            await close_anonymize_workers()

        assert raised.value.args == serde.fault.args
        notes = "\n".join(getattr(raised.value, "__notes__", []))
        assert repr(_THREAD) in notes and "(checkpoints)" in notes
        assert _leaks(executor), "nothing was rewritten"


def _fresh_key(stem: str) -> str:
    """
    a turn-metadata key no other test has declared.

    declarations are process-wide and accumulate, so each test declares its own keys.

    :param stem: a readable prefix for the key
    :ptype stem: str
    :return: a key unique to this call
    :rtype: str
    """
    return f"{stem}_{uuid4().hex}"


class TestDeclaredClassification:
    """a consumer classifies the turn-metadata keys it writes, in the process that anonymizes."""

    def test_a_declared_identifying_key_is_masked_at_any_depth(self) -> None:
        """a declared key is anonymized exactly like a built-in identifying one."""
        key = _fresh_key("sender_timezone")
        declare_identifying_metadata_keys([key])
        value = {"__start__": {"metadata": {key: "Europe/Dublin", "channel_ref": "C1"}}}

        assert anonymize_checkpoint_value(value) == {
            "__start__": {"metadata": {key: ANONYMIZED_MARKER, "channel_ref": "C1"}}
        }
        assert unclassified_metadata_keys(value) == frozenset()

    def test_a_declared_kept_key_is_kept_and_not_reported(self) -> None:
        """a routing key a consumer ruled on is neither masked nor reported."""
        key = _fresh_key("scope_ref")
        declare_kept_metadata_keys([key])
        value = {"channel_values": {"metadata": {key: {"customer_id": "c-1"}}}}

        assert anonymize_checkpoint_value(value) is value
        assert unclassified_metadata_keys(value) == frozenset()

    def test_the_lookup_holds_the_built_in_sets_and_every_declaration(self) -> None:
        """one lookup answers for the anonymizer and for a consumer's gate alike."""
        identifying, kept = _fresh_key("sender_locale"), _fresh_key("route_ref")
        declare_identifying_metadata_keys([identifying])
        declare_kept_metadata_keys([kept])

        classification = metadata_key_classification()

        assert isinstance(classification, MetadataKeyClassification)
        assert IDENTIFYING_METADATA_KEYS <= classification.identifying
        assert KEPT_METADATA_KEYS <= classification.kept
        assert identifying in classification.identifying and identifying not in classification.kept
        assert kept in classification.kept and kept not in classification.identifying
        assert classification.is_classified(identifying) and classification.is_classified(kept)
        assert not classification.is_classified(_fresh_key("nobody_decided"))

    def test_declaring_the_same_keys_twice_is_harmless(self) -> None:
        """a module imported twice, or two call sites declaring one key, converge."""
        key = _fresh_key("sender_locale")
        declare_identifying_metadata_keys([key])
        declare_identifying_metadata_keys([key])
        declare_kept_metadata_keys(["channel_ref"])

        assert key in metadata_key_classification().identifying

    @pytest.mark.parametrize("built_in", sorted(IDENTIFYING_METADATA_KEYS))
    def test_a_built_in_identifying_key_cannot_be_declared_kept(self, built_in: str) -> None:
        """a consumer cannot quietly un-anonymize the sender's identity."""
        with pytest.raises(ValueError, match="cannot be both"):
            declare_kept_metadata_keys([built_in])

    @pytest.mark.parametrize("built_in", sorted(KEPT_METADATA_KEYS))
    def test_a_built_in_kept_key_cannot_be_declared_identifying(self, built_in: str) -> None:
        """masking a ledger the agent reads back would change what it does next turn."""
        with pytest.raises(ValueError, match="cannot be both"):
            declare_identifying_metadata_keys([built_in])

    def test_a_contradicting_batch_declares_nothing(self) -> None:
        """one key already on the other side refuses the whole batch, so no half-declaration lands."""
        kept, fresh = _fresh_key("route_ref"), _fresh_key("sender_locale")
        declare_kept_metadata_keys([kept])

        with pytest.raises(ValueError, match="cannot be both"):
            declare_identifying_metadata_keys([fresh, kept])

        assert not metadata_key_classification().is_classified(fresh)
        assert kept not in metadata_key_classification().identifying

    @pytest.mark.parametrize("declare", [declare_identifying_metadata_keys, declare_kept_metadata_keys])
    @pytest.mark.parametrize("key", ["", " "])
    def test_a_blank_key_is_refused_and_the_batch_declares_nothing(self, declare: Any, key: str) -> None:
        """an empty key names nothing and is a caller bug."""
        fresh = _fresh_key("sender_locale")
        with pytest.raises(ValueError, match="non-blank"):
            declare([fresh, key])

        assert not metadata_key_classification().is_classified(fresh)

    @pytest.mark.parametrize("declare", [declare_identifying_metadata_keys, declare_kept_metadata_keys])
    def test_the_channels_own_name_is_refused(self, declare: Any) -> None:
        """a forwarded field named ``metadata`` must not classify the whole channel stored under that name."""
        fresh = _fresh_key("sender_locale")
        with pytest.raises(ValueError, match="channel itself"):
            declare([fresh, METADATA_CHANNEL])

        assert not metadata_key_classification().is_classified(fresh)
        assert not metadata_key_classification().is_classified(METADATA_CHANNEL)

    @pytest.mark.parametrize("declare", [declare_identifying_metadata_keys, declare_kept_metadata_keys])
    def test_a_bare_string_is_refused_as_the_key_collection(self, declare: Any) -> None:
        """``"user_locale"`` iterates as characters; that is never what the caller meant."""
        with pytest.raises(TypeError):
            declare("user_locale")

    async def test_a_thread_carrying_declared_keys_is_erased_and_reports_nothing(
        self, executor: SqliteQueryExecutor
    ) -> None:
        """the saver consults the declarations: the personal value is gone, the routing value kept."""
        identifying, kept = _fresh_key("sender_timezone"), _fresh_key("scope_ref")
        declare_identifying_metadata_keys([identifying])
        declare_kept_metadata_keys([kept])
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        turn = _turn()
        turn["metadata"] = {**turn["metadata"], identifying: "Pacific/Chatham", kept: "scope-routing-7"}
        await _graph(saver).ainvoke(turn, _config())
        assert any(b"Pacific/Chatham" in blob for blob in executor.blobs()), "the turn stored the value first"

        result = await saver.aanonymize_threads([_THREAD])

        assert result.unclassified_metadata_keys == ()
        assert not any(b"Pacific/Chatham" in blob for blob in executor.blobs())
        assert any(b"scope-routing-7" in blob for blob in executor.blobs()), "a kept value survives"
        assert not _leaks(executor)


class _PidTaggingEncoder(UUIDSafeSerializer):
    """the saver's serializer, but one that tags a rewrite with the process that encoded it."""

    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        """
        :param obj: the value
        :ptype obj: Any
        :return: the default encoding under the tag ``pid-<the encoding process>``
        :rtype: tuple[str, bytes]
        """
        _type, blob = super().dumps_typed(obj)
        return f"pid-{os.getpid()}", blob


class _DyingDecoder(UUIDSafeSerializer):
    """the saver's serializer, but one whose decoder ends its process, as a worker killed mid-job would."""

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        """
        :param data: the stored type tag and bytes
        :ptype data: tuple[str, bytes]
        :return: never
        :rtype: Any
        """
        os._exit(1)


class TestTheWorkRunsInWorkerProcesses:
    """the event loop does the database I/O; decoding, the rule and encoding run in worker processes."""

    async def test_blobs_are_encoded_in_another_process(
        self, executor: SqliteQueryExecutor, caplog: pytest.LogCaptureFixture
    ) -> None:
        """the serializer is re-made in a worker and encodes there, never in the serving process."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        await _graph(saver).ainvoke(_turn(), _config())
        saver.serde = _PidTaggingEncoder()

        with caplog.at_level("ERROR", logger="threetears.langgraph.checkpoint"):
            result = await saver.aanonymize_threads([_THREAD])

        logged = [record for record in caplog.records if "change its serde type" in record.getMessage()]
        assert logged and len(logged) == len(result.unreadable), "every rewrite was retagged by its encoder"
        encoders = {record.__dict__["rewritten_type"] for record in logged}
        assert f"pid-{os.getpid()}" not in encoders, "a blob was encoded in the serving process"
        assert len(encoders) <= ANONYMIZE_WORKERS

    async def test_a_dead_worker_fails_the_run_and_the_next_run_gets_fresh_workers(
        self, executor: SqliteQueryExecutor
    ) -> None:
        """a worker that dies fails the erasure it served, noted with the thread; rerunning it is the remedy."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        await _graph(saver).ainvoke(_turn(), _config())
        saver.serde = _DyingDecoder()

        with pytest.raises(BrokenProcessPool) as raised:
            await saver.aanonymize_threads([_THREAD])

        assert repr(_THREAD) in "\n".join(getattr(raised.value, "__notes__", []))
        assert _leaks(executor)
        saver.serde = UUIDSafeSerializer()
        result = await saver.aanonymize_threads([_THREAD])
        assert result.checkpoints_rewritten > 0 and not _leaks(executor)

    async def test_closed_workers_are_started_again_by_the_next_run(self, executor: SqliteQueryExecutor) -> None:
        """closing the workers ends nothing for good: the next anonymization starts its own."""
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        await _graph(saver).ainvoke(_turn(), _config())
        await close_anonymize_workers()

        result = await saver.aanonymize_threads([_THREAD])

        assert result.checkpoints_rewritten > 0 and not _leaks(executor)


class _YieldingExecutor(SqliteQueryExecutor):
    """the SQLite executor, but yielding to the loop on every statement as a network driver's I/O does."""

    async def fetch(self, query: str, *args: object) -> list[dict[str, Any]]:
        """
        :param query: SQL
        :ptype query: str
        :param args: parameters
        :ptype args: object
        :return: every row, as dicts
        :rtype: list[dict[str, Any]]
        """
        await asyncio.sleep(0)
        return await super().fetch(query, *args)

    async def execute(self, query: str, *args: object) -> str:
        """
        :param query: SQL
        :ptype query: str
        :param args: parameters
        :ptype args: object
        :return: an asyncpg-shaped status tag
        :rtype: str
        """
        await asyncio.sleep(0)
        return await super().execute(query, *args)


#: the realistic thread an erasure meets: threads, checkpoints in each, messages in each checkpoint
_REAL_THREADS = 4
_REAL_CHECKPOINTS = 50
_REAL_MESSAGES = 50

#: the most the event loop may run later, while an anonymization runs, than it runs beside as many threads that never
#: take the interpreter lock (:func:`bare_loop_lateness`: the runner's own scheduling delay)
_LOOP_MAY_BE_LATE = 0.020

#: the most CPU the loop's thread may spend on two runs (its I/O and bookkeeping), as a share of ONE bare
#: decode+encode of the same blobs. Two runs decode every blob twice, so a loop that decoded them would spend at least
#: twice it; measured with the work in the workers, about half of it (the in-memory database's reads and writes, which
#: this test runs on the loop's thread)
_LOOP_CPU_SHARE = 1.0


def _real_rows(executor: SqliteQueryExecutor) -> list[tuple[str, bytes, bool]]:
    """store a realistic set of threads: each checkpoint holds its whole conversation, as a graph's does, with a
    pending metadata write beside it.

    :param executor: the database
    :ptype executor: SqliteQueryExecutor
    :return: every stored blob, as the workers are handed them
    :rtype: list[tuple[str, bytes, bool]]
    """
    serde = UUIDSafeSerializer()
    metadata = _turn()["metadata"]
    blobs: list[tuple[str, bytes, bool]] = []
    for thread in range(_REAL_THREADS):
        thread_id = f"thread-real-{thread}"
        for index in range(_REAL_CHECKPOINTS):
            messages = [
                HumanMessage(content=f"{_CONTENT} -- turn {turn}, " + "detail " * 30, name=_NAME, id=f"h{turn}")
                if turn % 2 == 0
                else AIMessage(content=f"noted: turn {turn}, " + "answer " * 40, id=f"a{turn}")
                for turn in range(_REAL_MESSAGES)
            ]
            checkpoint = {
                "v": 4,
                "id": f"{index:08d}",
                "ts": "2026-11-09T00:00:00+00:00",
                "channel_values": {"messages": messages, "metadata": metadata},
                "channel_versions": {"messages": index, "metadata": index},
                "versions_seen": {},
            }
            cp_type, cp_blob = serde.dumps_typed(checkpoint)
            _md_type, md_blob = serde.dumps_typed({"source": "loop", "step": index, "metadata": metadata})
            w_type, w_blob = serde.dumps_typed(metadata)
            executor.db.execute(
                "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id, type, checkpoint, metadata_) "
                "VALUES (?, '', ?, ?, ?, ?)",
                (thread_id, f"{index:08d}", cp_type, cp_blob, md_blob),
            )
            executor.db.execute(
                "INSERT INTO checkpoint_writes (thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, "
                "blob) VALUES (?, '', ?, 'task', 0, ?, ?, ?)",
                (thread_id, f"{index:08d}", METADATA_CHANNEL, w_type, w_blob),
            )
            blobs += [(cp_type, cp_blob, False), (cp_type, md_blob, False), (w_type, w_blob, True)]
    executor.db.commit()
    return blobs


def _bare_cpu(blobs: list[tuple[str, bytes, bool]]) -> float:
    """one bare decode+encode of every blob, on the calling thread (a worker's, never the test's loop).

    :param blobs: the stored blobs (:func:`_real_rows`)
    :ptype blobs: list[tuple[str, bytes, bool]]
    :return: the calling thread's CPU seconds for it
    :rtype: float
    """
    serde = UUIDSafeSerializer()
    began = time.thread_time()
    for type_tag, blob, _is_metadata in blobs:
        serde.dumps_typed(serde.loads_typed((type_tag, blob)))
    return time.thread_time() - began


def _snapshot(executor: SqliteQueryExecutor) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """the stored blobs and their keys, as :func:`_restore` puts them back.

    :param executor: the database
    :ptype executor: SqliteQueryExecutor
    :return: the checkpoint rows' and the pending writes' keys and blobs
    :rtype: tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]
    """
    snapshot = [
        tuple(row)
        for row in executor.db.execute("SELECT checkpoint, metadata_, thread_id, checkpoint_id FROM checkpoints")
    ]
    writes = [tuple(row) for row in executor.db.execute("SELECT blob, thread_id, checkpoint_id FROM checkpoint_writes")]
    return snapshot, writes


def _restore(executor: SqliteQueryExecutor, snapshot: list[tuple[Any, ...]], writes: list[tuple[Any, ...]]) -> None:
    """put the stored blobs back as they were before a run.

    :param executor: the database
    :ptype executor: SqliteQueryExecutor
    :param snapshot: the checkpoint rows' keys and blobs
    :ptype snapshot: list[tuple[Any, ...]]
    :param writes: the pending writes' keys and blobs
    :ptype writes: list[tuple[Any, ...]]
    :return: nothing
    :rtype: None
    """
    executor.db.executemany(
        "UPDATE checkpoints SET checkpoint = ?, metadata_ = ? WHERE thread_id = ? AND checkpoint_id = ?", snapshot
    )
    executor.db.executemany("UPDATE checkpoint_writes SET blob = ? WHERE thread_id = ? AND checkpoint_id = ?", writes)
    executor.db.commit()


@pytest.mark.loop_timing
class TestARealSizedErasure:
    """at an erasure's real size: as fast as decoding and encoding the blobs, and the loop keeps running."""

    async def test_the_workers_take_at_most_twice_the_bare_decode_and_encode(self) -> None:
        executor = _YieldingExecutor()
        # the test's own setup, made and read back on a thread: on the loop it was one turn of the loop's CPU
        blobs = await asyncio.to_thread(_real_rows, executor)
        snapshot, writes = await asyncio.to_thread(_snapshot, executor)
        saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
        threads = [f"thread-real-{thread}" for thread in range(_REAL_THREADS)]
        serde = UUIDSafeSerializer()

        def bare() -> None:
            for type_tag, blob, _is_metadata in blobs:
                serde.dumps_typed(serde.loads_typed((type_tag, blob)))

        classification = metadata_key_classification()

        def anonymized_here() -> None:
            as_the_pool(anonymize_blobs, UUIDSafeSerializer, classification.identifying, classification.kept, blobs)

        # the in-process and bare passes are timed on a thread, one take a call: the test's own CPU work, three takes
        # in one turn held the loop 0.3-0.4 s (the loop-stall guard, 2026-11-30)
        in_process = min([await asyncio.to_thread(_timed, anonymized_here) for _ in range(3)])
        await close_anonymize_workers()
        began = time.perf_counter()
        first = await saver.aanonymize_threads(threads)
        cold = time.perf_counter() - began
        assert first.checkpoints_rewritten == _REAL_THREADS * _REAL_CHECKPOINTS
        assert first.writes_rewritten == _REAL_THREADS * _REAL_CHECKPOINTS and not _leaks(executor)

        async def measure() -> tuple[tuple[float, float], list[Tick], list[Tick]]:
            took = float("inf")
            with HostTicker() as host:
                first = time.perf_counter()
                baseline = min([await asyncio.to_thread(_timed, bare) for _ in range(3)])
                for _ in range(3):
                    await asyncio.to_thread(_restore, executor, snapshot, writes)
                    began = time.perf_counter()
                    await saver.aanonymize_threads(threads)
                    took = min(took, time.perf_counter() - began)
                last = time.perf_counter()
            return (baseline, took), [(first, last)], host.ticks

        # judged only on a quiet host whose cores the workers had free (the bare decodes on one thread)
        (baseline, took), _, _ = await trusted(
            measure, lambda taken: (taken[1], taken[2]), host_may_be_late=_LOOP_MAY_BE_LATE, threads=ANONYMIZE_WORKERS
        )

        print(
            f"{len(blobs)} blobs, {sum(len(blob) for _t, blob, _m in blobs) / 1e6:.1f} MB: bare decode+encode "
            f"{baseline * 1000:.0f} ms, in-process anonymize {in_process * 1000:.0f} ms, workers {took * 1000:.0f} ms "
            f"({took / baseline:.2f}x bare), cold (spawning the workers) {cold * 1000:.0f} ms"
        )
        problem = budget_problem("anonymizing in the workers", took, baseline)
        assert problem is None, problem

    async def test_the_loop_is_never_late_while_the_workers_anonymize(self) -> None:
        """a first run (every row rewritten) and a rerun (every row read, none written: a page passes without one
        write to yield on) leave the loop running, and its thread does the I/O, never the decoding."""

        async def measure() -> tuple[Any, ...]:
            with HostTicker() as host:
                executor = _YieldingExecutor()
                # the test's own setup and its bare decode+encode, each on a thread: on the loop they were one turn of
                # 0.26-0.29 s of the loop's CPU (making the rows 0.09-0.11 s, decoding and encoding them 0.15 s), past
                # the loop-stall guard's 0.25 s on the pool's slower hosts (brooks-nuc 2026-12-15 and 12-16,
                # brooks-nas 2026-12-17)
                blobs = await asyncio.to_thread(_real_rows, executor)
                saver = ThreeTierCheckpointSaver(executor, scope=_UNSCOPED)
                threads = [f"thread-real-{thread}" for thread in range(_REAL_THREADS)]
                bare_cpu = await asyncio.to_thread(_bare_cpu, blobs)
                # warm: the workers spawn at the first run, on a thread; this measures the runs, not the spawn
                await _graph(saver).ainvoke(_turn(), _config("thread-warm"))
                await saver.aanonymize_threads(["thread-warm"])

                late = 0.0
                ticking = True

                async def tick() -> None:
                    nonlocal late
                    while ticking:
                        start = time.perf_counter()
                        await asyncio.sleep(0.002)
                        late = max(late, time.perf_counter() - start - 0.002)

                ticker = asyncio.create_task(tick())
                await asyncio.sleep(0.05)
                began, began_cpu = time.perf_counter(), time.thread_time()
                result = await saver.aanonymize_threads(threads)
                again = await saver.aanonymize_threads(threads)
                ran, loop_cpu = time.perf_counter() - began, time.thread_time() - began_cpu
                await asyncio.sleep(0.05)
                ticking = False
                await ticker
                bare = await bare_loop_lateness(ANONYMIZE_WORKERS, max(ran, 0.5))
            return (executor, result, again, ran, loop_cpu, bare_cpu, late, bare, [(began, began + ran)], host.ticks)

        # judged only on a quiet host whose cores the workers had free; a retake reseeds the threads
        executor, result, again, ran, loop_cpu, bare_cpu, late, bare, _, _ = await trusted(
            measure, lambda taken: (taken[-2], taken[-1]), host_may_be_late=_LOOP_MAY_BE_LATE, threads=ANONYMIZE_WORKERS
        )

        assert result.checkpoints_rewritten == _REAL_THREADS * _REAL_CHECKPOINTS and not _leaks(executor)
        assert (again.checkpoints_rewritten, again.writes_rewritten) == (0, 0)
        print(
            f"two runs {ran * 1000:.0f} ms, loop late {late * 1000:.1f} ms, bare {bare * 1000:.1f} ms; loop thread CPU "
            f"{loop_cpu * 1000:.0f} ms against one bare decode+encode's {bare_cpu * 1000:.0f} ms"
        )
        assert late < bare + _LOOP_MAY_BE_LATE, (
            f"the loop ran {late * 1000:.1f} ms late while the workers anonymized, "
            f"{bare * 1000:.1f} ms beside threads holding no lock"
        )
        # two runs decode every blob twice: in the serving thread that is twice bare_cpu, in the workers none of it
        assert loop_cpu < _LOOP_CPU_SHARE * bare_cpu, (
            f"the loop's thread spent {loop_cpu * 1000:.0f} ms of CPU over two runs, past {_LOOP_CPU_SHARE} of one "
            f"bare decode+encode ({bare_cpu * 1000:.0f} ms): the decoding ran on it"
        )


def _timed(run: Any) -> float:
    """
    :param run: the work
    :ptype run: Callable[[], object]
    :return: its seconds
    :rtype: float
    """
    began = time.perf_counter()
    run()
    return time.perf_counter() - began
