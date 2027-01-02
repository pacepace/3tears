"""the hook as Claude Code runs it, a process of its own, and the door it knocks at."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from packages.connector.tests.unit.session_support import Driven
from threetears.connector import hook
from threetears.connector.local import HookDoor
from threetears.connector.places import run_folder
from threetears.connector.spool import State

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def door(tmp_path: Path) -> AsyncIterator[tuple[Driven, HookDoor]]:
    """a session, and its door, named after this process."""
    driven = Driven(tmp_path)
    made = HookDoor(os.getpid(), driven.session)
    await made.open()
    yield driven, made
    await made.close()


@pytest.fixture
def at(door: tuple[Driven, HookDoor]) -> Driven:
    return door[0]


async def _starts(mode: str, pid: int | str, **more: str) -> asyncio.subprocess.Process:
    pipe = asyncio.subprocess.PIPE
    environ = {"CLAUDE_PID": str(pid), "PATH": os.environ["PATH"], **more}
    command = (sys.executable, "-I", "-S", hook.__file__, mode)
    return await asyncio.create_subprocess_exec(*command, stdin=pipe, stdout=pipe, stderr=pipe, env=environ)


async def _runs(mode: str, said: Any, pid: int | str) -> tuple[int | None, str, str]:
    process = await _starts(mode, pid)
    out, err = await process.communicate(json.dumps(said).encode())
    return process.returncode, out.decode(), err.decode()


async def test_a_step_brings_a_message_and_otherwise_nothing(at: Driven) -> None:
    event = {"hook_event_name": "PostToolBatch", "transcript_path": str(at.record)}
    assert await _runs("hook", event, os.getpid()) == (0, "", "")
    at.comes("seen?")
    status, out, err = await _runs("hook", event, os.getpid())
    assert (status, err) == (0, "")
    assert "seen?" in json.loads(out)["hookSpecificOutput"]["additionalContext"]


async def test_with_nobody_there_it_says_nothing_and_does_not_wait() -> None:
    began = time.monotonic()
    for pid in (2**22 + 1, "nonsense"):
        assert await _runs("hook", {"hook_event_name": "Stop"}, pid) == (0, "", "")
    assert await _runs("wait", {}, 2**22 + 1) == (0, "", "")
    assert time.monotonic() - began < 3


async def test_a_connector_that_hangs_holds_a_step_up_for_a_second_at_most() -> None:
    path = run_folder() / f"{os.getpid()}.sock"
    never = asyncio.Event()

    async def hangs(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await never.wait()
        writer.close()

    server = await asyncio.start_unix_server(hangs, path)
    try:
        began = time.monotonic()
        assert await _runs("hook", {"hook_event_name": "Stop"}, os.getpid()) == (0, "", "")
        assert time.monotonic() - began < 2.5
    finally:
        never.set()
        server.close()


async def test_the_waiting_hook_wakes_and_only_one_waits(door: tuple[Driven, HookDoor]) -> None:
    at, here = door
    waits = await _starts("wait", os.getpid())
    assert waits.stdin is not None
    waits.stdin.write(json.dumps({"hook_event_name": "Stop"}).encode())
    waits.stdin.close()
    async with asyncio.timeout(10):
        while not here.waits:
            await asyncio.sleep(0.02)
        assert await _runs("wait", {"hook_event_name": "Stop"}, os.getpid()) == (0, "", "")
    assert waits.returncode is None
    question = at.comes("awake?")
    assert waits.stderr is not None
    async with asyncio.timeout(5):
        said = (await waits.stderr.read()).decode()
        assert await waits.wait() == 2
    assert "awake?" in said
    assert question.state is State.SHOWN


async def test_a_run_nobody_sits_at_is_never_kept_by_the_waiting_hook(at: Driven) -> None:
    waits = await _starts("wait", os.getpid(), CLAUDE_CODE_ENTRYPOINT="sdk-cli")
    async with asyncio.timeout(5):
        out, err = await waits.communicate(json.dumps({"hook_event_name": "Stop"}).encode())
    assert (waits.returncode, out, err) == (0, b"", b"")


async def test_a_start_that_was_missed_is_learned_from_the_waiting_hook(at: Driven) -> None:
    waits = await _starts("wait", os.getpid())
    assert waits.stdin is not None
    at.clock += 100
    event = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "new"}
    waits.stdin.write(json.dumps(event).encode())
    waits.stdin.close()
    async with asyncio.timeout(10):
        while at.session.session_id != "new":
            await asyncio.sleep(0.05)
    waits.kill()
    await waits.wait()
