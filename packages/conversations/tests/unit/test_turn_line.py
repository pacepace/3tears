"""
the turn line on its in-memory store: one turn at a time per conversation, waiting messages batched into the
next turn, take back, stop, exclusive blocks, failures and listeners contained, resume and close; its frames
and its table's migration.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid7


from threetears.conversations.turnline import (
    MemoryTurnLineStore,
    TurnLine,
    TurnLineEvent,
    Waiting,
    WaitingMessagesCollection,
    register_turn_line,
    turn_line_frames,
)
from threetears.core.data.migrations import MigrationRunner, MigrationScope

_CUSTOMER = UUID("01930000-0000-7000-8006-000000000001")
_CONVERSATION = "conversation-1"


@dataclass
class _Turns:
    """the app's turn, held open until the test lets it end."""

    runs: list[list[str]] = field(default_factory=list)
    started: asyncio.Event = field(default_factory=asyncio.Event)
    hold: bool = False
    gates: list[asyncio.Event] = field(default_factory=list)
    fail_on: set[str] = field(default_factory=set)

    async def __call__(self, customer_id: UUID, conversation_id: str, messages: list[Waiting]) -> str:
        self.runs.append([item.text for item in messages])
        gate = asyncio.Event()
        self.gates.append(gate)
        self.started.set()
        if self.hold:
            await gate.wait()
        if self.fail_on.intersection(item.text for item in messages):
            raise RuntimeError("the model refused")
        return "done"

    async def next_started(self) -> None:
        await asyncio.wait_for(self.started.wait(), timeout=2)
        self.started.clear()

    def release(self) -> None:
        for gate in self.gates:
            gate.set()


@dataclass
class _Heard:
    """a listener that keeps every event."""

    events: list[TurnLineEvent] = field(default_factory=list)

    async def __call__(self, event: TurnLineEvent) -> None:
        self.events.append(event)

    def kinds(self) -> list[str]:
        return [event.kind for event in self.events]


def _line(turns: _Turns, store: MemoryTurnLineStore | None = None) -> tuple[TurnLine, _Heard, MemoryTurnLineStore]:
    heard = _Heard()
    held = store or MemoryTurnLineStore()
    return TurnLine(held, turns, listeners=[heard]), heard, held


async def _settle(line: TurnLine, conversation_id: str = _CONVERSATION) -> None:
    await asyncio.wait_for(line.after(conversation_id), timeout=2)


class TestOneTurnAtATime:
    """a turn runs alone; what is sent meanwhile waits and goes together as the next turn."""

    async def test_submit_returns_at_once_and_the_turn_runs(self) -> None:
        turns = _Turns(hold=True)
        line, heard, _ = _line(turns)
        waiting = await line.submit(_CUSTOMER, _CONVERSATION, "hello", by="user:1", metadata={"model": "m"})
        assert waiting.text == "hello" and waiting.metadata == {"model": "m"} and waiting.by == "user:1"
        await turns.next_started()
        assert line.busy(_CONVERSATION)
        turns.release()
        await _settle(line)
        assert turns.runs == [["hello"]]
        assert heard.kinds() == ["queued", "taken", "started", "ended"]
        assert not line.busy(_CONVERSATION)
        await line.close()

    async def test_messages_sent_during_a_turn_go_together_in_order(self) -> None:
        turns = _Turns(hold=True)
        line, heard, _ = _line(turns)
        await line.submit(_CUSTOMER, _CONVERSATION, "first", by="u")
        await turns.next_started()
        for text in ("two", "three", "four"):
            await line.submit(_CUSTOMER, _CONVERSATION, text, by="u")
        assert [item.text for item in await line.waiting(_CUSTOMER, _CONVERSATION)] == ["two", "three", "four"]
        turns.hold = False
        turns.release()
        await _settle(line)
        assert turns.runs == [["first"], ["two", "three", "four"]]
        taken = [event for event in heard.events if event.kind == "taken"]
        assert [[item.text for item in event.messages] for event in taken] == turns.runs
        await line.close()

    async def test_two_submits_racing_each_run_once_in_order(self) -> None:
        turns = _Turns()
        line, _, _ = _line(turns)
        await asyncio.gather(*(line.submit(_CUSTOMER, _CONVERSATION, str(n), by="u") for n in range(5)))
        await _settle(line)
        assert [text for run in turns.runs for text in run] == ["0", "1", "2", "3", "4"]
        await line.close()

    async def test_conversations_do_not_wait_on_each_other(self) -> None:
        turns = _Turns(hold=True)
        line, _, _ = _line(turns)
        await line.submit(_CUSTOMER, "a", "in a", by="u")
        await turns.next_started()
        await line.submit(_CUSTOMER, "b", "in b", by="u")
        await turns.next_started()
        assert turns.runs == [["in a"], ["in b"]]
        turns.release()
        await _settle(line, "a")
        await _settle(line, "b")
        await line.close()


class TestTakeBack:
    """a waiting message can be taken back until a turn takes it."""

    async def test_taken_back_before_its_turn_never_runs(self) -> None:
        turns = _Turns(hold=True)
        line, heard, _ = _line(turns)
        await line.submit(_CUSTOMER, _CONVERSATION, "first", by="u")
        await turns.next_started()
        second = await line.submit(_CUSTOMER, _CONVERSATION, "second", by="u")
        await line.submit(_CUSTOMER, _CONVERSATION, "third", by="u")
        assert await line.take_back(_CUSTOMER, _CONVERSATION, second.message_id)
        back = [event for event in heard.events if event.kind == "taken_back"]
        assert len(back) == 1 and back[0].messages == (second,)
        turns.hold = False
        turns.release()
        await _settle(line)
        assert turns.runs == [["first"], ["third"]]
        await line.close()

    async def test_a_message_a_turn_took_cannot_be_taken_back(self) -> None:
        turns = _Turns(hold=True)
        line, heard, _ = _line(turns)
        first = await line.submit(_CUSTOMER, _CONVERSATION, "first", by="u")
        await turns.next_started()
        assert not await line.take_back(_CUSTOMER, _CONVERSATION, first.message_id)
        assert not await line.take_back(_CUSTOMER, _CONVERSATION, uuid7())
        assert "taken_back" not in heard.kinds()
        turns.release()
        await _settle(line)
        await line.close()

    async def test_take_back_racing_take_all_gets_each_message_once(self) -> None:
        store = MemoryTurnLineStore()
        now = datetime(2026, 11, 28, tzinfo=UTC)
        items = [
            Waiting(uuid7(), _CUSTOMER, _CONVERSATION, str(n), "u", {}, now + timedelta(seconds=n)) for n in range(4)
        ]
        for item in items:
            await store.add(item)
        removed, taken = await asyncio.gather(
            asyncio.gather(*(store.remove(_CUSTOMER, _CONVERSATION, item.message_id) for item in items)),
            store.take_all(_CUSTOMER, _CONVERSATION),
        )
        won_by_remove = {item.message_id for item, ok in zip(items, removed, strict=True) if ok}
        assert won_by_remove.isdisjoint(item.message_id for item in taken)
        assert len(won_by_remove) + len(taken) == len(items)


class TestStop:
    """a stop ends the running turn only; what waits behind it runs next."""

    async def test_stop_keeps_the_waiting_and_runs_them_next(self) -> None:
        turns = _Turns(hold=True)
        line, heard, _ = _line(turns)
        await line.submit(_CUSTOMER, _CONVERSATION, "long", by="u")
        await turns.next_started()
        await line.submit(_CUSTOMER, _CONVERSATION, "next", by="u")
        assert await line.stop(_CUSTOMER, _CONVERSATION)
        await turns.next_started()
        assert turns.runs == [["long"], ["next"]]
        turns.release()
        await _settle(line)
        assert heard.kinds() == ["queued", "taken", "started", "queued", "stopped", "taken", "started", "ended"]
        stopped = next(event for event in heard.events if event.kind == "stopped")
        assert [item.text for item in stopped.messages] == ["long"]
        await line.close()

    async def test_stop_when_idle_or_another_conversation_is_false(self) -> None:
        turns = _Turns(hold=True)
        line, heard, _ = _line(turns)
        assert not await line.stop(_CUSTOMER, _CONVERSATION)
        await line.submit(_CUSTOMER, "other", "x", by="u")
        await turns.next_started()
        assert not await line.stop(_CUSTOMER, _CONVERSATION)
        assert not await line.stop(uuid7(), "other")
        assert "stopped" not in heard.kinds()
        turns.release()
        await _settle(line, "other")
        await line.close()

    async def test_stop_does_not_stop_an_exclusive_block(self) -> None:
        turns = _Turns()
        line, _, _ = _line(turns)
        async with line.exclusive(_CUSTOMER, _CONVERSATION):
            assert line.busy(_CONVERSATION)
            assert not await line.stop(_CUSTOMER, _CONVERSATION)
        await line.close()

    async def test_a_turn_may_stop_itself(self) -> None:
        line: TurnLine | None = None
        outcome: list[bool] = []

        async def run(customer_id: UUID, conversation_id: str, messages: list[Waiting]) -> None:
            assert line is not None
            outcome.append(await line.stop(customer_id, conversation_id))
            await asyncio.sleep(1)

        heard = _Heard()
        line = TurnLine(MemoryTurnLineStore(), run, listeners=[heard])
        await line.submit(_CUSTOMER, _CONVERSATION, "x", by="u")
        await _settle(line)
        assert outcome == [True]
        assert heard.kinds()[-1] == "stopped"
        await line.close()

    async def test_a_turn_that_swallows_the_stop_still_reads_as_stopped(self) -> None:
        async def run(customer_id: UUID, conversation_id: str, messages: list[Waiting]) -> None:
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                return  # a turn that ends quietly when told to stop

        heard = _Heard()
        line = TurnLine(MemoryTurnLineStore(), run, listeners=[heard])
        await line.submit(_CUSTOMER, _CONVERSATION, "x", by="u")
        while not line.busy(_CONVERSATION) or "started" not in heard.kinds():
            await asyncio.sleep(0)
        assert await line.stop(_CUSTOMER, _CONVERSATION)
        await _settle(line)
        assert heard.kinds()[-1] == "stopped"
        await line.close()


class TestExclusive:
    """other work shares the line: it never overlaps a turn, and what waits drains after it."""

    async def test_messages_sent_during_an_exclusive_block_run_after_it(self) -> None:
        turns = _Turns()
        line, _, _ = _line(turns)
        order: list[str] = []
        async with line.exclusive(_CUSTOMER, _CONVERSATION):
            await line.submit(_CUSTOMER, _CONVERSATION, "sent during", by="u")
            await asyncio.sleep(0.01)
            assert turns.runs == []
            order.append("block")
        await _settle(line)
        order.extend(text for run in turns.runs for text in run)
        assert order == ["block", "sent during"]
        await line.close()

    async def test_an_exclusive_block_waits_for_the_turn_and_goes_before_the_next(self) -> None:
        turns = _Turns(hold=True)
        line, _, _ = _line(turns)
        order: list[str] = []
        await line.submit(_CUSTOMER, _CONVERSATION, "first", by="u")
        await turns.next_started()

        async def other_work() -> None:
            async with line.exclusive(_CUSTOMER, _CONVERSATION):
                order.append(f"block after {len(turns.runs)} turn(s)")

        block = asyncio.create_task(other_work())
        await asyncio.sleep(0.01)
        await line.submit(_CUSTOMER, _CONVERSATION, "second", by="u")
        assert order == []
        turns.hold = False
        turns.release()
        await asyncio.wait_for(block, timeout=2)
        await _settle(line)
        assert order == ["block after 1 turn(s)"]
        assert turns.runs == [["first"], ["second"]]
        await line.close()

    async def test_after_waits_for_the_turn(self) -> None:
        turns = _Turns(hold=True)
        line, heard, _ = _line(turns)
        await line.submit(_CUSTOMER, _CONVERSATION, "x", by="u")
        await turns.next_started()
        waiter = asyncio.create_task(line.after(_CONVERSATION))
        await asyncio.sleep(0.01)
        assert not waiter.done()
        turns.release()
        await asyncio.wait_for(waiter, timeout=2)
        assert heard.kinds()[-1] == "ended"
        await line.close()


class TestFailures:
    """a failing turn or listener is contained; the line goes on."""

    async def test_a_failed_turn_is_announced_and_the_next_still_runs(self) -> None:
        turns = _Turns(hold=True, fail_on={"bad"})
        line, heard, _ = _line(turns)
        await line.submit(_CUSTOMER, _CONVERSATION, "bad", by="u")
        await turns.next_started()
        await line.submit(_CUSTOMER, _CONVERSATION, "good", by="u")
        turns.hold = False
        turns.release()
        await _settle(line)
        assert turns.runs == [["bad"], ["good"]]
        failed = [event for event in heard.events if event.kind == "failed"]
        assert len(failed) == 1 and failed[0].error == "RuntimeError: the model refused"
        assert heard.kinds()[-1] == "ended"
        await line.close()

    async def test_a_listener_that_raises_never_breaks_the_line(self) -> None:
        async def broken(event: TurnLineEvent) -> None:
            raise RuntimeError("listener down")

        turns = _Turns()
        heard = _Heard()
        line = TurnLine(MemoryTurnLineStore(), turns, listeners=[broken])
        line.add_listener(heard)
        await line.submit(_CUSTOMER, _CONVERSATION, "x", by="u")
        await _settle(line)
        assert turns.runs == [["x"]]
        assert heard.kinds() == ["queued", "taken", "started", "ended"]
        await line.close()


class TestRestart:
    """waiting messages live in the store: a new line resumes them, and close puts a cut-off turn's back."""

    async def test_resume_runs_what_waited_across_a_restart(self) -> None:
        store = MemoryTurnLineStore()
        first = TurnLine(store, _Turns())
        await first.close()
        # sent while the old line was shutting down: stored, not run
        await first.submit(_CUSTOMER, _CONVERSATION, "one", by="u")
        await first.submit(_CUSTOMER, _CONVERSATION, "two", by="u")
        await first.submit(_CUSTOMER, "elsewhere", "three", by="u")
        assert len(await store.conversations_with_waiting()) == 2

        turns = _Turns()
        second, _, _ = _line(turns, store)
        await second.resume()
        await _settle(second)
        await _settle(second, "elsewhere")
        assert sorted(turns.runs) == [["one", "two"], ["three"]]
        assert await store.conversations_with_waiting() == []
        await second.close()

    async def test_close_puts_a_cut_off_turns_messages_back(self) -> None:
        turns = _Turns(hold=True)
        line, heard, store = _line(turns)
        await line.submit(_CUSTOMER, _CONVERSATION, "cut off", by="u", metadata={"k": 1})
        await turns.next_started()
        await line.submit(_CUSTOMER, _CONVERSATION, "behind it", by="u")
        await line.close()
        assert [item.text for item in await store.waiting(_CUSTOMER, _CONVERSATION)] == ["cut off", "behind it"]
        assert (await store.waiting(_CUSTOMER, _CONVERSATION))[0].metadata == {"k": 1}
        assert "ended" not in heard.kinds() and "stopped" not in heard.kinds()

        again = _Turns()
        restarted, _, _ = _line(again, store)
        await restarted.resume()
        await _settle(restarted)
        assert again.runs == [["cut off", "behind it"]]
        await restarted.close()

    async def test_close_waits_for_no_drain_and_the_caller_sees_no_cancellation(self) -> None:
        turns = _Turns(hold=True)
        line, _, _ = _line(turns)
        await line.submit(_CUSTOMER, _CONVERSATION, "x", by="u")
        await turns.next_started()
        await line.close()
        assert not line.busy(_CONVERSATION)


class TestEventFrame:
    """an event is the JSON a page reads."""

    def test_to_frame(self) -> None:
        when = datetime(2026, 11, 28, 12, tzinfo=UTC)
        message = Waiting(uuid7(), _CUSTOMER, _CONVERSATION, "hi", "user:1", {"model": "m"}, when)
        frame = TurnLineEvent("failed", _CUSTOMER, _CONVERSATION, (message,), "RuntimeError: x").to_frame()
        assert frame == {
            "type": "turn_line",
            "kind": "failed",
            "conversation_id": _CONVERSATION,
            "messages": [
                {
                    "message_id": str(message.message_id),
                    "text": "hi",
                    "by": "user:1",
                    "metadata": {"model": "m"},
                    "date_queued": when.isoformat(),
                }
            ],
            "error": "RuntimeError: x",
        }
        json.dumps(frame)


def _frame(**arguments: Any) -> SimpleNamespace:
    return SimpleNamespace(payload=json.dumps(arguments))


class _Socket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))


def _allow(*conversations: str) -> Callable[[str, str, str], Awaitable[bool]]:
    async def allowed(user_id: str, customer_id: str, conversation_id: str) -> bool:
        return conversation_id in conversations

    return allowed


class TestFrames:
    """a page stops a turn, takes a message back and reads what waits, through websocket frames."""

    async def _call(self, handlers: dict[str, Any], kind: str, frame: Any, socket: _Socket) -> dict[str, Any]:
        await handlers[kind](frame, user_id="user-1", customer_id=str(_CUSTOMER), connection_id="c1", send=socket.send)
        return socket.sent[-1]

    async def test_waiting_stop_and_take_back(self) -> None:
        turns = _Turns(hold=True)
        line, _, _ = _line(turns)
        handlers = turn_line_frames(line, allowed=_allow(_CONVERSATION))
        assert set(handlers) == {"turn_line.stop", "turn_line.take_back", "turn_line.waiting"}
        socket = _Socket()
        await line.submit(_CUSTOMER, _CONVERSATION, "first", by="u")
        await turns.next_started()
        second = await line.submit(_CUSTOMER, _CONVERSATION, "second", by="u")
        third = await line.submit(_CUSTOMER, _CONVERSATION, "third", by="u")

        snapshot = await self._call(handlers, "turn_line.waiting", _frame(conversation_id=_CONVERSATION), socket)
        assert snapshot["type"] == "turn_line" and snapshot["kind"] == "waiting"
        assert snapshot["conversation_id"] == _CONVERSATION and snapshot["busy"] is True
        assert [item["text"] for item in snapshot["messages"]] == ["second", "third"]

        reply = await self._call(
            handlers,
            "turn_line.take_back",
            _frame(conversation_id=_CONVERSATION, message_id=str(second.message_id)),
            socket,
        )
        assert reply == {
            "type": "turn_line",
            "kind": "ack",
            "op": "take_back",
            "conversation_id": _CONVERSATION,
            "message_id": str(second.message_id),
            "done": True,
        }
        reply = await self._call(handlers, "turn_line.stop", _frame(conversation_id=_CONVERSATION), socket)
        assert reply == {
            "type": "turn_line",
            "kind": "ack",
            "op": "stop",
            "conversation_id": _CONVERSATION,
            "done": True,
        }
        await turns.next_started()
        assert turns.runs == [["first"], ["third"]]
        turns.release()
        await _settle(line)
        reply = await self._call(handlers, "turn_line.stop", _frame(conversation_id=_CONVERSATION), socket)
        assert reply["done"] is False
        reply = await self._call(
            handlers,
            "turn_line.take_back",
            _frame(conversation_id=_CONVERSATION, message_id=str(third.message_id)),
            socket,
        )
        assert reply["done"] is False
        await line.close()

    async def test_refusals_are_error_frames(self) -> None:
        line, _, _ = _line(_Turns())
        handlers = turn_line_frames(line, allowed=_allow(_CONVERSATION))
        socket = _Socket()
        cases = [
            ("turn_line.stop", _frame(conversation_id="not-mine"), "turn_line.stop: not allowed"),
            ("turn_line.waiting", SimpleNamespace(payload=None), "turn_line.waiting: the payload is missing"),
            ("turn_line.stop", SimpleNamespace(payload="{"), "turn_line.stop: the payload is not JSON"),
            ("turn_line.stop", SimpleNamespace(payload="[]"), "turn_line.stop: the payload is not a JSON object"),
            ("turn_line.stop", _frame(), "turn_line.stop: conversation_id is required"),
            (
                "turn_line.take_back",
                _frame(conversation_id=_CONVERSATION, message_id="nope"),
                "turn_line.take_back: message_id is not a UUID",
            ),
        ]
        for kind, frame, message in cases:
            assert await self._call(handlers, kind, frame, socket) == {"type": "error", "message": message}
        await line.close()

    async def test_an_authorization_that_fails_refuses(self) -> None:
        async def broken(user_id: str, customer_id: str, conversation_id: str) -> bool:
            raise RuntimeError("acl down")

        line, _, _ = _line(_Turns())
        handlers = turn_line_frames(line, allowed=broken)
        socket = _Socket()
        reply = await self._call(handlers, "turn_line.waiting", _frame(conversation_id=_CONVERSATION), socket)
        assert reply == {"type": "error", "message": "turn_line.waiting: not allowed"}
        await line.close()


class _RecordingStore:
    """keeps every statement a migration function executes."""

    def __init__(self) -> None:
        self.executed: list[str] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append(" ".join(sql.split()))
        return "OK"


class TestWaitingTableMigration:
    """the waiting messages table is its own migration package, placed in the scope the consumer picks."""

    def test_registers_in_either_scope(self) -> None:
        agent = register_turn_line(MigrationRunner())
        assert agent.name == "conversation_turn_line" and agent.scope is MigrationScope.AGENT
        assert agent.depends_on == ()
        assert set(agent.versions) == {1}
        assert register_turn_line(MigrationRunner(), scope=MigrationScope.PLATFORM).scope is MigrationScope.PLATFORM

    async def test_creates_the_table_idempotently_with_every_collection_column(self) -> None:
        store = _RecordingStore()
        await register_turn_line(MigrationRunner()).versions[1](store)  # type: ignore[arg-type]
        assert all("IF NOT EXISTS" in sql for sql in store.executed)
        joined = "\n".join(store.executed)
        assert "CREATE TABLE IF NOT EXISTS conversation_waiting_messages (" in joined
        assert "PRIMARY KEY (customer_id, conversation_id, message_id)" in joined
        assert "REFERENCES" not in joined
        for column in WaitingMessagesCollection.schema.columns:
            assert f" {column.name} " in joined, column.name
