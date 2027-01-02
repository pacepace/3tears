"""connectors as they run beside sessions, against the service as it is deployed. Only Claude Code is played here.

Each session is a process that starts ``3tears-connector mcp`` as Claude Code does, and the hooks are run as its plugin runs them.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from packages.connector.tests.unit.session_support import Driven
from packages.messaging.tests.integration.service_pods import running_service
from threetears.connector import hook
from threetears.connector.link import Link, LinkState
from threetears.connector.places import AgentRecord
from threetears.connector.service import Service, read_key
from threetears.connector.spool import State
from threetears.connector.tools import Tools

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

CONNECTOR = str(Path(sys.prefix) / "bin" / "3tears-connector")
#: what stands for Claude Code: a process that starts the connector and lends it its input and output
BESIDE = "import subprocess, sys; sys.exit(subprocess.call(sys.argv[1:]))"


@dataclass
class Machine:
    """a machine with the connector on it, and a person signed in."""

    folder: Path
    url: str
    numbers: list[int] = field(default_factory=list)

    @property
    def environ(self) -> dict[str, str]:
        kept = {name: value for name, value in os.environ.items() if not name.startswith(("CLAUDE", "THREETEARS_"))}
        return kept | {
            "THREETEARS_CONNECTOR_HOME": str(self.folder / "home"),
            "THREETEARS_CONNECTOR_RUN": str(self.run),
        }

    @property
    def run(self) -> Path:
        return Path(f"/tmp/3tc-{os.getpid()}-{self.folder.name[-12:]}")  # noqa: S108 -- a socket's path is short

    async def does(self, *command: str, at: Path | None = None, status: int = 0, given: str | None = None) -> str:
        """a command of the connector's."""
        process = await asyncio.create_subprocess_exec(
            CONNECTOR,
            *command,
            env=self.environ,
            cwd=at or self.folder,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        said, _ = await process.communicate(b"" if given is None else given.encode())
        assert process.returncode == status, said.decode()
        return said.decode()

    async def joins(self, name: str) -> Path:
        """a new agent and the folder it works in."""
        folder = self.folder / name
        folder.mkdir()
        address, code = (await self.does("add-agent", name)).split()[-2:]
        await self.does("join", address, code, "--no-plugin", at=folder)
        return folder


@dataclass
class Session:
    """a Claude Code session, as far as the connector can tell."""

    machine: Machine
    folder: Path
    process: asyncio.subprocess.Process
    calls: int = 1
    told: list[str] = field(default_factory=list)

    @property
    def record(self) -> Path:
        return self.folder / f"{self.process.pid}.jsonl"

    async def asks(self, method: str, **params: Any) -> dict[str, Any]:
        """a request of the client's."""
        self.calls += 1
        assert self.process.stdin is not None and self.process.stdout is not None
        said = {"jsonrpc": "2.0", "id": self.calls, "method": method, "params": params}
        self.process.stdin.write(json.dumps(said).encode() + b"\n")
        async with asyncio.timeout(60):
            while "method" in (answer := json.loads(await self.process.stdout.readline())):
                self.told.append(answer["method"])
        assert answer["id"] == self.calls
        result: dict[str, Any] = answer["result"]
        return result

    async def tool(self, name: str, *, fails: bool = False, **given: Any) -> str:
        """the model calls a tool."""
        result = await self.asks("tools/call", name=name, arguments=given)
        text = str(result["content"][0]["text"])
        assert result["isError"] is fails, text
        return text

    async def hook(self, event: str, *, mode: str = "hook", **more: Any) -> tuple[int | None, str]:
        """a hook runs: its status, and what it printed."""
        said = {"hook_event_name": event, "session_id": f"s{self.process.pid}", "transcript_path": str(self.record)}
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-S",
            hook.__file__,
            mode,
            env=self.machine.environ | {"CLAUDE_PID": str(self.process.pid)},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        async with asyncio.timeout(60):
            out, err = await process.communicate(json.dumps(said | more).encode())
        return process.returncode, (out or err).decode()

    async def wakes(self) -> str:
        """the idle session is woken, and its next prompt is what woke it."""
        status, text = await self.hook("Stop", mode="wait")
        assert status == 2, text
        await self.hook("UserPromptSubmit", prompt=f"<task-notification>\n{text}")
        return text

    async def status(self) -> str:
        """its line of ``status``, once it is connected or will not be."""
        async with asyncio.timeout(40):
            while "connecting as" in (said := await self.machine.does("status", at=self.folder)):
                await asyncio.sleep(0.2)
        return said

    async def end(self) -> None:
        """Claude Code ends: the connector's input closes."""
        assert self.process.stdin is not None
        self.process.stdin.close()
        async with asyncio.timeout(20):
            await self.process.wait()


@asynccontextmanager
async def _session(machine: Machine, folder: Path, **environ: str) -> AsyncIterator[Session]:
    """a session in a folder."""
    (folder / "sessions").mkdir(exist_ok=True)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        BESIDE,
        CONNECTOR,
        "mcp",
        env=machine.environ | environ,
        cwd=folder,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    session = Session(machine, folder, process)
    session.record.touch()
    await session.asks("initialize", protocolVersion="2025-11-25", clientInfo={"name": "Claude Code", "version": "2"})
    try:
        yield session
    finally:
        if process.returncode is None:
            await session.end()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def machine(
    db_container: str, nats_container: str, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[Machine]:
    """a service, and a machine whose person is signed in."""
    async with running_service(db_container, nats_container, tmp_path_factory.mktemp("service")) as service:
        with socket.create_server(("127.0.0.1", 0)) as free:  # just before it is used, as another may take it
            port = free.getsockname()[1]
        made = Machine(tmp_path_factory.mktemp("machine"), f"http://127.0.0.1:{port}")
        await service.start(port=port, THREETEARS_MESSAGING_PUBLIC_URL=made.url)
        assert "Signed in as root" in await made.does("sign-in", made.url, await service.says("person-code", "root"))
        yield made
        assert "PRIVATE KEY" not in service.said()
        shutil.rmtree(made.run, ignore_errors=True)  # there when a session ran


async def test_a_question_wakes_is_answered_and_the_answer_comes_back(machine: Machine) -> None:
    async with (
        _session(machine, await machine.joins("asks")) as asks,
        _session(machine, await machine.joins("helps")) as helps,
    ):
        for one in (asks, helps):
            assert "connected as root/" in await one.status()
            await one.hook("SessionStart", source="startup")
        assert "root/helps: idle" in await asks.tool("contacts") or "root/helps: connected" in await asks.tool(
            "contacts"
        )

        waits = asyncio.create_task(helps.wakes())
        await asyncio.sleep(0.5)
        began = time.monotonic()
        said = await asks.tool("send", to="root/helps", kind="question", text="which port?")
        assert said.startswith("Stored for root/helps")
        text = await waits
        assert time.monotonic() - began < 2
        assert "which port?" in text and 'from="root/asks"' in text
        async with asyncio.timeout(10):
            while "has read it" not in await asks.tool("waiting_for"):
                await asyncio.sleep(0.1)

        question = text.split('id="')[1].split('"')[0]
        await helps.tool("progress", id=question, text="looking")
        assert "has your answer" in await helps.tool("answer", id=question, text="8080")
        assert "8080" in await asks.wakes()
        assert await asks.tool("waiting_for") == "You wait for no answer."
        assert "needs no answer any more" in await helps.tool("answer", id=question, text="9090", fails=True)


async def test_esc_is_told_to_whoever_asked(machine: Machine) -> None:
    async with (
        _session(machine, await machine.joins("asks2")) as asks,
        _session(machine, await machine.joins("helps2")) as helps,
    ):
        await asks.status()
        await asks.tool("send", to="root/helps2", kind="question", text="count to a million")
        await helps.wakes()
        with helps.record.open("a") as record:
            stopped = {
                "type": "user",
                "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]},
            }
            record.write(json.dumps(stopped) + "\n")
        text = await asks.wakes()
        assert "a person stopped it" in text and "stays open" in text


async def test_one_session_is_the_agent_and_what_it_left_goes_to_the_next(machine: Machine) -> None:
    sender, folder = await machine.joins("sends3"), await machine.joins("works3")
    async with _session(machine, sender) as sends, _session(machine, folder, CLAUDE_CODE_ENTRYPOINT="cli") as first:
        await sends.status()
        assert "connected as root/works3" in await first.status()
        async with (
            _session(machine, folder) as second,
            _session(machine, folder, CLAUDE_CODE_ENTRYPOINT="sdk-cli") as headless,
        ):
            assert "another session is root/works3 now" in await second.status()
            await sends.tool("send", to="root/works3", kind="question", text="for the one that is the agent")
            assert "for the one" in await first.wakes()
            for other in (second, headless):
                assert "for the one" not in (await other.hook("PostToolBatch"))[1]
                await other.hook("Stop")
                assert "Nothing was done" in await other.tool(
                    "send", to="root/sends3", kind="message", text="x", fails=True
                )
            os.killpg(first.process.pid, signal.SIGKILL)  # as when power is lost: nothing is ended or told
            await second.tool("connect", take_over=True)
            assert "for the one" in await second.wakes()


class _Losing(httpx.AsyncHTTPTransport):
    """a way to the service on which what says that something was read is lost, as long as ``loses`` is set."""

    loses = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.loses and request.url.path == "/v1/read":
            raise httpx.ConnectError("lost")
        return await super().handle_async_request(request)


class Works:
    """an agent's connection and its session, in this process, so that what is lost on the way can be chosen."""

    def __init__(self, machine: Machine, name: str) -> None:
        files = (machine.folder / "home" / "agents").glob("*/agent.json")
        self.record = next(
            one for one in (AgentRecord(**json.loads(file.read_text())) for file in files) if one.name == name
        )
        self.key = machine.folder / "home" / "agents" / self.record.agent_id / "key.pem"
        self.way = _Losing()
        folder = machine.folder / f"in-process-{self.record.agent_id}"
        folder.mkdir()
        self.at = Driven(folder)

    def service(self) -> Service:
        who = {"customer_id": self.record.customer_id, "agent_id": self.record.agent_id}
        return Service(self.record.url, read_key(self.key), who=who, transport=self.way)

    @asynccontextmanager
    async def connected(self) -> AsyncIterator[Tools]:
        """it is the agent, and lets go of that at the end."""
        service = self.service()
        link = Link(self.record, service, self.at.session)
        running = asyncio.create_task(link.run())
        try:
            await until(lambda: link.state is LinkState.CONNECTED)
            yield Tools(link)
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            await link.end()
            await service.close()
            self.at.session.speaks = False

    def waiting(self) -> list[str]:
        """the words of what waits to be shown."""
        return [str(item.body["text"]) for item in self.at.session.spool.that(State.WAITING)]

    def reads(self) -> str:
        """a turn in which the model is shown what waits."""
        text = self.at.lands(self.at.hook("UserPromptSubmit", prompt="what is new?"))
        self.at.hook("PostToolBatch")
        self.at.session.spool.save()  # as the hooks' door does after each
        return text


async def until(true: Callable[[], bool], within: float = 30) -> None:
    async with asyncio.timeout(within):
        while not true():
            await asyncio.sleep(0.05)


async def test_what_went_back_to_an_inbox_two_agents_work_comes_again_and_is_settled(machine: Machine) -> None:
    """one agent was shown a question and a plain message, and the service never heard of it. The inbox gives both to the other,
    which goes away without reading them. They come back: the question is answered, and the message is known to be read."""
    for name in ("asks8", "team8", "mate8"):
        await machine.joins(name)
    about = json.loads((machine.folder / "home" / "person" / "person.json").read_text())
    who = {"customer_id": about["customer_id"], "person_id": about["person_id"]}
    person = Service(
        machine.url, read_key(machine.folder / "home" / "person" / "key.pem"), who=who, token_path="/v1/people/token"
    )
    agents = {one["name"]: one for one in (await person.call("GET", "/v1/agents"))["agents"]}
    works = f"/v1/inboxes/{agents['root/team8']['inbox']}/workers"  # the connector has no command for this
    await person.call("POST", works, {"agent": agents["root/mate8"]["agent_id"]})
    await person.close()
    asks, team, mate = (Works(machine, f"root/{name}") for name in ("asks8", "team8", "mate8"))
    asking = asks.service()
    asking.claim = (await asking.call("POST", "/v1/claim", {}))["claim"]
    sent = {}
    for kind, text in (("question", "which port?"), ("message", "the build is green")):
        body = {"from": "root/asks8", "to": "root/team8", "kind": kind, "text": text}
        sent[kind] = (await asking.call("POST", "/v1/messages", body))["message_id"]

    async def far(kind: str) -> str:
        return str((await asking.call("GET", f"/v1/messages/{sent[kind]}/how-far"))["how_far"])

    team.way.loses = True
    async with team.connected():
        await until(lambda: len(team.waiting()) == 2)
        text = team.reads()
        assert "which port?" in text and "the build is green" in text
    unread = {await far("question"), await far("message")}
    async with mate.connected():
        await until(lambda: len(mate.waiting()) == 2)  # and nobody reads them there
    team.way.loses = False
    async with team.connected() as tools:
        await until(lambda: team.waiting() == ["which port?"])
        text = team.at.lands(team.at.hook("PostToolBatch"))
        assert "was handed over before" in text and "the build is green" not in text
        async with asyncio.timeout(30):
            while await far("message") in unread:
                await asyncio.sleep(0.1)
        question = team.at.session.spool.called(sent["question"])
        assert question is not None
        said, failed = await tools.call("answer", {"id": question.id, "text": "8080"})
        assert not failed, said
    told = await asking.call("GET", f"/v1/messages/{sent['question']}")
    assert (told["status"], "8080" in json.dumps(told["outcome"])) == ("answered", True)
    await asking.close()


async def test_the_adapter_hands_over_what_would_wake(machine: Machine) -> None:
    sender, folder = await machine.joins("sends5"), await machine.joins("works5")
    taken = folder / "taken.json"
    await machine.does("set", "deliver_command", "/bin/sh", "-c", f"cat > {taken}")
    try:
        async with _session(machine, folder) as works, _session(machine, sender) as sends:
            await works.status()
            await sends.tool("send", to="root/works5", kind="question", text="through your own queue?")
            async with asyncio.timeout(20):
                while not taken.exists() or not taken.read_text():
                    await asyncio.sleep(0.1)
            said = json.loads(taken.read_text())
            assert "through your own queue?" in said["text"]
            await works.hook("UserPromptSubmit", prompt=said["text"])
            async with asyncio.timeout(10):
                while "has read it" not in await sends.tool("waiting_for"):
                    await asyncio.sleep(0.1)
    finally:
        await machine.does("set", "deliver_command")


async def test_check_says_what_works_and_what_does_not(machine: Machine) -> None:
    folder = await machine.joins("checked")
    assert "No session of root/checked is running" in await machine.does("check", at=folder, status=1)
    async with _session(machine, folder) as session:
        await session.status()
        assert "hooks were not heard yet" in await machine.does("check", at=folder, status=1)
        await session.hook("SessionStart", source="startup")
        waits = asyncio.create_task(session.wakes())
        await asyncio.sleep(0.5)
        assert "All of it works." in await machine.does("check", at=folder)
        await waits


async def test_a_person_lets_somebody_in_and_lists_what_is_theirs(machine: Machine) -> None:
    await machine.joins("open")
    assert "root/open: away" in await machine.does("agents")
    said = await machine.does("let-in", "nobody/here", "root/open", status=1)
    assert said.strip() and "Traceback" not in said


async def test_a_session_that_runs_joins_leaves_and_joins_again(machine: Machine, tmp_path: Path) -> None:
    """with what another program made for it, and neither its Claude Code nor anybody doing anything there."""
    inside = Machine(tmp_path, machine.url)  # as a container is: nobody signed in
    folder = tmp_path / "work"
    folder.mkdir()
    sender = await machine.joins("sends6")
    try:
        async with _session(machine, sender) as sends, _session(inside, folder) as session:
            await sends.status()
            assert (await session.asks("tools/list"))["tools"] == []
            await session.hook("SessionStart", source="startup")
            waits = asyncio.create_task(session.wakes())
            await asyncio.sleep(0.5)
            ticket = await machine.does("session-code", "later")
            assert json.loads(ticket)["agent"] == "root/later"
            assert "is root/later now" in await inside.does(
                "join", "--stdin", "--everywhere", "--no-plugin", at=folder, given=ticket
            )
            async with asyncio.timeout(20):
                while not (await session.asks("tools/list"))["tools"]:
                    await asyncio.sleep(0.3)
            assert session.told == ["notifications/tools/list_changed"]
            assert "connected as root/later" in await session.status()
            await sends.tool("send", to="root/later", kind="question", text="there now?")
            assert "there now?" in await waits

            assert "root/later: idle" in await machine.does("contacts") or "root/later:" in await machine.does(
                "contacts"
            )
            await inside.does("leave", at=folder)
            async with asyncio.timeout(20):
                while (await session.asks("tools/list"))["tools"]:
                    await asyncio.sleep(0.3)
            assert not list((tmp_path / "home" / "agents").glob("*/key.pem"))
            # the same agent, and what it was asked is given back to it
            ticket = await machine.does("session-code", "later")
            await inside.does("join", "--stdin", "--everywhere", "--no-plugin", at=folder, given=ticket)
            async with asyncio.timeout(20):
                while not (await session.asks("tools/list"))["tools"]:
                    await asyncio.sleep(0.3)
            assert "connected as root/later" in await session.status()
            # every key of it refused, by its person
            await machine.does("cut-off", "later")
            assert "refuses" in await inside.does("check", at=folder, status=1)
    finally:
        shutil.rmtree(inside.run, ignore_errors=True)


async def test_what_a_key_is_for_is_said_and_held_to(machine: Machine, tmp_path: Path) -> None:
    said = await machine.does("code", "--for", "approve", status=1)
    assert "no more than that" in said
    maker = Machine(tmp_path, machine.url)
    code = (await machine.does("code", "--for", "add-agents", "--only")).strip()
    assert "does nothing else" in await maker.does("sign-in", machine.url, code)
    assert json.loads(await maker.does("session-code", "made"))["agent"] == "root/made"
    assert "add-agents" in await maker.does("agents", status=1)
