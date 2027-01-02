"""the program beside a session, against a service that is made up here: its tools, its connection and its commands.

The made-up service answers by the documented shapes. The integration tests hold them to the real one.
"""

from __future__ import annotations

import asyncio
import logging
import errno
import json
import shutil
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from packages.connector.tests.unit.session_support import Driven
from threetears.connector import beside
from threetears.connector.cli import main
from threetears.connector.link import Link, LinkState
from threetears.connector.local import ask
from threetears.connector.mcp_stdio import McpStdio
from threetears.connector.people import Ticket
from threetears.connector.places import AgentRecord, ConnectorError, Places, run_folder, write_private
from threetears.connector.plugin import write_plugin
from threetears.connector.service import Service, key_as_pem, new_holder_key, read_key, web_address
from threetears.connector.session import Session
from threetears.connector.spool import State
from threetears.connector.tools import INSTRUCTIONS, TOOLS, Tools

AGENT = {"customer_id": "c", "agent_id": "me", "name": "ann/builder", "owner": "1"}


@dataclass
class Answers:
    """what the service says to each call, and what it was sent."""

    says: dict[str, Any] = field(default_factory=dict)
    got: list[tuple[str, Any]] = field(default_factory=list)
    down: bool = False
    closes: asyncio.Event = field(default_factory=asyncio.Event)
    events: list[Mapping[str, Any]] = field(default_factory=list)

    def sent(self, path: str) -> list[Any]:
        """what was sent there."""
        return [body for each, body in self.got if each == path]

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        if self.down:
            raise httpx.ConnectError("down")
        self.got.append((path, body))
        if path == "/v1/stream":
            return httpx.Response(200, content=self._quiet())
        found = self.says.get(path, self.usual(path))
        if callable(found):
            found = found(body)
        if isinstance(found, tuple):
            code, again = found
            refusal = {"code": code, "message": f"because {code}", "try_again": again}
            return httpx.Response(409, json={"refusal": refusal})
        return httpx.Response(200, json=found)

    async def _quiet(self) -> AsyncIterator[bytes]:
        """a stream with what is put in ``events``, until another session takes over or the service is down."""
        yield b": still here\n\n"
        while not self.closes.is_set():
            if self.down:
                raise httpx.ReadError("down")
            while self.events:
                yield f"event: delivery\ndata: {json.dumps(self.events.pop(0))}\n\n".encode()
            await asyncio.sleep(0.01)
        refusal = {"refusal": {"code": "claim_lost", "message": "another took over", "try_again": False}}
        yield f"event: closed\ndata: {json.dumps(refusal)}\n\n".encode()

    @staticmethod
    def usual(path: str) -> dict[str, Any]:
        later = (datetime.now(UTC) + timedelta(minutes=15)).isoformat()
        answers: dict[str, dict[str, Any]] = {
            "/v1/agents/token": {"token": "t", "expires_at": later},
            "/v1/claim": {"claim": 4, "agent": AGENT, "max_text": 5000, "expires_in_seconds": 90},
            "/v1/me/holding": {"deliveries": []},
            "/v1/me/waiting-for": {"messages": []},
        }
        return answers.get(path, {})


@dataclass
class Beside:
    """a connector and its made-up service."""

    at: Driven
    answers: Answers
    link: Link
    tools: Tools

    async def until(self, true: Callable[[], bool]) -> None:
        async with asyncio.timeout(5):
            while not true():
                await asyncio.sleep(0.01)

    async def does(self, name: str, **given: Any) -> str:
        said, failed = await self.tools.call(name, given)
        assert not failed, said
        return said


Run = Callable[[Callable[[Beside], Awaitable[None]]], Awaitable[None]]


@pytest.fixture
def run(tmp_path: Path) -> Run:
    """runs a test's body beside a connector that is connected."""

    async def runs(body: Callable[[Beside], Awaitable[None]]) -> None:
        at, answers = Driven(tmp_path), Answers()
        service = Service("http://localhost", new_holder_key(), transport=httpx.MockTransport(answers))
        link = Link(AgentRecord.of("http://localhost", AGENT), service, at.session)
        beside = Beside(at, answers, link, Tools(link, lost_after=0.1))
        running = asyncio.create_task(link.run())
        try:
            await beside.until(lambda: link.state is LinkState.CONNECTED)
            await body(beside)
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            await service.close()

    return runs


async def test_a_question_is_stored_and_said_to_be_no_more_than_that(run: Run) -> None:
    async def body(one: Beside) -> None:
        one.at.hook("UserPromptSubmit", prompt="ask bob")
        said = await one.does("send", to="bob/helper", kind="question", text="which port?")
        sent = next(body for path, body in one.answers.got if path == "/v1/messages")
        assert said.startswith(f"Stored for bob/helper, id {sent['message_id']}.")
        assert "comes by itself" in said
        assert (sent["from"], sent["turn"]) == ("ann/builder", {"opened_by": "person"})
        again = await one.does("send", to="bob/helper", kind="question", text="which port?")
        assert again.startswith("Not sent again")
        assert "which port?" in await one.does("waiting_for")

    await run(body)


async def test_what_cannot_be_sent_now_is_kept_and_sent_once(run: Run) -> None:
    async def body(one: Beside) -> None:
        one.answers.down = True
        said = await one.does("send", to="bob/helper", kind="question", text="which port?")
        assert "Do not send it again" in said
        one.answers.down = False
        one.link.tell_soon()
        await one.until(lambda: not one.at.session.spool.outgoing)
        sent = [body["message_id"] for path, body in one.answers.got if path == "/v1/messages"]
        assert len(sent) == 1 and sent[0] in said

    await run(body)


async def test_a_refusal_says_whether_to_try_again(run: Run) -> None:
    async def body(one: Beside) -> None:
        one.answers.says["/v1/messages"] = ("may_not_send", False)
        said, failed = await one.tools.call("send", {"to": "x/y", "kind": "question", "text": "hi"})
        assert failed
        assert "because may_not_send" in said and "Trying the same again does not help" in said
        assert one.at.session.spool.asked == {}

    await run(body)


def _old(number: int) -> Callable[[Mapping[str, Any]], Any]:
    """a service that refuses what is said by this hand-over number."""
    return lambda body: ("old_handover", False) if body["handover"] == number else {}


def _question(text: str = "why?") -> dict[str, Any]:
    """a question to an inbox several agents work."""
    return {
        "type": "delivery",
        "delivery_id": "0199a",
        "message_id": "0199a",
        "handover": 1,
        "to": "right:team",
        "from_name": "bob/helper",
        "kind": "question",
        "expects_answer": True,
        "text": text,
        "wakes": True,
    }


@pytest.mark.parametrize("comes", ["before", "during", "after"])
async def test_a_question_that_comes_again_is_shown_and_answered_by_its_new_number(run: Run, comes: str) -> None:
    """whenever it comes: before its old number is refused, while that is being refused, or after."""

    async def body(one: Beside) -> None:
        question = one.at.comes("why?")
        refuses = _old(1)

        def read(said: Mapping[str, Any]) -> Any:
            if comes == "during" and said["handover"] == 1:
                one.at.again(question, 2)
            return refuses(said)

        one.answers.says["/v1/read"] = read
        one.at.hook("UserPromptSubmit", prompt=one.at.session.wake())
        assert question.state is State.LANDED
        if comes == "before":
            one.at.again(question, 2)
        one.link.tell_soon()
        await asyncio.sleep(0.05)
        await one.until(lambda: not one.at.session.spool.outgoing)
        if comes == "after":
            assert not question.open
            one.at.again(question, 2)
        assert "was handed over before" in one.at.lands(one.at.hook("PostToolBatch"))
        assert "has your answer" in await one.does("answer", id=question.id, text="because")
        assert one.answers.sent(f"/v1/messages/{question.message_id}/answer") == [{"text": "because", "handover": 2}]

    await run(body)


async def test_what_another_agent_took_before_it_was_shown_is_shown_when_it_comes_again(run: Run) -> None:
    async def body(one: Beside) -> None:
        one.answers.says["/v1/received"] = _old(1)
        one.answers.events.append(_question())
        await one.until(lambda: len(one.answers.sent("/v1/received")) == 1)
        await one.until(lambda: one.at.session.wake() is None)
        one.answers.events.append(_question() | {"handover": 3})
        await one.until(lambda: len(one.answers.sent("/v1/received")) == 2)
        assert "why?" in (one.at.session.wake() or "")

    await run(body)


async def test_an_answer_that_waits_goes_with_the_number_its_question_has_then(run: Run) -> None:
    async def body(one: Beside) -> None:
        question = one.at.comes("why?")
        one.at.hook("UserPromptSubmit", prompt=one.at.session.wake())
        one.answers.says[path := f"/v1/messages/{question.message_id}/answer"] = _old(1)
        one.answers.down = True
        assert "kept on this machine" in await one.does("answer", id=question.id, text="because")
        assert one.at.again(question, 2) is None
        one.answers.down = False
        await one.until(lambda: bool(one.answers.sent(path)))
        await one.until(lambda: not one.at.session.spool.outgoing)
        assert one.answers.sent(path) == [{"text": "because", "handover": 2}]
        assert one.at.session.wake() is None  # neither asked again nor told that it was not sent

    await run(body)


@pytest.fixture
def disk(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, bool]]:
    """a disk that is full as long as ``full`` is set."""
    how = {"full": False}

    def writes(path: Path, content: bytes, *, sync: bool = True) -> None:
        if how["full"]:
            raise OSError(errno.ENOSPC, "No space left on device")
        write_private(path, content, sync=sync)

    monkeypatch.setattr("threetears.connector.spool.write_private", writes)
    monkeypatch.setattr("threetears.connector.session.write_private", writes)
    yield how


async def test_a_full_disk_is_said_to_be_that_and_nothing_is_confirmed_until_it_is_kept(
    run: Run, disk: dict[str, bool]
) -> None:
    async def body(one: Beside) -> None:
        disk["full"] = True
        one.answers.events.append(_question())
        await one.until(lambda: not one.link.sentence().startswith("connected"))
        said = one.link.sentence()
        assert "spool.json cannot be written (No space left on device)" in said
        assert "service" not in said
        assert one.answers.sent("/v1/received") == []
        assert one.at.session.wake() is None
        disk["full"] = False
        one.link.connect(take_over=False)
        await one.until(lambda: one.link.sentence() == "connected as ann/builder")
        one.answers.events.append(_question() | {"handover": 2})
        await one.until(lambda: bool(one.answers.sent("/v1/received")))
        assert "why?" in (one.at.session.wake() or "")

    await run(body)


async def test_a_write_that_fails_ends_nothing_that_is_still_to_be_told(run: Run, disk: dict[str, bool]) -> None:
    async def body(one: Beside) -> None:
        one.at.comes("one", kind="message")
        one.at.lands(one.at.hook("UserPromptSubmit", prompt="hi"))
        one.at.hook("PostToolBatch")
        disk["full"] = True
        one.link.tell_soon()
        await one.until(lambda: len(one.answers.sent("/v1/read")) == 1)
        await asyncio.sleep(0.05)
        assert "cannot be written" in one.link.sentence()
        disk["full"] = False
        one.at.comes("two", kind="message")
        one.at.lands(one.at.hook("UserPromptSubmit", prompt="hi"))
        one.at.hook("PostToolBatch")
        one.link.tell_soon()
        await one.until(lambda: len(one.answers.sent("/v1/read")) == 2)
        assert one.link.sentence() == "connected as ann/builder"

    await run(body)


async def test_an_outage_is_over_when_the_stream_is_there_again(run: Run) -> None:
    async def body(one: Beside) -> None:
        def offline() -> bool:
            one.link.connect(take_over=False)  # without the waits
            return one.link.state is LinkState.OFFLINE

        one.answers.down = True
        await one.until(offline)
        one.answers.down = False
        one.link.connect(take_over=False)
        await one.until(lambda: one.link.sentence() == "connected as ann/builder")
        assert len(one.answers.sent("/v1/claim")) == 1  # the claim stood all the while

    await run(body)


async def test_a_file_that_cannot_be_understood_is_named_and_left_as_it_is(tmp_path: Path) -> None:
    at, answers = Driven(tmp_path), Answers()
    at.session.spool.held = False  # as when another session had it
    (tmp_path / "spool.json").write_text('{"items": [{"what": "is this?"}]}')
    service = Service("http://localhost", new_holder_key(), transport=httpx.MockTransport(answers))
    link = Link(AgentRecord.of("http://localhost", AGENT), service, at.session)
    running = asyncio.create_task(link.run())
    try:
        async with asyncio.timeout(5):
            while "spool.json cannot be understood" not in link.sentence():
                await asyncio.sleep(0.01)
        assert answers.sent("/v1/claim/end")  # another session may have the agent meanwhile
        at.session.spool.save()
        assert "is this?" in (tmp_path / "spool.json").read_text()
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        await service.close()


@pytest.fixture
async def whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[beside.Beside, Answers]]:
    """an agent's connector, whole, whose client said who it is; not running yet."""
    monkeypatch.setenv("THREETEARS_CONNECTOR_RUN", str(run_dir := Path(tempfile.mkdtemp(prefix="3tc-"))))
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    # its log is a file of the agent's, and the test run keeps its own
    monkeypatch.setattr(logging, "basicConfig", lambda **_how: None)
    answers, places = Answers(), Places(tmp_path)
    monkeypatch.setattr(
        beside, "Service", lambda *what, **how: Service(*what, **how, transport=httpx.MockTransport(answers))
    )
    agent = AgentRecord.of("http://localhost", AGENT)
    places.keep_agent(agent, key_as_pem(new_holder_key()))
    server = McpStdio("messages", "", (), lambda _name, _given: _nothing())
    made = beside.Beside(server, places, agent)
    await made.offer()

    async def write(_message: Mapping[str, Any]) -> None:
        return

    await server.handle({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "Claude Code"}}}, write)
    yield made, answers
    shutil.rmtree(run_dir)


async def _nothing() -> tuple[str, bool]:
    return "", False


async def _status(of: Path) -> dict[str, Any]:
    """what the connector says of itself, asked as a person's command does."""
    [door] = of.glob("*.sock")
    return await ask(door, "status")


@pytest.mark.parametrize("breaks", ["the look at the session", "the connection"])
async def test_a_part_that_fails_is_shown_and_started_again_and_the_claim_is_ended_all_the_same(
    whole: tuple[beside.Beside, Answers], monkeypatch: pytest.MonkeyPatch, breaks: str
) -> None:
    made, answers = whole
    broken = {"now": True}
    if breaks == "the connection":
        answers.says["/v1/claim"] = lambda _body: {} if broken["now"] else answers.usual("/v1/claim")
    else:
        looks = Session.look

        def look(self: Session, *, step: bool = False) -> bool:
            if broken["now"]:
                raise KeyError("what nobody thought of")
            return looks(self, step=step)

        monkeypatch.setattr(Session, "look", look)
    ends = asyncio.Event()
    serving = asyncio.create_task(_until(ends))
    running = asyncio.create_task(made.run(serving))
    door = run_folder()
    async with asyncio.timeout(10):
        while not list(door.glob("*.sock")) or "KeyError" not in (said := await _status(door))["says"]:
            await asyncio.sleep(0.05)
        assert said["link"] == "failed" and "does not work as it should" in said["says"]
        broken["now"] = False
        while not answers.sent("/v1/me/holding"):  # it is the agent now
            await asyncio.sleep(0.05)
        ends.set()
        await running
    assert answers.sent("/v1/claim/end") == [{}]


async def _until(ends: asyncio.Event) -> None:
    await ends.wait()


async def test_an_answer_settles_what_was_asked(run: Run) -> None:
    async def body(one: Beside) -> None:
        question = one.at.comes("why?")
        one.at.session.landed_by_tool(question)
        assert "has your answer" in await one.does("answer", id=question.id, text="because")
        assert (f"/v1/messages/{question.message_id}/answer", {"text": "because", "handover": 1}) in one.answers.got
        assert question.state is State.DONE
        said, failed = await one.tools.call("answer", {"id": question.id, "text": "once more"})
        assert failed and "needs no answer any more" in said
        said, failed = await one.tools.call("answer", {"id": "beef", "text": "x"})
        assert failed and "You have no open question" in said

    await run(body)


async def test_waiting_for_an_answer_gives_it_at_once(run: Run) -> None:
    async def body(one: Beside) -> None:
        asks = asyncio.create_task(one.does("send", to="bob/helper", kind="question", text="port?", wait_seconds=10))
        await one.until(lambda: any(path == "/v1/messages" for path, _ in one.answers.got))
        [message_id] = one.at.session.spool.asked
        one.at.session.arrived(
            {
                "type": "notice",
                "event": "answered",
                "delivery_id": "n",
                "request_id": message_id,
                "answer": "8080",
                "by": "agent:b",
                "by_name": "bob/helper",
                "wakes": True,
                "handover": 1,
                "to": "agent:me",
            }
        )
        assert "8080" in await asks
        assert one.at.session.wake() is None  # it has it, so it is not woken with it

    await run(body)


@pytest.mark.parametrize(
    ("outcome", "says"),
    [("taken_back", "nobody had seen it"), ("landed", "they have read it"), ("unknown", "Not known")],
)
async def test_taking_back_says_what_came_of_it(run: Run, outcome: str, says: str) -> None:
    async def body(one: Beside) -> None:
        message_id = (await one.does("send", to="b/c", kind="message", text="oops")).split("id ")[1][:36]
        one.answers.says[f"/v1/messages/{message_id}/take-back"] = {"outcome": outcome}
        assert says in await one.does("take_back", id=message_id)

    await run(body)


async def test_wrong_arguments_are_named(run: Run) -> None:
    async def body(one: Beside) -> None:
        for given, names in (
            ({"to": "a/b", "text": "x"}, "kind must be given"),
            ({"to": "a/b", "text": "x", "kind": "shout"}, "kind is one of"),
            ({"to": "a/b", "text": "x", "kind": "message", "loud": True}, "no field loud"),
            ({"to": "a/b", "text": "x", "kind": "question", "wait_seconds": 900}, "wait_seconds is from"),
        ):
            said, failed = await one.tools.call("send", given)
            assert failed and names in said, said

    await run(body)


async def test_a_session_that_was_taken_over_stops_and_says_so(run: Run) -> None:
    async def body(one: Beside) -> None:
        one.answers.says["/v1/claim"] = ("claimed", False)
        one.answers.closes.set()
        await one.until(lambda: one.link.state is LinkState.LOST)
        one.at.session.arrived({"type": "delivery", "delivery_id": "d", "kind": "question", "wakes": True})
        assert one.at.session.wake() is None
        said, failed = await one.tools.call("send", {"to": "a/b", "kind": "message", "text": "x"})
        assert failed and "another session took over" in said

    await run(body)


async def test_a_claim_that_ran_out_is_made_again_though_the_service_is_not_there_at_first(run: Run) -> None:
    """as when a machine wakes up before its network does."""

    async def body(one: Beside) -> None:
        tries = 0

        def claim(_body: Any) -> Any:
            nonlocal tries
            tries += 1
            one.answers.closes.clear()
            if tries == 1:
                raise httpx.ConnectError("no network yet")
            return one.answers.usual("/v1/claim")

        one.answers.says["/v1/claim"] = claim
        one.answers.closes.set()
        await one.until(lambda: tries == 2)
        await one.until(lambda: one.link.sentence() == "connected as ann/builder" and one.link.service.claim == 4)

    await run(body)


async def test_a_refused_key_stops_it_and_tells_agent_and_person(tmp_path: Path) -> None:
    at, answers = Driven(tmp_path), Answers({"/v1/agents/token": ("bad_key", False)})
    at.session.speaks = False
    service = Service("http://localhost", new_holder_key(), transport=httpx.MockTransport(answers))
    link = Link(AgentRecord.of("http://localhost", AGENT), service, at.session)
    running = asyncio.create_task(link.run())
    async with asyncio.timeout(5):
        while link.state is not LinkState.KEY_REFUSED:
            await asyncio.sleep(0.01)
    said = at.hook("UserPromptSubmit", prompt="hi")
    assert said is not None and "make a new code" in said["systemMessage"]
    told, failed = await Tools(link).call("contacts", {})
    assert failed and "key of ann/builder is refused" in told
    await asyncio.sleep(0.05)
    assert len(answers.got) == 1  # not tried for ever
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    await service.close()


async def test_the_server_speaks_mcp() -> None:
    async def call(name: str, given: Mapping[str, Any]) -> tuple[str, bool]:
        return f"{name} {dict(given)}", False

    sent: list[dict[str, Any]] = []

    async def write(message: dict[str, Any]) -> None:
        sent.append(message)

    met: list[Mapping[str, Any]] = []
    server = McpStdio("messages", INSTRUCTIONS, TOOLS, call, met=met.append)
    meta = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}
    await server.handle({"id": 0, "method": "server/discover", "params": meta}, write)
    hello = {"protocolVersion": "2025-11-25", "clientInfo": {"name": "Claude Code"}}
    await server.handle({"id": 1, "method": "initialize", "params": hello}, write)
    await server.handle({"method": "notifications/initialized"}, write)
    await server.handle({"id": 2, "method": "tools/list"}, write)
    await server.handle({"id": 3, "method": "tools/call", "params": {"name": "inbox", "arguments": {"id": "a"}}}, write)
    await asyncio.sleep(0.01)
    assert sent[0]["error"]["code"] == -32022
    assert sent[1]["result"]["protocolVersion"] == "2025-11-25"
    assert [one["name"] for one in sent[2]["result"]["tools"]] == [one["name"] for one in TOOLS]
    assert sent[3]["result"] == {"content": [{"type": "text", "text": "inbox {'id': 'a'}"}], "isError": False}
    assert met == [{"name": "Claude Code"}]


def _joined(places: Places, name: str, agent_id: str) -> AgentRecord:
    agent = AgentRecord("http://localhost", "c", agent_id, name)
    places.keep_agent(agent, key_as_pem(new_holder_key()))
    return agent


def test_the_nearest_folder_s_agent_is_the_session_s(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("THREETEARS_CONNECTOR_AGENT", raising=False)
    places = Places(tmp_path / "home")
    one, two = _joined(places, "ann/one", "1"), _joined(places, "ann/two", "2")
    work = tmp_path / "work"
    (work / "inner" / "deep").mkdir(parents=True)
    assert places.agent_for(work) is None
    places.bind(work, "1")
    places.bind(work / "inner", "2")
    assert (places.agent_for(work), places.agent_for(work / "inner" / "deep")) == (one, two)
    monkeypatch.setenv("THREETEARS_CONNECTOR_AGENT", "ann/one")
    assert places.agent_for(work / "inner") == one


def test_a_key_others_can_read_is_not_used(tmp_path: Path) -> None:
    places = Places(tmp_path)
    _joined(places, "ann/one", "1")
    key = tmp_path / "agents" / "1" / "key.pem"
    assert key.stat().st_mode & 0o777 == 0o600
    read_key(key)
    key.chmod(0o644)
    with pytest.raises(ConnectorError, match="others can read"):
        read_key(key)


@pytest.mark.parametrize("address", ["messages.example", "ftp://x", "http://messages.example"])
def test_an_address_that_would_send_tokens_in_the_clear_is_refused(address: str) -> None:
    with pytest.raises(ConnectorError):
        web_address(address)
    assert web_address("https://messages.example/") == "https://messages.example"
    assert web_address("http://messages.example", allow_http=True) == "http://messages.example"


def test_how_a_service_is_reached_is_a_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    places = Places(tmp_path)
    places.choose("proxy", "http://proxy.example:3128")
    places.choose("ca_file", str(tmp_path / "none.pem"))
    with pytest.raises(ConnectorError, match="certificate authority"):
        Service("https://messages.example", new_holder_key(), settings=places.settings())
    places.choose("ca_file", None)
    Service("https://messages.example", new_holder_key(), settings=places.settings())
    monkeypatch.setenv("THREETEARS_CONNECTOR_RUN", str(tmp_path / "run"))
    assert run_folder() == tmp_path / "run"


def test_a_session_with_its_own_way_to_the_service_goes_past_every_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "gopher://proxy.example")  # httpx refuses it where it is looked at
    places = Places(tmp_path)
    with pytest.raises(ValueError, match="proxy"):
        Service("https://messages.example", new_holder_key(), settings=places.settings())
    Ticket("https://messages.example", "code", direct=True).choose(places)
    Service("https://messages.example", new_holder_key(), settings=places.settings())
    Ticket("https://messages.example", "code").choose(places)
    assert places.settings().proxy is None


def test_the_plugin_runs_this_installation_s_files(tmp_path: Path) -> None:
    plugin = write_plugin(Places(tmp_path), Path("/opt/3tears-connector")) / "3tears"
    hooks = json.loads((plugin / "hooks" / "hooks.json").read_text())["hooks"]
    assert set(hooks) == {
        "SessionStart",
        "UserPromptSubmit",
        "PostToolBatch",
        "Stop",
        "StopFailure",
        "Notification",
        "SessionEnd",
        "PreToolUse",
    }
    waiting = {name for name, groups in hooks.items() for one in groups[0]["hooks"] if one.get("asyncRewake")}
    assert waiting == {"SessionStart", "UserPromptSubmit", "Stop"}
    assert (plugin / "hook.py").exists()
    assert (
        json.loads((plugin / ".mcp.json").read_text())["mcpServers"]["messages"]["command"] == "/opt/3tears-connector"
    )


def test_commands_say_in_words_what_is_wrong(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("THREETEARS_CONNECTOR_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("THREETEARS_CONNECTOR_AGENT", raising=False)
    monkeypatch.chdir(tmp_path)
    assert main(["check"]) == 1
    assert "3tears-connector join" in capsys.readouterr().out
    assert main(["add-agent", "x"]) == 1
    assert "nobody is signed in" in capsys.readouterr().err.lower()
    assert main(["set", "headless", "maybe"]) == 1
    assert main(["set", "headless", "on"]) == 0
    assert main(["join", "http://127.0.0.1:1", "a-code"]) == 75  # a service that is away is no "no"
    assert Places(tmp_path / "home").settings().headless is True
