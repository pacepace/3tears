"""The Claude CLI pool: reuse, per-call tools, correlation, and no orphans.

A subscription credential is spent by driving the Claude Code CLI, and the package that does it
starts a fresh subprocess per call. These are the contracts that make reusing one safe: a session
serves one caller at a time, carries that caller's tools and no one else's, is rewound to an empty
conversation between callers -- never cleared with ``/clear``, which leaves itself in the next
caller's input -- is stopped (and a spare started) when that rewind is refused, is thrown away
rather than re-pooled the moment its stream is abandoned, and never outlives the process that
started it.
"""

from __future__ import annotations

import asyncio
import contextvars
import gc
import json
import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from prometheus_client import REGISTRY

from threetears.models import DEFAULT_CHAT_MODEL, DEFAULT_FAST_MODEL, claude_cli_pool
from threetears.models.claude_cli_pool import (
    POOL_MARKER_ENV,
    ClaudeCliPool,
    ClaudeCliPoolExhausted,
    ClaudeCliSessionError,
    PooledCliSession,
    agent_name,
    kill_process_tree,
    launch_key,
    sweep_orphaned_claude_clis,
)

TOKEN = "sk-ant-oat01-aaaaaaaaaaaaaaaa"
OTHER_TOKEN = "sk-ant-oat01-bbbbbbbbbbbbbbbb"


@dataclass
class Options:
    """The launch-time fields the pool reads, without importing the SDK."""

    system_prompt: str | None = "stable persona"
    model: str | None = DEFAULT_FAST_MODEL
    tools: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=lambda: ["mcp__langchain-tools"])
    disallowed_tools: list[str] = field(default_factory=list)
    permission_mode: str | None = "dontAsk"
    max_turns: int | None = 8
    max_budget_usd: float | None = None
    fallback_model: str | None = None
    cwd: str | None = "/tmp/isolated"
    extra_args: dict[str, str | None] = field(default_factory=lambda: {"strict-mcp-config": None})
    include_partial_messages: bool = True
    mcp_servers: dict[str, Any] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    agents: dict[str, Any] | None = None
    thinking: dict[str, Any] | None = None
    effort: str | None = None


# parity-exempt: records the message dicts a LentClient sends; the real client writes them to a CLI's stdin
class _FakeClient:
    """Stands in for a connected ``ClaudeSDKClient``: records every message a call sends."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def query(self, prompt: Any, session_id: str = "default") -> None:
        async for message in prompt:
            self.sent.append({"session_id": session_id, **message})

    async def receive_response(self) -> Any:
        nothing: tuple[Any, ...] = ()
        for message in nothing:
            yield message


# parity-with: threetears.models.claude_cli_pool.PooledCliSession
class FakeSession:
    """A session that records what the pool did to it, and never spawns."""

    instances: list[FakeSession] = []

    def __init__(self, options: Any, key: str) -> None:
        self.options = options
        self.key = key
        #: The agents the CLI was launched with, and every switch made on it.
        self.agents: frozenset[str] = frozenset(getattr(options, "agents", None) or {})
        self.agent: str | None = None
        self.switches: list[str | None] = []
        self.client = _FakeClient()
        self.pid: int | None = 4242
        self.closed = False
        self.prepared: list[tuple[str | None, Any]] = []
        self.rewinds: list[str] = []
        self.disposals = 0
        #: ``abandoned`` as each dispose was asked it
        self.abandoned: list[bool] = []
        self.abandons = 0
        self.abandon_raises: BaseException | None = None
        self.alive = True
        self.refuse_rewind = False
        self.fail_prepare = False
        self.rewind_raises: BaseException | None = None
        self.dispose_delay = 0.0
        self.released = 0
        self.start_ticks: int | None = None
        self.started_at = time.monotonic()
        self.calls_served = 0
        self.contexts: list[Any] = []
        #: The context each dispose ran in, so a test can tell which task stopped the session.
        self.dispose_contexts: list[contextvars.Context] = []
        #: The loop the session was started on, so a test can tell which loop started it.
        self.loop = asyncio.get_running_loop()
        FakeSession.instances.append(self)

    @classmethod
    async def start(cls, options: Any, *, key: str) -> FakeSession:
        """The production entry point the pool calls; builds a fake instead of a subprocess."""
        return cls(options, key)

    async def prepare(
        self, *, model: str | None, tool_server: Any | None, call_context: Any = None, agent: str | None = None
    ) -> None:
        if self.closed:
            raise ClaudeCliSessionError("this Claude CLI session has been stopped")
        if agent is not None and agent not in self.agents:
            raise ClaudeCliSessionError(f"this Claude CLI was launched without the agent {agent!r}")
        if self.fail_prepare:
            raise ClaudeCliSessionError("the CLI refused the tool server")
        if agent != self.agent:
            self.switches.append(agent)
            self.agent = agent
        self.prepared.append((model, tool_server))
        self.contexts.append(call_context)

    async def release_tools(self, *, timeout: float) -> None:
        del timeout
        if self.closed:
            raise ClaudeCliSessionError("this Claude CLI session has been stopped")
        self.released += 1

    async def rewind(self, first_message_uuid: str, *, timeout: float) -> None:
        del timeout
        if self.closed:
            raise ClaudeCliSessionError("this Claude CLI session has been stopped")
        if self.rewind_raises is not None:
            raise self.rewind_raises
        if self.refuse_rewind:
            # What the CLI answers when its first-message rewind flag is off; it repeats on every
            # call, so the real session marks it structural.
            refusal = ClaudeCliSessionError("the Claude CLI refused to rewind: no preceding assistant")
            refusal.structural = True  # type: ignore[attr-defined]
            raise refusal
        self.rewinds.append(first_message_uuid)

    async def dispose(self, *, grace_seconds: float, abandoned: bool = False) -> None:
        del grace_seconds
        if self.closed:
            return
        self.abandoned.append(abandoned)
        self.dispose_contexts.append(contextvars.copy_context())
        self.closed = True
        if self.dispose_delay:
            await asyncio.sleep(self.dispose_delay)
        self.disposals += 1
        self.alive = False

    async def abandon(self, *, grace_seconds: float) -> None:
        del grace_seconds
        self.closed = True
        if self.abandon_raises is not None:
            raise self.abandon_raises
        self.abandons += 1
        self.alive = False

    def still_ours(self) -> bool:
        return self.pid is not None and self.alive


@pytest.fixture(autouse=True)
def _fresh_sessions() -> Any:
    FakeSession.instances = []
    yield
    FakeSession.instances = []


async def _factory(options: Any, *, key: str) -> Any:
    return await FakeSession.start(options, key=key)


def _pool(**kwargs: Any) -> ClaudeCliPool:
    settings: dict[str, Any] = {"session_factory": _factory, "checkout_timeout_seconds": 0.05, "idle_ttl_seconds": 0.0}
    settings.update(kwargs)
    return ClaudeCliPool(**settings)


async def _spares_started(pool: ClaudeCliPool) -> None:
    """wait for every spare the pool is starting in the background.

    A spare starts in a task of its own once a call has returned, so the test waits for every
    other task on the loop to finish -- except the reader loops of scripted CLIs
    (:data:`_CLI_READERS`), which run until their session is stopped. The pools these tests build
    have no idle reaper (``idle_ttl_seconds=0``), so a spare is the only other background work.

    :param pool: the pool
    :ptype pool: ClaudeCliPool
    """
    del pool
    # re-read after each completion: a reader created by a spare that is still connecting registers
    # itself on its first step, so a snapshot taken before that step names it as background work.
    while others := asyncio.all_tasks() - {asyncio.current_task()} - set(_CLI_READERS):
        await asyncio.wait(others, return_when=asyncio.FIRST_COMPLETED)


#: The reader task of every scripted CLI a test connected (:func:`_scripted_cli`). Each runs for its
#: session's life, so waiting for background work must not wait for them.
_CLI_READERS: weakref.WeakSet[asyncio.Task[Any]] = weakref.WeakSet()


async def _reaped(session: FakeSession, *, deadline_seconds: float = 5.0) -> None:
    """wait until the pool's idle reaper has stopped ``session``.

    The reaper runs no more often than once a second, whatever the TTL, so this polls rather than
    sleeping a fixed time.

    :param session: the idle session the reaper should stop
    :ptype session: FakeSession
    :param deadline_seconds: how long to wait before failing
    :ptype deadline_seconds: float
    :raises AssertionError: when the reaper has not stopped it by the deadline
    """
    deadline = time.monotonic() + deadline_seconds
    while session.disposals == 0:
        assert time.monotonic() < deadline, "the idle reaper never stopped a session past its TTL"
        await asyncio.sleep(0.05)


def _start_ticks(pid: int) -> int | None:
    """a process's start time in clock ticks, read from ``/proc`` independently of the pool.

    :param pid: the process
    :ptype pid: int
    :return: field 22 of ``/proc/<pid>/stat``, or ``None`` when it cannot be read
    :rtype: int | None
    """
    try:
        raw = open(f"/proc/{pid}/stat", encoding="utf-8").read()
    except OSError:
        return None
    return int(raw[raw.rfind(")") + 2 :].split()[19])


def _children_of(pid: int) -> list[int]:
    """the processes whose parent is ``pid``, read from ``/proc`` independently of the pool.

    :param pid: the parent
    :ptype pid: int
    :return: the child pids
    :rtype: list[int]
    """
    children: list[int] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            raw = open(f"/proc/{entry}/stat", encoding="utf-8").read()
        except OSError:
            continue
        if int(raw[raw.rfind(")") + 2 :].split()[1]) == pid:
            children.append(int(entry))
    return children


async def _pooling_is_on(pool: ClaudeCliPool, options: Any = None) -> bool:
    """whether the pool still takes a call on, rather than refusing it because pooling is off.

    A pool that turned pooling off refuses every checkout before it starts or prepares anything;
    any other outcome -- the call served, or its session failing to prepare -- is pooling at work.

    :param pool: the pool
    :ptype pool: ClaudeCliPool
    :param options: the call's launch options, default ones when ``None``
    :ptype options: Any
    :return: ``False`` only when the pool refused the call as pooling being off
    :rtype: bool
    """
    try:
        async with pool.checkout(options or Options(), token=TOKEN, tool_server=None):
            pass
    except ClaudeCliPoolExhausted as exc:
        if "pooling is off" in str(exc):
            return False
        raise
    except ClaudeCliSessionError:
        # NOSILENT: the pool took the call on and started or prepared a session for it; a session
        # that then fails is the outcome some of these scripted CLIs are built to produce.
        return True
    return True


async def _call(pool: ClaudeCliPool, options: Any = None, **checkout: Any) -> FakeSession:
    """one call that sends a message, as the chat model does; the session it ran on.

    :param pool: the pool
    :ptype pool: ClaudeCliPool
    :param options: the launch options, default ones when ``None``
    :ptype options: Any
    :param checkout: ``checkout`` keyword arguments; ``token`` and ``tool_server`` default
    :ptype checkout: Any
    :return: the session the call ran on
    :rtype: FakeSession
    """
    checkout.setdefault("token", TOKEN)
    checkout.setdefault("tool_server", None)
    async with pool.checkout(options or Options(), **checkout) as client:
        await client.query("hello")
        [session] = [s for s in FakeSession.instances if s.client is client.client]
    return session


class TestTheCliIsReused:
    async def test_a_second_call_gets_the_same_cli(self) -> None:
        pool = _pool()
        async with pool.checkout(Options(), token=TOKEN, tool_server=None) as first:
            pass
        async with pool.checkout(Options(), token=TOKEN, tool_server=None) as second:
            pass
        assert first.client is second.client, "the pool started a second CLI for an identical launch"
        assert len(FakeSession.instances) == 1
        await pool.aclose()

    async def test_each_call_is_told_what_its_cli_had_served_and_when_it_started(self) -> None:
        """what a failed call's error says ran it (``ModelProviderError.ran_on``)."""
        pool = _pool()
        async with pool.checkout(Options(), token=TOKEN, tool_server=None) as first:
            pass
        async with pool.checkout(Options(), token=TOKEN, tool_server=None) as second:
            pass
        [session] = FakeSession.instances
        assert (first.calls_served, second.calls_served) == (0, 1)
        assert first.pid == second.pid == session.pid
        assert first.started_at == second.started_at == session.started_at
        assert session.calls_served == 2
        await pool.aclose()

    async def test_a_call_is_told_which_system_prompts_its_cli_was_launched_with(self) -> None:
        pool = _pool()
        options = Options(system_prompt="You are terse.")
        async with pool.checkout(options, token=TOKEN, tool_server=None) as lent:
            pass
        [session] = FakeSession.instances
        assert lent.agents == session.agents == frozenset({agent_name("You are terse.")})
        await pool.aclose()

    async def test_the_conversation_is_rewound_to_the_calls_own_first_message(self) -> None:
        pool = _pool()
        session = await _call(pool)
        [sent] = session.client.sent
        assert sent["type"] == "user" and sent["message"] == {"role": "user", "content": "hello"}
        assert session.rewinds == [sent["uuid"]], "the conversation was not cut at the call's own message"
        await pool.aclose()

    async def test_a_session_is_never_reset_with_the_clear_command(self) -> None:
        """Found live: ``/clear`` leaves ``<command-name>/clear</command-name>`` in the next caller's
        input, and the model answered it instead of the person."""
        pool = _pool()
        session = await _call(pool)
        await _call(pool)
        assert all("/clear" not in json.dumps(message) for message in session.client.sent)
        await pool.aclose()

    async def test_a_call_that_sent_nothing_is_re_pooled_without_a_rewind(self) -> None:
        pool = _pool()
        async with pool.checkout(Options(), token=TOKEN, tool_server=None):
            pass
        assert FakeSession.instances[0].rewinds == []
        assert FakeSession.instances[0].disposals == 0
        await pool.aclose()

    async def test_a_different_model_reuses_the_cli_and_switches_it(self) -> None:
        """The model is a per-call setting (``set_model``), not a reason for a second CLI."""
        pool = _pool()
        async with pool.checkout(Options(model=DEFAULT_FAST_MODEL), token=TOKEN, tool_server=None):
            pass
        async with pool.checkout(Options(model=DEFAULT_CHAT_MODEL), token=TOKEN, tool_server=None):
            pass
        assert len(FakeSession.instances) == 1
        assert [m for m, _ in FakeSession.instances[0].prepared] == [DEFAULT_FAST_MODEL, DEFAULT_CHAT_MODEL]
        await pool.aclose()

    async def test_a_different_credential_gets_a_different_cli(self) -> None:
        pool = _pool()
        async with pool.checkout(Options(), token=TOKEN, tool_server=None):
            pass
        async with pool.checkout(Options(), token=OTHER_TOKEN, tool_server=None):
            pass
        assert len(FakeSession.instances) == 2
        await pool.aclose()


class TestAStartSaysItsThinkingAndEffort:
    async def test_each_start_logs_the_thinking_and_effort_it_launched_with_at_debug(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """so a reply shorter or slower than expected can be traced to the effort its CLI was started at."""
        pool = _pool()
        with caplog.at_level(logging.DEBUG, logger=claude_cli_pool.__name__):
            async with pool.checkout(
                Options(thinking={"type": "disabled"}, effort="low"), token=TOKEN, tool_server=None
            ):
                pass
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                pass
        said = [
            (record.levelno, getattr(record, "extra_data", {}))
            for record in caplog.records
            if record.getMessage() == "A pooled Claude CLI's thinking and effort"
        ]
        pids = [session.pid for session in FakeSession.instances]
        assert [(level, data.get("thinking"), data.get("effort"), data.get("pid")) for level, data in said] == [
            (logging.DEBUG, {"type": "disabled"}, "low", pids[0]),
            (logging.DEBUG, None, None, pids[1]),
        ]
        await pool.aclose()


class TestTheSystemPromptIsSwitchedAsAnAgent:
    """A launch-flag system prompt never changes, so a CLI launches with none and holds every prompt
    its key has seen as a named agent; a checkout switches to the call's. Measured live: the model
    then gets exactly the system blocks a CLI launched with that prompt sends."""

    async def test_a_cli_launches_with_no_system_prompt_and_the_calls_prompt_as_an_agent(self) -> None:
        pool = _pool()
        session = await _call(pool, Options(system_prompt="persona A"))
        assert session.options.system_prompt is None, "the prompt went to the CLI as a launch flag"
        assert session.options.agents == {agent_name("persona A"): "persona A"}
        assert session.switches == [agent_name("persona A")]
        await pool.aclose()

    async def test_calls_with_prompts_the_cli_knows_share_it_and_switch_between_them(self) -> None:
        pool = _pool()
        await _call(pool, Options(system_prompt="persona A"))
        await _call(pool, Options(system_prompt="persona B"))
        first, second = FakeSession.instances
        assert second.options.agents == {
            agent_name("persona A"): "persona A",
            agent_name("persona B"): "persona B",
        }, "a new prompt starts a CLI that holds it and every earlier one"
        third = await _call(pool, Options(system_prompt="persona A"))
        fourth = await _call(pool, Options(system_prompt="persona B"))
        assert third is second and fourth is second, "a CLI that knows both prompts was not shared"
        assert second.switches == [agent_name("persona B"), agent_name("persona A"), agent_name("persona B")]
        assert len(FakeSession.instances) == 2
        await pool.aclose()

    async def test_a_call_with_no_prompt_switches_the_agent_off(self) -> None:
        pool = _pool()
        session = await _call(pool, Options(system_prompt="persona A"))
        again = await _call(pool, Options(system_prompt=None))
        assert again is session
        assert session.switches == [agent_name("persona A"), None]
        await pool.aclose()

    async def test_at_the_per_key_cap_an_idle_cli_without_the_prompt_makes_room(self) -> None:
        pool = _pool(per_key=1)
        old = await _call(pool, Options(system_prompt="persona A"))
        new = await _call(pool, Options(system_prompt="persona B"))
        assert old.disposals == 1, "an idle CLI that cannot serve the call held the key's only slot"
        assert new is not old and pool.live_count == 1
        await pool.aclose()

    async def test_at_the_process_cap_an_idle_cli_without_the_prompt_makes_room(self) -> None:
        """Found measuring seven stage prompts on four sessions: sessions started before a prompt
        appeared sat idle while every call with it ran on a CLI of its own."""
        pool = _pool(max_sessions=1)
        old = await _call(pool, Options(system_prompt="persona A"))
        new = await _call(pool, Options(system_prompt="persona B"))
        assert old.disposals == 1, "an idle CLI that cannot serve the call held the process's only slot"
        assert new is not old and pool.live_count == 1
        await pool.aclose()

    async def test_an_idle_cli_that_knows_the_prompt_is_never_evicted_for_it(self) -> None:
        pool = _pool(max_sessions=1)
        first = await _call(pool, Options(system_prompt="persona A"))
        again = await _call(pool, Options(system_prompt="persona A"))
        assert again is first and first.disposals == 0
        await pool.aclose()

    async def test_a_key_holds_a_bounded_number_of_prompts(self) -> None:
        """Each new prompt starts a CLI defining every prompt its key holds; the count stops growing
        at the bound, and from then on the least recently used prompt is the one dropped."""
        pool = _pool(per_key=64, max_sessions=64)
        attempts = 100
        defined: list[int] = []
        for number in range(attempts):
            await _call(pool, Options(system_prompt=f"persona {number}"))
            defined.append(len(FakeSession.instances[-1].options.agents))
        bound = max(defined)
        assert bound < attempts, "a key kept every prompt it was ever sent"
        assert defined == [*range(1, bound + 1), *[bound] * (attempts - bound)], (
            "the count did not grow one per prompt and then hold at the bound"
        )
        newest = FakeSession.instances[-1]
        assert set(newest.options.agents) == {
            agent_name(f"persona {number}") for number in range(attempts - bound, attempts)
        }, "the prompts kept are not the most recently used ones"
        await pool.aclose()

    def test_a_system_prompt_is_not_part_of_the_launch_key(self) -> None:
        assert launch_key(Options(system_prompt="persona A"), TOKEN) == launch_key(
            Options(system_prompt="persona B"), TOKEN
        )

    def test_a_prompt_that_is_not_text_stays_in_the_key(self) -> None:
        """A preset that appends to Claude Code's own prompt cannot be switched as an agent."""
        preset_a = Options(system_prompt={"type": "preset", "preset": "claude_code", "append": "A"})  # type: ignore[arg-type]
        preset_b = Options(system_prompt={"type": "preset", "preset": "claude_code", "append": "B"})  # type: ignore[arg-type]
        assert launch_key(preset_a, TOKEN) != launch_key(preset_b, TOKEN)

    def test_an_agent_name_is_the_prompts_alone(self) -> None:
        assert agent_name("persona A") == agent_name("persona A")
        assert agent_name("persona A") != agent_name("persona B")
        assert "persona" not in agent_name("persona A")


class TestToolsBelongToTheCall:
    async def test_every_checkout_installs_that_calls_own_tool_server(self) -> None:
        """A tool server's handlers close over one conversation's tool objects; a stale one would
        run one conversation's tools on another's behalf."""
        pool = _pool()
        first_tools, second_tools = object(), object()
        async with pool.checkout(Options(), token=TOKEN, tool_server=first_tools):
            pass
        async with pool.checkout(Options(), token=TOKEN, tool_server=second_tools):
            pass
        session = FakeSession.instances[0]
        assert [server for _, server in session.prepared] == [first_tools, second_tools]
        await pool.aclose()

    async def test_a_call_with_no_tools_removes_the_previous_callers_tools(self) -> None:
        pool = _pool()
        async with pool.checkout(Options(), token=TOKEN, tool_server=object()):
            pass
        async with pool.checkout(Options(), token=TOKEN, tool_server=None):
            pass
        assert FakeSession.instances[0].prepared[-1] == (DEFAULT_FAST_MODEL, None)
        await pool.aclose()

    async def test_a_session_that_refuses_the_tool_server_is_disposed(self) -> None:
        pool = _pool()
        async with pool.checkout(Options(), token=TOKEN, tool_server=None):
            pass
        FakeSession.instances[0].fail_prepare = True
        with pytest.raises(ClaudeCliSessionError):
            async with pool.checkout(Options(), token=TOKEN, tool_server=object()):
                pass
        assert FakeSession.instances[0].disposals == 1
        assert pool.live_count == 0
        await pool.aclose()


class TestResponsesCannotCross:
    async def test_a_borrowed_session_is_not_handed_to_a_second_caller(self) -> None:
        pool = _pool(per_key=2)
        async with pool.checkout(Options(), token=TOKEN, tool_server=None) as first:
            async with pool.checkout(Options(), token=TOKEN, tool_server=None) as second:
                assert first.client is not second.client
        await pool.aclose()

    async def test_a_call_that_raises_disposes_the_session(self) -> None:
        pool = _pool()
        with pytest.raises(RuntimeError):
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                raise RuntimeError("the stream broke mid-answer")
        assert FakeSession.instances[0].disposals == 1
        assert FakeSession.instances[0].abandoned == [True], "a CLI left mid-answer must be killed, not waited on"
        assert FakeSession.instances[0].released == 0
        assert pool.live_count == 0
        await pool.aclose()

    async def test_a_cancelled_call_disposes_the_session(self) -> None:
        pool = _pool()
        entered = asyncio.Event()

        async def caller() -> None:
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                entered.set()
                await asyncio.sleep(3600)

        task = asyncio.create_task(caller())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert FakeSession.instances[0].disposals == 1, "a cancelled turn's half-read session went back in the pool"
        assert FakeSession.instances[0].abandoned == [True], "a cancelled turn's CLI must be killed, not waited on"
        assert pool.live_count == 0
        await pool.aclose()


class TestARefusedRewindStartsASpare:
    """The CLI grants a rewind to the first message only while its server-side flag is on. When it
    refuses, the session is stopped -- never handed on with a conversation in it -- and a spare is
    started in the background so the next call does not pay the start."""

    async def test_a_refused_rewind_stops_the_session_and_a_spare_takes_the_next_call(self) -> None:
        pool = _pool(session_factory=_refusing_factory())
        first = await _call(pool)
        await _spares_started(pool)
        assert first.disposals == 1, "a session whose rewind was refused was kept"
        assert first.abandoned == [False], "a call that finished leaves an idle CLI, which is disconnected first"
        assert len(FakeSession.instances) == 2, "no spare was started"
        spare = FakeSession.instances[1]
        assert spare.prepared == [], "a spare is started, never prepared, until a call takes it"
        second = await _call(pool)
        assert second is spare, "the next call started its own CLI while a spare waited"
        await pool.aclose()

    async def test_a_rewind_that_raises_anything_stops_the_session_and_the_call_still_succeeds(self) -> None:
        """The SDK surfaces a CLI that died mid-request as a bare ``Exception``."""
        pool = _pool(per_key=1)
        async with pool.checkout(Options(), token=TOKEN, tool_server=None) as client:
            await client.query("hello")
            FakeSession.instances[0].rewind_raises = Exception("the CLI exited during the rewind")
        await _spares_started(pool)
        assert FakeSession.instances[0].disposals == 1
        assert pool.live_count == 1, "the slot leaked, or no spare took it"
        await _call(pool)
        await pool.aclose()

    async def test_a_spare_starts_with_a_copy_of_the_calls_launch_options(self) -> None:
        pool = _pool(session_factory=_refusing_factory())
        options = Options(system_prompt="persona")
        await _call(pool, options)
        await _spares_started(pool)
        spare = FakeSession.instances[1]
        assert spare.options is not options, "a start adds its own marker; the call's options would carry it"
        assert spare.options.system_prompt is None
        assert spare.options.agents == {agent_name("persona"): "persona"}, "the spare cannot serve the prompt"
        assert options.system_prompt == "persona" and options.agents is None, "the call's options were changed"
        await pool.aclose()

    async def test_a_call_that_fails_starts_no_spare(self) -> None:
        pool = _pool()
        with pytest.raises(RuntimeError):
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                raise RuntimeError("the stream broke mid-answer")
        await _spares_started(pool)
        assert len(FakeSession.instances) == 1, "a failing CLI would be restarted after every failure"
        await pool.aclose()

    async def test_one_spare_waits_per_key(self) -> None:
        pool = _pool(per_key=2, session_factory=_refusing_factory())
        for _ in range(2):  # below the count that turns pooling off
            await _call(pool)
            await _spares_started(pool)
        assert pool.live_count == 1, "spares piled up for one key"
        await pool.aclose()

    async def test_a_spare_that_will_not_start_is_dropped_and_frees_its_slot(self) -> None:
        starts = 0

        async def second_start_fails(options: Any, *, key: str) -> Any:
            nonlocal starts
            starts += 1
            if starts > 1:
                raise ClaudeCliSessionError("could not start a Claude CLI")
            session = FakeSession(options, key)
            session.refuse_rewind = True
            return session

        pool = _pool(per_key=1, session_factory=second_start_fails)
        await _call(pool)
        await _spares_started(pool)
        assert pool.live_count == 0, "a spare that never started kept its slot"
        await pool.aclose()

    async def test_a_spare_does_not_inherit_the_call_that_finished(self) -> None:
        probe: contextvars.ContextVar[str] = contextvars.ContextVar("spare_probe", default="none")
        seen: list[str] = []

        async def factory(options: Any, *, key: str) -> Any:
            seen.append(probe.get())
            session = FakeSession(options, key)
            session.refuse_rewind = True
            return session

        pool = _pool(session_factory=factory)
        probe.set("the-finished-request")
        await _call(pool)
        await _spares_started(pool)
        assert seen == ["the-finished-request", "none"], "the spare carries a request that ended"
        await pool.aclose()

    async def test_closing_the_pool_stops_a_spare_that_is_still_starting(self) -> None:
        starting = asyncio.Event()
        starts = 0

        async def slow_second_start(options: Any, *, key: str) -> Any:
            nonlocal starts
            starts += 1
            if starts > 1:
                starting.set()
                await asyncio.sleep(3600)
            session = FakeSession(options, key)
            session.refuse_rewind = True
            return session

        pool = _pool(session_factory=slow_second_start)
        await _call(pool)
        await starting.wait()
        await pool.aclose()
        assert pool.live_count == 0
        assert len(FakeSession.instances) == 1, "a spare finished starting after the pool closed"


def _refusing_factory() -> Callable[..., Any]:
    """a session factory whose CLIs refuse every rewind, as a CLI with the flag off does.

    :return: the factory
    :rtype: Callable[..., Any]
    """

    async def factory(options: Any, *, key: str) -> Any:
        session = FakeSession(options, key)
        session.refuse_rewind = True
        return session

    return factory


class TestTheCapsHold:
    async def test_the_per_key_cap_holds(self) -> None:
        pool = _pool(per_key=1)
        async with pool.checkout(Options(), token=TOKEN, tool_server=None):
            with pytest.raises(ClaudeCliPoolExhausted):
                async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                    pass
        await pool.aclose()

    async def test_the_process_cap_holds_across_keys(self) -> None:
        pool = _pool(max_sessions=1, per_key=5)
        async with pool.checkout(Options(), token=TOKEN, tool_server=None):
            with pytest.raises(ClaudeCliPoolExhausted):
                async with pool.checkout(Options(), token=OTHER_TOKEN, tool_server=None):
                    pass
        await pool.aclose()

    async def test_a_waiting_caller_is_served_when_a_session_comes_back(self) -> None:
        pool = _pool(per_key=1, checkout_timeout_seconds=2.0)
        release = asyncio.Event()

        async def holder() -> None:
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                await release.wait()

        task = asyncio.create_task(holder())
        await asyncio.sleep(0.01)
        waiter = asyncio.create_task(self._borrow_once(pool))
        await asyncio.sleep(0.01)
        release.set()
        await task
        await waiter
        assert len(FakeSession.instances) == 1
        await pool.aclose()

    @staticmethod
    async def _borrow_once(pool: ClaudeCliPool) -> None:
        async with pool.checkout(Options(), token=TOKEN, tool_server=None):
            pass

    async def test_a_call_cancelled_while_its_cli_starts_frees_the_slot(self) -> None:
        """A turn stopped during the seconds a CLI takes to start must not strand its slot:
        a slot lost there is lost for the life of the process."""
        starting = asyncio.Event()
        starts = 0

        async def first_start_hangs(options: Any, *, key: str) -> Any:
            nonlocal starts
            starts += 1
            if starts == 1:
                starting.set()
                await asyncio.sleep(3600)
            return FakeSession(options, key)

        pool = _pool(per_key=1, session_factory=first_start_hangs)
        task = asyncio.create_task(self._borrow_once(pool))
        await starting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pool.live_count == 0
        await self._borrow_once(pool)
        assert len(FakeSession.instances) == 1, "the key's only slot was still held by the cancelled start"
        await pool.aclose()

    async def test_a_cli_that_will_not_start_frees_the_slot(self) -> None:
        async def broken_factory(options: Any, *, key: str) -> Any:
            raise ClaudeCliSessionError("could not start a Claude CLI")

        pool = _pool(per_key=1, session_factory=broken_factory)
        with pytest.raises(ClaudeCliSessionError):
            await self._borrow_once(pool)
        assert pool.live_count == 0
        await pool.aclose()


class TestNothingOutlivesTheProcess:
    async def test_closing_the_pool_disposes_every_idle_session(self) -> None:
        pool = _pool()
        async with pool.checkout(Options(), token=TOKEN, tool_server=None):
            pass
        await pool.aclose()
        assert FakeSession.instances[0].disposals == 1
        assert FakeSession.instances[0].abandoned == [False]

    async def test_shutdown_during_a_call_disposes_it_exactly_once(self) -> None:
        pool = _pool()
        async with pool.checkout(Options(), token=TOKEN, tool_server=None):
            await pool.aclose()
        assert FakeSession.instances[0].disposals == 1, "the borrower's cleanup signalled a dead session again"
        assert FakeSession.instances[0].abandoned == [True], "a CLI on loan at shutdown is mid-call: killed first"

    async def test_an_idle_session_past_its_ttl_is_evicted(self) -> None:
        pool = _pool(idle_ttl_seconds=0.01)
        async with pool.checkout(Options(), token=TOKEN, tool_server=None):
            pass
        await _reaped(FakeSession.instances[0])
        assert FakeSession.instances[0].disposals == 1
        assert FakeSession.instances[0].abandoned == [False]
        assert pool.live_count == 0
        await pool.aclose()

    async def test_the_reaper_does_not_inherit_the_request_that_started_it(self) -> None:
        probe: contextvars.ContextVar[str] = contextvars.ContextVar("request_probe", default="none")
        probe.set("the-request-that-started-it")
        pool = _pool(idle_ttl_seconds=0.01)
        try:
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                pass
            session = FakeSession.instances[0]
            await _reaped(session)
            [stopped_in] = session.dispose_contexts
            assert stopped_in.get(probe, "none") == "none", "the reaper carries the request that started it"
        finally:
            await pool.aclose()


class TestTheLaunchKey:
    def test_the_model_and_the_tool_server_are_not_part_of_it(self) -> None:
        a = Options(model=DEFAULT_FAST_MODEL, mcp_servers={"langchain-tools": object()})
        b = Options(model=DEFAULT_CHAT_MODEL, mcp_servers={})
        assert launch_key(a, TOKEN) == launch_key(b, TOKEN)

    @pytest.mark.parametrize(
        "change",
        [
            {"tools": ["WebSearch"]},
            {"permission_mode": "default"},
            {"max_turns": 99},
            {"cwd": "/elsewhere"},
            {"extra_args": {}},
        ],
    )
    def test_every_launch_time_option_is(self, change: dict[str, Any]) -> None:
        assert launch_key(Options(), TOKEN) != launch_key(Options(**change), TOKEN)

    def test_the_credential_is_part_of_it_and_the_token_is_not_in_it(self) -> None:
        assert launch_key(Options(), TOKEN) != launch_key(Options(), OTHER_TOKEN)
        assert "aaaaaaaa" not in launch_key(Options(), TOKEN)


class TestTheOrphanSweep:
    """Real processes, because the sweep's whole job is killing real ones."""

    @staticmethod
    def _dead_pid() -> int:
        for candidate in range(4_000_000, 4_000_200):
            if not os.path.exists(f"/proc/{candidate}"):
                return candidate
        pytest.skip("no free pid to stand in for a dead owner")
        raise AssertionError("unreachable")

    @staticmethod
    def _marked_child(marker: str) -> subprocess.Popen[bytes]:
        """A child carrying ``marker``, returned once the sweep can read it there.

        ``Popen`` returns when the exec closes its error pipe, which the kernel does before it lays out the new
        program's environment: read straight away, ``/proc/<pid>/environ`` is empty about one time in ten (219 of
        2,000 spawns on a dev host), and a sweep then passes the child by as unmarked (CI, 2026-10-18: "found
        nothing" beside a live orphan).
        """
        env = dict(os.environ)
        env[POOL_MARKER_ENV] = marker
        child = subprocess.Popen(["sleep", "60"], env=env)
        needle = f"{POOL_MARKER_ENV}={marker}".encode()
        deadline = time.monotonic() + 5
        while True:
            try:
                with open(f"/proc/{child.pid}/environ", "rb") as environ:
                    if needle in environ.read().split(b"\0"):
                        return child
            except OSError:
                # NOSILENT: a child mid-exec may refuse the read; the deadline below bounds the wait.
                pass
            if time.monotonic() >= deadline:
                child.kill()
                child.wait(timeout=5)
                raise AssertionError("the child never showed its marker, so the sweep could not see it")
            time.sleep(0.01)

    def test_it_kills_a_cli_whose_owner_is_gone(self) -> None:
        if not os.path.isdir("/proc"):
            pytest.skip("the sweep needs /proc")
        orphan = self._marked_child(f"{self._dead_pid()}:0:orphaned")
        try:
            assert sweep_orphaned_claude_clis(grace_seconds=1.0) >= 1
            orphan.wait(timeout=5)
            assert orphan.poll() is not None, "an orphaned CLI survived the sweep"
        finally:
            if orphan.poll() is None:
                orphan.kill()
                orphan.wait(timeout=5)

    def test_it_leaves_a_live_owners_cli_alone(self) -> None:
        if not os.path.isdir("/proc"):
            pytest.skip("the sweep needs /proc")
        own = f"{os.getpid()}:{_start_ticks(os.getpid()) or 0}:mine"
        child = self._marked_child(own)
        try:
            sweep_orphaned_claude_clis(grace_seconds=1.0)
            time.sleep(0.2)
            assert child.poll() is None, "the sweep killed a live process's CLI"
        finally:
            child.kill()
            child.wait(timeout=5)

    def test_it_leaves_unmarked_processes_alone(self) -> None:
        if not os.path.isdir("/proc"):
            pytest.skip("the sweep needs /proc")
        env = {k: v for k, v in os.environ.items() if k != POOL_MARKER_ENV}
        bystander = subprocess.Popen(["sleep", "60"], env=env)
        try:
            sweep_orphaned_claude_clis(grace_seconds=1.0)
            time.sleep(0.2)
            assert bystander.poll() is None, "the sweep signalled something it did not start"
        finally:
            bystander.kill()
            bystander.wait(timeout=5)

    def test_it_leaves_a_cli_in_another_pid_namespace_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A host's sweep sees a container's CLIs, and the owner pid in their marker names nothing
        there: a dead owner, read from another namespace, is no evidence. The sweep is told which
        child lives elsewhere; the orphan beside it, told local, is the one it kills. What it kills is
        recorded rather than done, so the verdict does not hang on the children staying alive: another
        sweep on the machine (a 0.70.0 host app, 2026-10-18) killed the spared child mid-test."""
        if not os.path.isdir("/proc"):
            pytest.skip("the sweep needs /proc")
        dead = self._dead_pid()
        elsewhere = self._marked_child(f"{dead}:0:in-a-container")
        local = self._marked_child(f"{dead}:0:orphaned")
        killed: list[int] = []

        def _kill(pid: int, **_: object) -> int:
            killed.append(pid)
            return 1

        monkeypatch.setattr(claude_cli_pool, "kill_process_tree", _kill)
        try:
            sweep_orphaned_claude_clis(grace_seconds=1.0, elsewhere=lambda pid: pid != local.pid)
            assert killed == [local.pid], (
                f"the sweep killed {killed}; only the local orphan {local.pid} was its to kill"
            )
        finally:
            for child in (elsewhere, local):
                child.kill()
                child.wait(timeout=5)

    def test_by_default_it_leaves_a_cli_in_a_real_child_pid_namespace_alone(self) -> None:
        """The default check against a real namespace, made unprivileged with ``unshare``: the CLI
        inside has a dead owner in its marker and is still left alone. Only the process inside the
        namespace carries the marker, so ``unshare`` itself is not an orphan here."""
        if not os.path.isdir("/proc"):
            pytest.skip("the sweep needs /proc")
        unshare = shutil.which("unshare")
        if unshare is None:
            pytest.skip("no unshare to make a pid namespace with")
        command = [unshare, "--user", "--map-root-user", "--pid", "--kill-child"]
        probe = subprocess.run([*command, "true"], capture_output=True, timeout=10, check=False)
        if probe.returncode != 0:
            pytest.skip(f"this host cannot make an unprivileged pid namespace: {probe.stderr.decode().strip()}")
        marker = f"{self._dead_pid()}:0:in-a-namespace-{uuid.uuid4().hex}"
        outer = subprocess.Popen([*command, "env", f"{POOL_MARKER_ENV}={marker}", "sleep", "60"])
        try:
            inner = self._pid_marked(marker)
            sweep_orphaned_claude_clis(grace_seconds=1.0)
            time.sleep(0.2)
            assert os.path.exists(f"/proc/{inner}"), "the sweep killed a CLI in a child pid namespace"
        finally:
            outer.kill()
            outer.wait(timeout=5)

    @staticmethod
    def _pid_marked(marker: str) -> int:
        """The pid, numbered here, of the one process whose marker is ``marker``, as the sweep reads it."""
        needle = f"{POOL_MARKER_ENV}={marker}".encode()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                try:
                    with open(f"/proc/{entry}/environ", "rb") as environ:
                        if needle in environ.read().split(b"\0"):
                            return int(entry)
                except OSError:
                    continue
            time.sleep(0.05)
        raise AssertionError("the process in the namespace never showed its marker, so the sweep could not see it")

    def test_a_recycled_pid_does_not_make_a_stale_cli_look_owned(self) -> None:
        """A marker naming a LIVE pid with a start time that is not that process's is an orphan: the
        owner it names is gone and its pid was reused. The live owner's own CLI is pinned above."""
        if not os.path.isdir("/proc"):
            pytest.skip("the sweep needs /proc")
        assert _start_ticks(os.getpid()) != 1, "this process cannot stand in for a recycled pid"
        stale = self._marked_child(f"{os.getpid()}:1:stale")
        try:
            assert sweep_orphaned_claude_clis(grace_seconds=1.0) >= 1
            stale.wait(timeout=5)
            assert stale.poll() is not None, "a CLI whose owner's pid was recycled looked owned"
        finally:
            if stale.poll() is None:
                stale.kill()
                stale.wait(timeout=5)

    def _assert_left_running(self, marker: str, caplog: pytest.LogCaptureFixture, *, unknown: bool = True) -> None:
        """the sweep, run over a CLI carrying ``marker``, leaves it running -- saying so when its owner is unknown."""
        child = self._marked_child(marker)
        try:
            with caplog.at_level("WARNING", logger="threetears.models.claude_cli_pool"):
                sweep_orphaned_claude_clis(grace_seconds=1.0)
            time.sleep(0.2)
            assert child.poll() is None, f"the sweep killed a CLI it could not show orphaned ({marker!r})"
            assert not unknown or any(
                "Leaving a pooled Claude CLI running" in record.getMessage()
                and getattr(record, "extra_data", {}).get("pid") == child.pid
                for record in caplog.records
            ), "the CLI was left running without a word"
            if unknown:
                # other marked CLIs on this host may be counted too, so at least this one
                [summary] = [
                    r for r in caplog.records if r.getMessage().startswith("Orphaned Claude CLI sweep finished")
                ]
                assert summary.levelname == "WARNING"
                assert getattr(summary, "extra_data", {}).get("owner_unknown", 0) >= 1
                assert (REGISTRY.get_sample_value("claude_cli_sweep_owner_unknown") or 0) >= 1
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)

    @pytest.mark.parametrize("marker", ["garbage", "not-a-pid:0:x", "12:not-ticks:x"])
    def test_a_marker_that_names_no_owner_is_left_running(self, marker: str, caplog: pytest.LogCaptureFixture) -> None:
        """an unreadable marker read as an owner gone, and the CLI and its tree were killed."""
        if not os.path.isdir("/proc"):
            pytest.skip("the sweep needs /proc")
        self._assert_left_running(marker, caplog)

    def test_an_owner_this_user_may_not_signal_is_not_read_as_gone(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """``kill(pid, 0)`` refused with EPERM means the owner exists; it read as "gone"."""
        if not os.path.isdir("/proc"):
            pytest.skip("the sweep needs /proc")
        owner = os.getpid()
        real_kill = os.kill

        def _kill(pid: int, sig: int) -> None:
            if pid == owner and sig == 0:
                raise PermissionError(1, "Operation not permitted")
            real_kill(pid, sig)

        monkeypatch.setattr(os, "kill", _kill)
        self._assert_left_running(f"{owner}:{_start_ticks(owner) or 0}:another-users-worker", caplog, unknown=False)

    @pytest.mark.parametrize(
        "hidden",
        [FileNotFoundError(2, "No such file or directory"), PermissionError(13, "Permission denied")],
        ids=["hidepid-hides-it", "hidepid-refuses-it"],
    )
    def test_an_owner_that_refuses_signal_0_and_hides_its_proc_stat_is_not_read_as_gone(
        self, hidden: OSError, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """under ``hidepid``, another user's live owner refuses signal 0 AND has no readable ``/proc`` entry."""
        if not os.path.isdir("/proc"):
            pytest.skip("the sweep needs /proc")
        owner = os.getpid()
        ticks = _start_ticks(owner)
        assert ticks, "this process's start time cannot be read, so it cannot stand in for a live owner"
        hidden_stat = Path(f"/proc/{owner}/stat")
        real_kill, real_read_text = os.kill, Path.read_text

        def _kill(pid: int, sig: int) -> None:
            if pid == owner and sig == 0:
                raise PermissionError(1, "Operation not permitted")
            real_kill(pid, sig)

        def _read_text(self: Path, *args: Any, **kwargs: Any) -> str:
            if self == hidden_stat:
                raise type(hidden)(hidden.errno, hidden.strerror, str(self))
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(os, "kill", _kill)
        monkeypatch.setattr(Path, "read_text", _read_text)
        self._assert_left_running(f"{owner}:{ticks}:another-users-worker", caplog)

    def test_an_environment_that_cannot_be_read_is_contained_and_left_alone(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """an I/O error reading ``/proc/<pid>/environ`` is not "by design"; it is counted, never a kill."""
        if not os.path.isdir("/proc"):
            pytest.skip("the sweep needs /proc")
        orphan = self._marked_child(f"{self._dead_pid()}:0:orphaned")
        unreadable = Path(f"/proc/{orphan.pid}/environ")
        real_read_bytes = Path.read_bytes

        def _read_bytes(self: Path) -> bytes:
            if self == unreadable:
                raise OSError(5, "Input/output error", str(self))
            return real_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", _read_bytes)
        try:
            with caplog.at_level("WARNING", logger="threetears.models.claude_cli_pool"):
                sweep_orphaned_claude_clis(grace_seconds=1.0)
            time.sleep(0.2)
            assert orphan.poll() is None, "a process whose environment could not be read was killed"
            assert any(
                "Could not read a process's environment" in r.getMessage()
                and getattr(r, "extra_data", {}).get("pid") == orphan.pid
                and getattr(r, "extra_data", {}).get("contained_site")
                for r in caplog.records
            ), "the unreadable environment was not contained"
        finally:
            if orphan.poll() is None:
                orphan.kill()
            orphan.wait(timeout=5)

    def test_an_owner_whose_proc_stat_cannot_be_read_is_not_read_as_gone(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """a failed ``/proc/<owner>/stat`` read had no start time to match, and the live owner's CLI was killed."""
        if not os.path.isdir("/proc"):
            pytest.skip("the sweep needs /proc")
        owner = os.getpid()
        ticks = _start_ticks(owner)
        assert ticks, "this process's start time cannot be read, so it cannot stand in for a live owner"
        unreadable = Path(f"/proc/{owner}/stat")
        real_read_text = Path.read_text

        def _read_text(self: Path, *args: Any, **kwargs: Any) -> str:
            if self == unreadable:
                raise OSError(5, "Input/output error", str(self))
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _read_text)
        self._assert_left_running(f"{owner}:{ticks}:mine", caplog)

    def test_killing_a_cli_takes_its_children_with_it(self) -> None:
        if not os.path.isdir("/proc"):
            pytest.skip("the descendant walk needs /proc")
        parent = subprocess.Popen(["sh", "-c", "sleep 60 & wait"])
        try:
            deadline = time.monotonic() + 5
            children: list[int] = []
            while time.monotonic() < deadline:
                children = _children_of(parent.pid)
                if children:
                    break
                time.sleep(0.05)
            assert children, "the test's own child never started"
            kill_process_tree(parent.pid, grace_seconds=1.0)
            parent.wait(timeout=5)
            deadline = time.monotonic() + 5  # a child is gone once whoever inherited it has collected it
            while any(os.path.exists(f"/proc/{pid}") for pid in children) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert all(not os.path.exists(f"/proc/{pid}") for pid in children), "a CLI's child outlived the CLI"
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=5)

    def test_a_cli_that_exits_at_its_sigterm_is_not_waited_on_for_its_grace(self) -> None:
        """Its parent has not collected it yet, so it lingers as a zombie: exited, nothing left to stop."""
        if not os.path.isdir("/proc"):
            pytest.skip("telling an exited process from a running one needs /proc")
        cli = subprocess.Popen(["sleep", "60"])
        try:
            started = time.monotonic()
            assert kill_process_tree(cli.pid, grace_seconds=30.0) == 1
            took = time.monotonic() - started
            assert took < 10.0, f"the kill waited {took:.1f}s of its 30s grace on a CLI that had already exited"
        finally:
            if cli.poll() is None:
                cli.kill()
            cli.wait(timeout=5)


class TestIdleCapacityIsNotHoarded:
    async def test_an_idle_session_of_another_key_makes_room_at_the_cap(self) -> None:
        """Found live: four keys each left one idle session in a four-session pool, and the fifth
        key's call ran on its own CLI "because every session is busy" -- none was."""
        pool = _pool(max_sessions=2, per_key=2)
        async with pool.checkout(Options(permission_mode="router"), token=TOKEN, tool_server=None):
            pass
        async with pool.checkout(Options(permission_mode="conversation"), token=TOKEN, tool_server=None):
            pass
        async with pool.checkout(Options(permission_mode="arguments"), token=TOKEN, tool_server=None):
            pass
        router, conversation, arguments = FakeSession.instances
        assert router.disposals == 1, "the longest-idle session was not the one that made room"
        assert conversation.disposals == 0
        assert arguments.disposals == 0
        assert pool.live_count == 2
        await pool.aclose()

    async def test_a_busy_session_is_never_evicted(self) -> None:
        pool = _pool(max_sessions=1, per_key=1)
        async with pool.checkout(Options(permission_mode="router"), token=TOKEN, tool_server=None):
            with pytest.raises(ClaudeCliPoolExhausted):
                async with pool.checkout(Options(permission_mode="conversation"), token=TOKEN, tool_server=None):
                    pass
        assert FakeSession.instances[0].disposals == 0
        await pool.aclose()

    def test_a_started_session_logs_which_launch_fields_it_was_keyed_on(self) -> None:
        from threetears.models.claude_cli_pool import launch_fingerprint

        a = launch_fingerprint(Options(permission_mode="persona A"))
        b = launch_fingerprint(Options(permission_mode="persona B"))
        differing = {name for name in a if a[name] != b[name]}
        assert differing == {"permission_mode"}
        assert "persona" not in str(a), "an option's value leaked into the log"


class TestFailuresTheReviewFound:
    async def test_a_stop_during_an_eviction_does_not_strand_the_victims_slot(self) -> None:
        pool = _pool(max_sessions=1, per_key=1, checkout_timeout_seconds=5.0)
        async with pool.checkout(Options(permission_mode="router"), token=TOKEN, tool_server=None):
            pass
        victim = FakeSession.instances[0]
        victim.dispose_delay = 0.2

        async def caller() -> None:
            async with pool.checkout(Options(permission_mode="conversation"), token=TOKEN, tool_server=None):
                pass

        task = asyncio.create_task(caller())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.3)
        assert victim.disposals == 1, "the evicted session's disposal was abandoned"
        assert pool.live_count == 0, "the victim's slot leaked"
        await pool.aclose()

    async def test_an_idle_session_holds_none_of_the_last_callers_tools(self) -> None:
        pool = _pool()
        async with pool.checkout(Options(), token=TOKEN, tool_server=object()):
            pass
        assert FakeSession.instances[0].released == 1
        await pool.aclose()

    async def test_the_borrowers_context_reaches_prepare(self) -> None:
        pool = _pool()
        marker = contextvars.copy_context()
        async with pool.checkout(Options(), token=TOKEN, tool_server=object(), call_context=marker):
            pass
        assert FakeSession.instances[0].contexts == [marker]
        await pool.aclose()


class TestAToolCallRunsInItsBorrowersContext:
    """Found by review, reproduced: a reused CLI ran every tool call in the context of the caller that
    STARTED it, because the SDK spawns tool calls from a reader task created at connect time. A second
    conversation's interrupt landed in the first conversation's list and its graph never paused."""

    async def test_a_tool_call_from_the_readers_context_sees_the_borrowers_values(self) -> None:
        pytest.importorskip("claude_agent_sdk")
        from claude_agent_sdk import create_sdk_mcp_server, tool
        from .claude_cli_recorder import tool_call_on

        from threetears.models.claude_cli_pool import bind_tool_server_to_context

        whose: contextvars.ContextVar[str] = contextvars.ContextVar("whose_call", default="nobody")
        captured: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("captured", default=None)
        seen: list[str] = []

        @tool("probe", "Report whose call this is.", {})
        async def probe(args: dict[str, Any]) -> dict[str, Any]:
            seen.append(whose.get())
            bucket = captured.get()
            if bucket is not None:
                bucket.append("interrupt")
            return {"content": [{"type": "text", "text": "ok"}]}

        server = create_sdk_mcp_server(name="langchain-tools", tools=[probe])["instance"]

        # Conversation A started the CLI: the SDK's reader task, and so every tool call it spawns,
        # carries A's context.
        reader_context = contextvars.Context()
        reader_context.run(whose.set, "conversation-A")

        # Conversation B borrows it.
        b_bucket: list[str] = []
        whose.set("conversation-B")
        captured.set(b_bucket)
        bound = bind_tool_server_to_context(server, contextvars.copy_context())

        await asyncio.create_task(tool_call_on(bound, "probe", {}), context=reader_context)

        assert seen == ["conversation-B"], "the tool ran in the conversation that started the CLI"
        assert b_bucket == ["interrupt"], "the borrower's interrupt was captured somewhere it will never be read"

    async def test_concurrent_tool_calls_in_one_turn_do_not_collide(self) -> None:
        pytest.importorskip("claude_agent_sdk")
        from claude_agent_sdk import create_sdk_mcp_server, tool
        from .claude_cli_recorder import tool_call_on

        from threetears.models.claude_cli_pool import bind_tool_server_to_context

        @tool("slow", "Wait briefly.", {})
        async def slow(args: dict[str, Any]) -> dict[str, Any]:
            await asyncio.sleep(0.01)
            return {"content": [{"type": "text", "text": "ok"}]}

        server = create_sdk_mcp_server(name="langchain-tools", tools=[slow])["instance"]
        bound = bind_tool_server_to_context(server, contextvars.copy_context())
        await asyncio.gather(*(tool_call_on(bound, "slow", {}) for _ in range(3)))


class TestWhatMayShareACli:
    def test_a_call_carrying_callables_is_not_pooled(self) -> None:
        from threetears.models.claude_cli_pool import poolable

        @dataclass
        class WithHooks(Options):
            hooks: Any = None

        assert poolable(Options())
        assert not poolable(WithHooks(hooks={"PreToolUse": [object()]}))

    async def test_a_call_that_cannot_be_pooled_is_refused_so_it_falls_back(self) -> None:
        @dataclass
        class Resumed(Options):
            resume: str | None = None

        pool = _pool()
        with pytest.raises(ClaudeCliPoolExhausted, match="cannot share"):
            async with pool.checkout(Resumed(resume="session-1"), token=TOKEN, tool_server=None):
                pass
        assert FakeSession.instances == []
        await pool.aclose()

    def test_an_option_a_call_can_set_per_call_changes_the_key(self) -> None:
        """The base package accepts any option as a per-call override; every one must reach the key."""

        @dataclass
        class WithThinking(Options):
            max_thinking_tokens: int | None = None

        assert launch_key(WithThinking(), TOKEN) != launch_key(WithThinking(max_thinking_tokens=8000), TOKEN)

    def test_the_credential_in_the_environment_is_keyed_by_digest(self) -> None:
        a = Options(env={"CLAUDE_CODE_OAUTH_TOKEN": TOKEN})
        b = Options(env={"CLAUDE_CODE_OAUTH_TOKEN": OTHER_TOKEN})
        assert launch_key(a, None) != launch_key(b, None)
        assert "aaaaaaaa" not in str(claude_cli_pool.launch_fingerprint(a))

    def test_the_pool_marker_does_not_change_the_key(self) -> None:
        a = Options(env={POOL_MARKER_ENV: "1:2:one"})
        b = Options(env={POOL_MARKER_ENV: "1:2:two"})
        assert launch_key(a, TOKEN) == launch_key(b, TOKEN)


class TestTheSdkSurfaceMoving:
    async def test_repeated_structural_failures_turn_pooling_off(self) -> None:
        async def factory(options: Any, *, key: str) -> Any:
            session = FakeSession(options, key)

            async def moved(**kwargs: Any) -> None:
                error = ClaudeCliSessionError("could not prepare: '_query' has no attribute")
                error.structural = True  # type: ignore[attr-defined]
                raise error

            session.prepare = moved  # type: ignore[method-assign]
            return session

        pool = _pool(session_factory=factory, per_key=5, max_sessions=5)
        for _ in range(3):
            with pytest.raises(ClaudeCliSessionError):
                async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                    pass
        with pytest.raises(ClaudeCliPoolExhausted, match="pooling is off"):
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                pass
        assert len(FakeSession.instances) == 3, "it kept starting CLIs it could not prepare"
        await pool.aclose()

    async def test_an_ordinary_failure_does_not(self) -> None:
        pool = _pool(per_key=5, max_sessions=5)
        for _ in range(4):
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                pass
            FakeSession.instances[-1].fail_prepare = True
            with pytest.raises(ClaudeCliSessionError):
                async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                    pass
        assert await _pooling_is_on(pool), "ordinary failures turned pooling off"
        await pool.aclose()


class TestAToolCallThroughTheSdksOwnDispatch:
    """The context fix, pinned through the SDK's real ``tools/call`` routing rather than by calling the
    handler directly: the SDK's reader task carries the conversation that STARTED the CLI, while a
    second conversation holds it. A handler on the borrowed session must run in the borrower's."""

    async def test_the_borrowers_config_is_the_one_a_handler_sees(self) -> None:
        sdk = pytest.importorskip("claude_agent_sdk")
        from claude_agent_sdk import create_sdk_mcp_server
        from claude_agent_sdk import tool as sdk_tool
        from langchain_core.runnables.config import ensure_config, var_child_runnable_config

        seen_config: list[str | None] = []

        @sdk_tool("confirm", "Ask a human to confirm.", {"type": "object", "properties": {"x": {"type": "string"}}})
        async def confirm(args: dict[str, Any]) -> dict[str, Any]:
            seen_config.append(ensure_config().get("configurable", {}).get("who"))
            return {"content": [{"type": "text", "text": "ok"}]}

        instance = create_sdk_mcp_server(name="langchain-tools", version="1.0.0", tools=[confirm])["instance"]

        class CliSendingOneToolCall(sdk.Transport):  # type: ignore[misc,name-defined]
            """the CLI's end of stdin/stdout: answers the SDK's own control requests, sends one
            ``tools/call`` when told to, and records the SDK's answer to it."""

            def __init__(self) -> None:
                self.inbox: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
                self.answered = asyncio.Event()
                self.answers: list[dict[str, Any]] = []

            async def connect(self) -> None:
                return None

            async def write(self, data: str) -> None:
                message = json.loads(data)
                if message.get("type") == "control_request":
                    # the SDK's initialize handshake and the checkout's mcp_set_servers: answered as
                    # the CLI does
                    response = {"subtype": "success", "request_id": message["request_id"], "response": {}}
                    await self.inbox.put({"type": "control_response", "response": response})
                elif message.get("type") == "control_response":
                    self.answers.append(message)
                    if message.get("response", {}).get("request_id") == "call-1":
                        self.answered.set()

            def _mcp(self, request_id: str, payload: dict[str, Any]) -> None:
                self.inbox.put_nowait(
                    {
                        "type": "control_request",
                        "request_id": request_id,
                        "request": {"subtype": "mcp_message", "server_name": "langchain-tools", "message": payload},
                    }
                )

            def send_tool_call(self) -> None:
                # as the CLI does after mcp_set_servers: the MCP handshake, then the call. SDK 0.2.163
                # serves an in-process server over a real MCP session, which answers nothing before it.
                self._mcp(
                    "init-1",
                    {
                        "jsonrpc": "2.0",
                        "id": 0,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {},
                            "clientInfo": {"name": "cli", "version": "1"},
                        },
                    },
                )
                self._mcp("init-2", {"jsonrpc": "2.0", "method": "notifications/initialized"})
                self.inbox.put_nowait(
                    {
                        "type": "control_request",
                        "request_id": "call-1",
                        "request": {
                            "subtype": "mcp_message",
                            "server_name": "langchain-tools",
                            "message": {
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "tools/call",
                                "params": {"name": "confirm", "arguments": {"x": "y"}},
                            },
                        },
                    }
                )

            async def read_messages(self) -> Any:
                while (message := await self.inbox.get()) is not None:
                    yield message

            async def close(self) -> None:
                await self.inbox.put(None)

            def is_ready(self) -> bool:
                return True

            async def end_input(self) -> None:
                return None

        def become(who: str) -> None:
            var_child_runnable_config.set({"configurable": {"who": who}})

        transport = CliSendingOneToolCall()
        client = sdk.ClaudeSDKClient(transport=transport)

        # Conversation A connects the CLI: the SDK's reader task, and every tool call it spawns,
        # carries A's context.
        reader_context = contextvars.Context()
        reader_context.run(become, "A")
        await asyncio.create_task(client.connect(), context=reader_context)

        session = PooledCliSession(client, key="k", pid=None, marker="m")

        async def borrower() -> None:
            # the pool's own checkout path: the borrower's tool server, bound to its context
            become("B")
            await session.prepare(model=None, tool_server=instance, call_context=contextvars.copy_context())

        await asyncio.create_task(borrower())
        try:
            transport.send_tool_call()
            await asyncio.wait_for(transport.answered.wait(), timeout=5)
        finally:
            await client.disconnect()

        assert seen_config == ["B"], "the handler saw the conversation that started the CLI"
        [answer] = [a for a in transport.answers if a["response"].get("request_id") == "call-1"]
        assert answer["response"]["subtype"] == "success", f"the SDK did not route the call: {answer!r}"


class TestReturningASessionIsBounded:
    async def test_the_tool_release_on_return_uses_the_short_reset_timeout(self) -> None:
        seen: list[float] = []
        pool = _pool(reset_timeout_seconds=1.5)
        async with pool.checkout(Options(), token=TOKEN, tool_server=None):
            session = FakeSession.instances[0]

            async def record(*, timeout: float) -> None:
                seen.append(timeout)

            session.release_tools = record  # type: ignore[method-assign]
        assert seen == [1.5], "a hung CLI could hold a finished call for the control request's default 30 s"
        await pool.aclose()

    def test_a_session_store_is_caller_state_and_not_pooled(self) -> None:
        from threetears.models.claude_cli_pool import poolable

        @dataclass
        class WithStore(Options):
            session_store: Any = None

        assert not poolable(WithStore(session_store=object()))


class TestAPoolServesOneEventLoop:
    """a call on another loop runs on its own CLI instead of failing on the pool's loop-bound state.

    a sync ``invoke`` runs its own event loop on its caller's thread, so a consumer calling
    models from several threads reaches the one process-wide pool from several loops. the pool's
    condition binds to the first loop that waits on it; before the fix, a second loop that then
    had to wait raised ``RuntimeError`` ("bound to a different event loop"), which no caller
    treats as "use your own CLI", and the model call failed.
    """

    def test_a_second_loop_contending_for_the_pool_is_refused_as_exhaustion(self) -> None:
        pool = _pool(per_key=1)
        holding = threading.Event()
        release = threading.Event()
        outcome: dict[str, BaseException | str] = {}

        async def owner() -> None:
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                # a second call on this loop waits on the condition, which binds it to this loop
                with pytest.raises(ClaudeCliPoolExhausted):
                    async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                        pass
                holding.set()
                await asyncio.to_thread(release.wait, 10)
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                outcome["owner_after"] = "served"
            await pool.aclose()

        async def other() -> None:
            try:
                async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                    outcome["other"] = "served"
            except BaseException as exc:  # noqa: BLE001 -- the assertion below names whatever it was
                outcome["other"] = exc

        def run_owner() -> None:
            asyncio.run(owner())

        def run_other() -> None:
            holding.wait(10)
            try:
                asyncio.run(other())
            finally:
                release.set()

        threads = [threading.Thread(target=run_owner), threading.Thread(target=run_other)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert isinstance(outcome.get("other"), ClaudeCliPoolExhausted), (
            f"a call on another loop must fall back to its own CLI, got {outcome.get('other')!r}"
        )
        assert "another event loop" in str(outcome["other"])
        assert outcome.get("owner_after") == "served", "the owning loop must still be served afterwards"
        assert len(FakeSession.instances) == 1, "the refused loop must not have started a session"

    def test_a_second_live_loop_is_refused_even_when_a_session_is_idle(self) -> None:
        """an idle session's client reads on the loop it connected on, so it is never handed to another.

        the serving loop is open but not running between its calls, as an application loop driven
        by ``run_until_complete`` is: open is what counts, since it can run a call again.
        """
        pool = _pool()

        async def use_once() -> None:
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                pass

        owner = asyncio.new_event_loop()
        try:
            owner.run_until_complete(use_once())
            with pytest.raises(ClaudeCliPoolExhausted, match="another event loop"):
                asyncio.run(use_once())
            (session,) = FakeSession.instances
            assert (session.disposals, session.abandons) == (0, 0), "the live loop's idle session was taken from it"

            owner.run_until_complete(use_once())
            assert len(FakeSession.instances) == 1, "the serving loop must still reuse its own session"
            owner.run_until_complete(pool.aclose())
        finally:
            owner.close()

    def test_a_loop_that_closed_hands_the_pool_to_the_next_loop(self) -> None:
        """a startup warm-up through a sync ``invoke`` must not turn pooling off for the process.

        the warm-up's loop claims the pool and closes when the warm-up returns. before the fix the
        pool stayed bound to it, and every later call on the application's loop was refused and ran
        on a CLI of its own. the closed loop's session is stopped without its client being awaited
        (its reader task died with its loop), and the new loop gets fresh loop-bound state: here the
        closed loop had waited on the pool's condition, so reusing that condition would raise
        "bound to a different event loop" the first time the new loop has to wait.
        """
        pool = _pool(per_key=1)
        outcome: dict[str, BaseException | str] = {}

        async def contend() -> None:
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                try:
                    async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                        pass
                except BaseException as exc:  # noqa: BLE001 -- the assertion below names whatever it was
                    outcome.setdefault("waited", exc)

        asyncio.run(contend())
        assert isinstance(outcome.pop("waited"), ClaudeCliPoolExhausted), "the warm-up loop never waited"
        (warm_up,) = FakeSession.instances

        asyncio.run(contend())

        waited = outcome.get("waited")
        assert isinstance(waited, ClaudeCliPoolExhausted), (
            f"a wait on the new loop must time out as exhaustion, got {waited!r}"
        )
        assert len(FakeSession.instances) == 2, "the new loop must be served by a CLI the pool started for it"
        assert (warm_up.abandons, warm_up.disposals) == (1, 0), (
            "the closed loop's session must be stopped without awaiting its client"
        )
        served = FakeSession.instances[1]
        assert served.prepared, "the new loop's call must be served by the pool, not refused"
        assert served.released == 1 and not served.closed, "the new loop's session must go back into the pool"
        assert pool.live_count == 1, "the closed loop's session must not hold a slot"

    def test_loops_racing_to_take_over_a_closed_loops_pool_get_exactly_one_winner(self) -> None:
        """two live loops find the served loop closed at once: one takes the pool, the other falls back.

        both loops stay open until both have tried, so neither can be taken over from the other
        in between -- the race is on the closed loop alone.
        """
        pool = _pool()

        async def use_once() -> None:
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                pass

        asyncio.run(use_once())
        (warm_up,) = FakeSession.instances
        start = threading.Barrier(2)
        tried = threading.Barrier(2)
        outcomes: dict[str, BaseException | str] = {}

        async def contend(name: str) -> None:
            await asyncio.to_thread(start.wait, 10)
            try:
                async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                    outcomes[name] = "served"
                    await asyncio.to_thread(tried.wait, 10)
            except BaseException as exc:  # noqa: BLE001 -- the assertions below name whatever it was
                outcomes.setdefault(name, exc)
                await asyncio.to_thread(tried.wait, 10)

        threads = [threading.Thread(target=asyncio.run, args=(contend(name),)) for name in ("a", "b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        served = [name for name, outcome in outcomes.items() if outcome == "served"]
        refused = [outcome for outcome in outcomes.values() if isinstance(outcome, BaseException)]
        assert len(served) == 1, f"exactly one loop must take the pool over, got {outcomes!r}"
        assert len(refused) == 1 and isinstance(refused[0], ClaudeCliPoolExhausted), (
            f"the other loop must fall back to its own CLI, got {outcomes!r}"
        )
        assert "another event loop" in str(refused[0])
        assert len(FakeSession.instances) == 2, "the refused loop must not have started a session"
        assert (warm_up.abandons, warm_up.disposals) == (1, 0), "the closed loop's session is stopped exactly once"

        asyncio.run(pool.aclose())
        assert all(not session.alive for session in FakeSession.instances), "a session outlived the close"
        assert pool.known_pids() == []


class TestAStrandedSessionIsStoppedWithoutItsLoop:
    """a session whose loop closed is stopped by killing its process, never by awaiting its client."""

    def test_a_close_from_another_open_loop_is_refused_and_touches_nothing(self) -> None:
        """the serving loop's condition, sessions and reaper are its own while it is open."""
        pool = _pool()

        async def use_once() -> None:
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                pass

        owner = asyncio.new_event_loop()
        try:
            owner.run_until_complete(use_once())
            with pytest.raises(ClaudeCliPoolExhausted, match="still open"):
                asyncio.run(pool.aclose())

            (session,) = FakeSession.instances
            assert (session.disposals, session.abandons, session.closed) == (0, 0, False), (
                "a refused close must not touch the open loop's sessions"
            )
            owner.run_until_complete(use_once())
            assert len(FakeSession.instances) == 1 and session.released == 2, "the pool must still serve its loop"

            owner.run_until_complete(pool.aclose())
            assert session.disposals == 1
        finally:
            owner.close()

    def test_a_refused_process_wide_close_keeps_the_pool_so_it_can_still_be_closed(self) -> None:
        """dropping the pool before a refused close would leave its CLIs with nothing to close them."""
        asyncio.run(claude_cli_pool.close_claude_cli_pool())
        claude_cli_pool.configure_claude_cli_pool(session_factory=_factory, idle_ttl_seconds=0.0)
        owner = asyncio.new_event_loop()
        try:
            pool = claude_cli_pool.claude_cli_pool()
            assert pool is not None

            async def use_once() -> None:
                async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                    pass

            owner.run_until_complete(use_once())
            with pytest.raises(ClaudeCliPoolExhausted, match="still open"):
                asyncio.run(claude_cli_pool.close_claude_cli_pool())
            assert claude_cli_pool.claude_cli_pool() is pool, "a refused close must leave the pool in place"

            owner.run_until_complete(claude_cli_pool.close_claude_cli_pool())
            assert FakeSession.instances[0].disposals == 1
            assert claude_cli_pool.claude_cli_pool() is not pool, "a completed close must let the pool go"
        finally:
            owner.run_until_complete(claude_cli_pool.close_claude_cli_pool())
            owner.close()
            claude_cli_pool.configure_claude_cli_pool()

    def test_a_recycled_pid_is_not_taken_for_the_cli_that_had_it(self) -> None:
        """the real identity check: a live process under a stopped CLI's pid is not that CLI.

        a pid cannot be forced to recycle portably, so the stopped CLI's recorded identity is
        paired with a different live process's pid -- exactly what the pool holds after reuse.
        """
        if _start_ticks(os.getpid()) is None:
            pytest.skip("a process's start time is read from /proc")
        bystander = subprocess.Popen(["sleep", "60"])
        try:
            time.sleep(0.2)  # a start time is in clock ticks; the CLI below must start ticks later
            cli = subprocess.Popen(["sleep", "60"])
            session = PooledCliSession(object(), key="k", pid=cli.pid, marker="m")
            assert session.start_ticks is not None
            assert session.still_ours(), "the CLI it started must be recognised while it runs"
            assert session.start_ticks != _start_ticks(bystander.pid)
            cli.kill()
            cli.wait(timeout=5)
            assert not session.still_ours(), "a CLI that exited is not still running"

            session.pid = bystander.pid

            assert not session.still_ours(), "a different live process under the pid must not pass as the CLI"
        finally:
            bystander.kill()
            bystander.wait(timeout=5)

    def test_closing_on_a_fresh_loop_kills_the_closed_loops_clis_without_awaiting_them(self) -> None:
        """a host's shutdown hook often runs on a new loop, after the loop the pool served has closed."""
        pool = _pool()

        async def use_once() -> None:
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                pass

        asyncio.run(use_once())
        asyncio.run(pool.aclose())

        (session,) = FakeSession.instances
        assert (session.abandons, session.disposals) == (1, 0), "a client whose loop closed must never be awaited"
        assert pool.known_pids() == []

    @pytest.mark.parametrize("failure", [OSError("kill refused"), asyncio.CancelledError()])
    def test_a_stranded_cli_that_does_not_stop_stays_tracked_and_the_others_still_stop(
        self, failure: BaseException, caplog: pytest.LogCaptureFixture
    ) -> None:
        """one kill that fails or is cancelled must neither fail the call nor spare the other CLIs.

        the session leaves the books only once its kill has completed, so the one that did not
        stop is still in ``known_pids`` -- the interpreter-exit backstop -- and the next close
        finishes it.
        """
        pool = _pool(per_key=2)

        async def two_idle() -> None:
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                    pass

        async def use_once() -> None:
            async with pool.checkout(Options(), token=TOKEN, tool_server=None):
                pass

        asyncio.run(two_idle())
        stuck, other = FakeSession.instances
        stuck.pid, other.pid = 5001, 5002
        stuck.abandon_raises = failure

        with caplog.at_level("WARNING"):
            asyncio.run(use_once())

        assert (other.abandons, other.alive) == (1, False), "one CLI's failure must not spare the others"
        assert FakeSession.instances[2].released == 1, "the call that found the stranded CLIs must still be served"
        known = pool.known_pids()
        assert 5001 in known, "a CLI whose stop did not complete must stay visible to the exit backstop"
        assert 5002 not in known
        if isinstance(failure, Exception):
            assert any(
                "Could not stop a Claude CLI" in record.getMessage() and record.__dict__["extra_data"]["pid"] == 5001
                for record in caplog.records
            ), "a CLI that could not be stopped must be named in the log"

        stuck.abandon_raises = None
        asyncio.run(pool.aclose())
        assert (stuck.abandons, stuck.alive) == (1, False), "the next close must finish the interrupted stop"
        assert pool.known_pids() == []

    async def test_an_abandoned_session_is_killed_before_its_disconnect_waits_on_it(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A CLI mid-answer does not exit on the end of its input, and the SDK's disconnect waits 5 s
        for it before signalling it -- the same 5 s the session's own bound gave the disconnect, which
        ran out there three times a week in production. Killed first, the disconnect finds the
        process gone and returns at once, with nothing to warn about."""
        cli = subprocess.Popen(["sleep", "60"])

        class ClientWaitingForItsCli:
            def __init__(self) -> None:
                self.saw_it_running = False

            async def disconnect(self) -> None:
                for _ in range(200):
                    if cli.poll() is not None:
                        return
                    self.saw_it_running = True
                    await asyncio.sleep(0.05)

        client = ClientWaitingForItsCli()
        try:
            session = PooledCliSession(client, key="k", pid=cli.pid, marker="m")
            started = time.monotonic()
            with caplog.at_level(logging.WARNING, logger=claude_cli_pool.__name__):
                await session.dispose(grace_seconds=0.5, abandoned=True)

            assert cli.poll() is not None, "the abandoned CLI outlived its dispose"
            assert not client.saw_it_running, "the disconnect waited on a CLI that was still running"
            assert time.monotonic() - started < 3.0
            assert "disconnect failed" not in caplog.text
        finally:
            if cli.poll() is None:
                cli.kill()
                cli.wait(timeout=5)

    async def test_abandoning_kills_the_cli_and_never_disconnects(self) -> None:
        disconnects: list[str] = []

        class ClientOnAClosedLoop:
            async def disconnect(self) -> None:
                disconnects.append("disconnect")

        cli = subprocess.Popen(["sleep", "60"])
        try:
            session = PooledCliSession(ClientOnAClosedLoop(), key="k", pid=cli.pid, marker="m")

            await session.abandon(grace_seconds=0.5)
            await session.abandon(grace_seconds=0.5)

            assert cli.wait(timeout=5) is not None, "the stranded CLI outlived its abandonment"
            assert session.closed
            assert disconnects == [], "a client whose loop closed must never be awaited"
        finally:
            if cli.poll() is None:
                cli.kill()
                cli.wait(timeout=5)


class TestTheRewindRequest:
    """The control request and the two answers the bundled CLI (2.1.207) was measured to give."""

    @staticmethod
    def _session(answer: Any) -> tuple[PooledCliSession, list[dict[str, Any]]]:
        from types import SimpleNamespace

        sent: list[dict[str, Any]] = []

        async def send(request: dict[str, Any], timeout: float) -> Any:
            del timeout
            sent.append(request)
            return answer

        client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=send))
        return PooledCliSession(client, key="k", pid=None, marker="m"), sent

    async def test_a_granted_rewind_cuts_at_the_calls_first_message(self) -> None:
        session, sent = self._session(
            {"rewound": True, "targetMessageUuid": "u-1", "prefillText": "hello", "precedingAssistantUuid": None}
        )
        await session.rewind("u-1", timeout=1.0)
        assert sent == [{"subtype": "rewind_conversation", "target_message_uuid": "u-1"}]

    async def test_a_refused_rewind_raises_with_the_clis_reason(self) -> None:
        session, _ = self._session(
            {"rewound": False, "prefillText": None, "precedingAssistantUuid": None, "error": "no preceding assistant"}
        )
        with pytest.raises(ClaudeCliSessionError, match="no preceding assistant"):
            await session.rewind("u-1", timeout=1.0)

    async def test_an_answer_that_is_not_a_grant_raises(self) -> None:
        session, _ = self._session(None)
        with pytest.raises(ClaudeCliSessionError, match="refused to rewind"):
            await session.rewind("u-1", timeout=1.0)


class TestTheAgentSwitchRequest:
    """The control request that switches a CLI's system prompt, in the shape the CLI accepted live
    (``apply_flag_settings`` answered ``{}``, and the model then answered from the switched prompt)."""

    @staticmethod
    def _session(agents: frozenset[str]) -> tuple[PooledCliSession, list[dict[str, Any]]]:
        from types import SimpleNamespace

        sent: list[dict[str, Any]] = []

        async def send(request: dict[str, Any], timeout: float) -> Any:
            del timeout
            sent.append(request)
            return {}

        client = SimpleNamespace(
            _query=SimpleNamespace(_send_control_request=send, sdk_mcp_servers={}, _sdk_mcp_bridges={})
        )
        session = PooledCliSession(client, key="k", pid=None, marker="m")
        session.agents = agents
        return session, sent

    async def test_a_switch_names_the_agent_and_a_call_with_no_prompt_switches_it_off(self) -> None:
        name = agent_name("persona A")
        session, sent = self._session(frozenset({name}))
        await session.prepare(model=None, tool_server=None, agent=name)
        await session.prepare(model=None, tool_server=None, agent=name)
        await session.prepare(model=None, tool_server=None, agent=None)
        switches = [r for r in sent if r["subtype"] == "apply_flag_settings"]
        assert switches == [
            {"subtype": "apply_flag_settings", "settings": {"agent": name}},
            {"subtype": "apply_flag_settings", "settings": {"agent": None}},
        ], "a switch was sent to the agent already in place, or none was sent"

    async def test_an_agent_the_cli_was_not_launched_with_is_refused_before_anything_is_sent(self) -> None:
        session, sent = self._session(frozenset())
        with pytest.raises(ClaudeCliSessionError, match="launched without the agent"):
            await session.prepare(model=None, tool_server=None, agent=agent_name("persona A"))
        assert sent == []


class TestACallersOwnAgentsAreNotPooled:
    """The pool sets ``agents`` on every CLI it starts (its system prompts) and leaves the option out of
    the key, so a caller's own agents would be replaced, or wrapped as a prompt, and shared. Such a
    call is not pooled: it runs on a CLI of its own, as asked."""

    def test_a_call_with_its_own_agents_is_not_poolable(self) -> None:
        from threetears.models.claude_cli_pool import poolable

        assert poolable(Options())
        assert not poolable(Options(agents={"researcher": object()}))

    async def test_it_is_refused_so_it_falls_back_and_nothing_starts(self) -> None:
        pool = _pool()
        with pytest.raises(ClaudeCliPoolExhausted, match="its own agents"):
            async with pool.checkout(Options(agents={"researcher": object()}), token=TOKEN, tool_server=None):
                pass
        assert FakeSession.instances == []
        await pool.aclose()


class TestTheLearnedPromptsAreBounded:
    """A key's learned prompts live only while the key holds a CLI. The key digests the credential,
    the schema and other options, so an unbounded table grew with every one of them for the life of
    the process."""

    async def test_a_key_whose_last_cli_is_gone_keeps_no_prompts(self) -> None:
        """The next CLI the key starts defines only the prompt of the call that starts it."""
        pool = _pool(idle_ttl_seconds=0.01)
        first = await _call(pool, Options(system_prompt="persona A"))
        await _reaped(first)
        assert pool.live_count == 0
        second = await _call(pool, Options(system_prompt="persona B"))
        assert second.options.agents == {agent_name("persona B"): "persona B"}, "a key with no CLI kept its prompts"
        await pool.aclose()

    async def test_a_call_that_falls_back_leaves_no_prompts(self) -> None:
        pool = _pool(max_sessions=1, per_key=1)
        async with pool.checkout(Options(system_prompt="held"), token=TOKEN, tool_server=None):
            with pytest.raises(ClaudeCliPoolExhausted):
                async with pool.checkout(
                    Options(system_prompt="other", permission_mode="other key"), token=TOKEN, tool_server=None
                ):
                    pass
        later = await _call(pool, Options(system_prompt="third", permission_mode="other key"))
        assert later.options.agents == {agent_name("third"): "third"}, (
            "the call that ran on its own CLI left its prompt behind"
        )
        await pool.aclose()

    async def test_a_spare_keeps_the_prompts_it_defines(self) -> None:
        pool = _pool(session_factory=_refusing_factory())
        await _call(pool, Options(system_prompt="persona A"))
        await _spares_started(pool)
        spare = FakeSession.instances[1]
        assert spare.options.agents == {agent_name("persona A"): "persona A"}, "the spare lost the key's prompts"
        newer = await _call(pool, Options(system_prompt="persona B"))
        assert newer is not spare, "a spare without the call's prompt served it"
        assert newer.options.agents == {
            agent_name("persona A"): "persona A",
            agent_name("persona B"): "persona B",
        }, "the key forgot the prompt its spare defines"
        await pool.aclose()

    async def test_closing_the_pool_drops_every_prompt(self) -> None:
        """A closed pool keeps no caller's prompt alive."""

        class _Prompt(str):
            """a prompt this test can hold weakly."""

        prompt = _Prompt("persona held only by the pool")
        held = weakref.ref(prompt)
        pool = _pool()
        await _call(pool, Options(system_prompt=prompt))
        del prompt
        FakeSession.instances = []
        # each full collection on a thread: it walks the whole process's heap, which on the loop held it 0.27 s in a
        # whole models run (the loop-stall guard, brooks-14th-mbp, 2026-11-25)
        await asyncio.to_thread(gc.collect)
        assert held() is not None, "nothing held the prompt, so its release proves nothing"
        await pool.aclose()
        await asyncio.to_thread(gc.collect)
        assert held() is None, "a closed pool still holds a caller's prompt"


class TestARefusalThatRepeatsTurnsPoolingOff:
    """The agent switch and the rewind reset are control requests the SDK sends privately; a CLI that
    refuses one refuses it on every call. Like a moved SDK surface, three in a row turn pooling off,
    logged once, and calls run on CLIs of their own instead of starting a pooled CLI to throw away."""

    async def test_three_refused_rewinds_turn_pooling_off_and_calls_fall_back(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        pool = _pool(per_key=5, max_sessions=5, session_factory=_refusing_factory())
        with caplog.at_level("WARNING"):
            for _ in range(3):
                await _call(pool)
                await _spares_started(pool)
            with pytest.raises(ClaudeCliPoolExhausted, match="pooling is off"):
                await _call(pool)
        off = [r for r in caplog.records if "turned itself off" in r.getMessage()]
        assert len(off) == 1, "the pool must say once that it turned itself off"
        await pool.aclose()

    async def test_three_refused_agent_switches_turn_pooling_off(self) -> None:
        async def refusing_switch(options: Any, *, key: str) -> Any:
            session = FakeSession(options, key)

            async def refuse(**kwargs: Any) -> None:
                refusal = ClaudeCliSessionError("the Claude CLI refused the agent switch: unknown setting")
                refusal.structural = True  # type: ignore[attr-defined]
                raise refusal

            session.prepare = refuse  # type: ignore[method-assign]
            return session

        pool = _pool(per_key=5, max_sessions=5, session_factory=refusing_switch)
        for _ in range(3):
            with pytest.raises(ClaudeCliSessionError):
                await _call(pool, Options(system_prompt="persona A"))
        with pytest.raises(ClaudeCliPoolExhausted, match="pooling is off"):
            await _call(pool, Options(system_prompt="persona A"))
        await pool.aclose()

    async def test_a_call_served_and_reset_in_between_restarts_the_count(self) -> None:
        refusals = iter([True, True, False, True, True])

        async def factory(options: Any, *, key: str) -> Any:
            session = FakeSession(options, key)
            original = session.rewind

            async def rewind_per_call(first_message_uuid: str, *, timeout: float) -> None:
                session.refuse_rewind = next(refusals)
                await original(first_message_uuid, timeout=timeout)

            session.rewind = rewind_per_call  # type: ignore[method-assign]
            return session

        pool = _pool(per_key=5, max_sessions=5, session_factory=factory)
        for _ in range(5):
            await _call(pool)
            await _spares_started(pool)
        assert await _pooling_is_on(pool), "a clean reset in between did not restart the count"
        await pool.aclose()


class TestTheRealSessionMarksARefusalStructural:
    """The shapes the SDK gives: a refused control request raises a bare ``Exception``."""

    async def test_a_refused_agent_switch_is_structural(self) -> None:
        from types import SimpleNamespace

        async def refuse(request: dict[str, Any], timeout: float) -> Any:
            raise Exception("Unknown setting: agent")  # noqa: TRY002 -- the SDK's own shape for a refusal

        client = SimpleNamespace(
            _query=SimpleNamespace(_send_control_request=refuse, sdk_mcp_servers={}, _sdk_mcp_bridges={})
        )
        session = PooledCliSession(client, key="k", pid=None, marker="m")
        session.agents = frozenset({agent_name("persona A")})
        with pytest.raises(ClaudeCliSessionError) as raised:
            await session.prepare(model=None, tool_server=None, agent=agent_name("persona A"))
        assert getattr(raised.value, "structural", False) is True

    @pytest.mark.parametrize(
        "answer",
        [
            {"rewound": False, "prefillText": None, "precedingAssistantUuid": None, "error": "no preceding assistant"},
            None,
        ],
    )
    async def test_a_refused_or_misshapen_rewind_is_structural(self, answer: Any) -> None:
        from types import SimpleNamespace

        async def send(request: dict[str, Any], timeout: float) -> Any:
            return answer

        session = PooledCliSession(
            SimpleNamespace(_query=SimpleNamespace(_send_control_request=send)), key="k", pid=None, marker="m"
        )
        with pytest.raises(ClaudeCliSessionError) as raised:
            await session.rewind("u-1", timeout=1.0)
        assert getattr(raised.value, "structural", False) is True


def _scripted_cli(behaviour: dict[str, str]) -> Any:
    """a session factory whose sessions are REAL :class:`PooledCliSession` objects over the SDK's real
    ``ClaudeSDKClient``, talking the control protocol to a scripted CLI through the client's public
    ``transport`` argument.

    ``behaviour`` maps a control request's subtype to how the CLI treats it: ``"refuse"`` answers
    an error response (the SDK raises a bare ``Exception``), ``"silent"`` never answers (the SDK
    raises its timeout, a bare ``Exception`` caused by ``TimeoutError``), ``"broken"`` fails the
    write (the SDK's own ``CLIConnectionError``). Anything else is answered as the CLI does.

    :param behaviour: subtype to ``"refuse"``, ``"silent"`` or ``"broken"``
    :ptype behaviour: dict[str, str]
    :return: the session factory
    :rtype: Any
    """
    sdk = pytest.importorskip("claude_agent_sdk")

    class ScriptedTransport(sdk.Transport):  # type: ignore[misc,name-defined]
        """the CLI's end of stdin/stdout, answering each control request as scripted."""

        def __init__(self) -> None:
            self.inbox: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        async def connect(self) -> None:
            return None

        async def write(self, data: str) -> None:
            message = json.loads(data)
            if message.get("type") != "control_request":
                return
            request_id = message["request_id"]
            how = behaviour.get(message["request"]["subtype"], "answer")
            if how == "broken":
                raise sdk.CLIConnectionError("the CLI's stdin is closed")
            if how == "silent":
                return
            if how == "refuse":
                response: dict[str, Any] = {"subtype": "error", "request_id": request_id, "error": "refused"}
            else:
                answer = {"rewound": True} if message["request"]["subtype"] == "rewind_conversation" else {}
                response = {"subtype": "success", "request_id": request_id, "response": answer}
            await self.inbox.put({"type": "control_response", "response": response})

        async def read_messages(self) -> Any:
            # the task iterating this is the SDK's reader loop for this CLI's life
            reader = asyncio.current_task()
            if reader is not None:
                _CLI_READERS.add(reader)
            while (message := await self.inbox.get()) is not None:
                yield message

        async def close(self) -> None:
            await self.inbox.put(None)

        def is_ready(self) -> bool:
            return True

        async def end_input(self) -> None:
            return None

    async def factory(options: Any, *, key: str) -> PooledCliSession:
        client = sdk.ClaudeSDKClient(transport=ScriptedTransport())
        await client.connect()
        session = PooledCliSession(client, key=key, pid=None, marker="m")
        session.agents = frozenset(getattr(options, "agents", None) or {})
        return session

    return factory


class TestOnlyARefusalCountsTowardTurningPoolingOff:
    """The SDK raises a bare ``Exception`` for a refused control request AND for one that timed out,
    and a transport failure lands in the same branch. Only the refusal repeats on every call: three
    slow resets on a busy host must stop three sessions, never pooling for the process."""

    @pytest.mark.parametrize(
        "behaviour",
        [
            {"rewind_conversation": "silent"},
            {"rewind_conversation": "broken"},
            {"apply_flag_settings": "broken"},
        ],
        ids=["rewind-timeout", "rewind-transport", "switch-transport"],
    )
    async def test_three_transient_failures_leave_pooling_on(self, behaviour: dict[str, str]) -> None:
        pool = _pool(per_key=5, max_sessions=5, reset_timeout_seconds=0.05, session_factory=_scripted_cli(behaviour))
        for _ in range(4):
            try:
                async with pool.checkout(Options(system_prompt="persona A"), token=TOKEN, tool_server=None) as client:
                    await client.query("hello")
            except ClaudeCliSessionError:
                assert "apply_flag_settings" in behaviour, "only a failed switch fails the call itself"
            await _spares_started(pool)
        assert await _pooling_is_on(pool), "a transient failure turned pooling off"
        await pool.aclose()

    @pytest.mark.parametrize(
        "behaviour",
        [{"rewind_conversation": "refuse"}, {"apply_flag_settings": "refuse"}],
        ids=["rewind-refused", "switch-refused"],
    )
    async def test_three_refusals_still_turn_pooling_off(self, behaviour: dict[str, str]) -> None:
        pool = _pool(per_key=5, max_sessions=5, session_factory=_scripted_cli(behaviour))
        for _ in range(3):
            try:
                async with pool.checkout(Options(system_prompt="persona A"), token=TOKEN, tool_server=None) as client:
                    await client.query("hello")
            except ClaudeCliSessionError:
                assert "apply_flag_settings" in behaviour, "only a refused switch fails the call itself"
            await _spares_started(pool)
        with pytest.raises(ClaudeCliPoolExhausted, match="pooling is off"):
            async with pool.checkout(Options(system_prompt="persona A"), token=TOKEN, tool_server=None):
                pass
        await pool.aclose()


class TestPerKeyFollowsTheCap:
    """one key holds every prompt of a credential, so its default share of the pool is the whole cap."""

    async def test_per_key_defaults_to_max_sessions_whatever_it_is(self) -> None:
        pool = ClaudeCliPool(
            session_factory=_factory, max_sessions=12, checkout_timeout_seconds=0.05, idle_ttl_seconds=0.0
        )
        held: list[Any] = []
        try:
            for _ in range(12):
                context = pool.checkout(Options(), token=TOKEN, tool_server=None)
                await context.__aenter__()
                held.append(context)
            assert pool.live_count == 12, "one key was capped below the pool's own cap"
        finally:
            for context in reversed(held):
                await context.__aexit__(None, None, None)
            await pool.aclose()
