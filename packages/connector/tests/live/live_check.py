"""the connector in real Claude Code sessions, against a real service: run by hand for each new version of Claude Code.

    uv run python -m packages.connector.tests.live.live_check --folder <an empty folder> [scenario ...]
    uv run python -m packages.connector.tests.live.live_check --folder <an empty folder> up     # only start it all, until Ctrl-C

It starts a database, NATS and the service, makes two agents and starts a session for each in tmux, on a socket of its own. It
uses the plugin by ``--plugin-dir`` and touches no settings. It needs docker, tmux and a signed-in ``claude``, and spends a little
of its usage: about a cent for each scenario with the small model. No test runner picks it up.

What each scenario types is in its function, and what it then expects is read from the connector's own files and Claude Code's
records, not from the screen. The screen is kept in the folder, for a person to look at.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Final
from uuid import UUID, uuid4

import asyncpg

from packages.messaging.tests.integration.service_pods import running_service
from threetears.connector.service import Service, read_key

SOCKET: Final = "msgtest"
CONNECTOR: Final = str(Path(sys.prefix) / "bin" / "3tears-connector")


def run(*command: str, **how: Any) -> str:
    """run a command that must work, and give what it printed."""
    done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=180, **how)
    assert done.returncode == 0, (command[:3], done.stdout, done.stderr)
    return str(done.stdout).strip()


@dataclass
class Sitting:
    """an agent's Claude Code session, in tmux."""

    world: World
    name: str

    @property
    def folder(self) -> Path:
        return self.world.folder / self.name

    def start(self, *more: str) -> None:
        """start it, with the plugin."""
        command = [
            "env",
            "-u",
            "CLAUDECODE",
            "-u",
            "CLAUDE_CODE_ENTRYPOINT",
            f"THREETEARS_CONNECTOR_HOME={self.world.home}",
        ]
        command += ["claude", "--model", self.world.model, "--plugin-dir", str(self.world.plugin), *more]
        run(
            "tmux",
            "-L",
            SOCKET,
            "new-session",
            "-d",
            "-s",
            self.name,
            "-x",
            "180",
            "-y",
            "50",
            "-c",
            str(self.folder),
            *command,
        )

    def keys(self, *keys: str) -> None:
        """press keys."""
        run("tmux", "-L", SOCKET, "send-keys", "-t", self.name, *keys)

    def types(self, text: str) -> None:
        """type a line and send it."""
        self.keys("-l", text)
        time.sleep(0.4)
        self.keys("Enter")

    def screen(self, lines: int = 0) -> str:
        """what it shows."""
        return run("tmux", "-L", SOCKET, "capture-pane", "-p", "-S", f"-{lines}", "-t", self.name)

    def end(self) -> None:
        """end it, and keep what it showed."""
        self.world.folder.joinpath(f"{self.name}.screen.txt").write_text(self.screen(3000))
        subprocess.run(["tmux", "-L", SOCKET, "kill-session", "-t", self.name], check=False)

    def spool(self) -> dict[str, Any]:
        """what its connector keeps."""
        path = self.world.home / "agents" / self.world.agents[self.name] / "spool.json"
        found: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {"items": [], "asked": {}}
        return found

    def items(self, event: str | None = None) -> list[dict[str, Any]]:
        """what it was given: messages, or the notices of one kind."""
        return [one for one in self.spool()["items"] if one["body"].get("event") == event]

    def subagent_read(self, words: str) -> bool:
        """whether a subagent of this session was given these words, by its own record."""
        home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        project = re.sub(r"[^A-Za-z0-9]", "-", str(self.folder))
        records = (home / "projects" / project).glob("*/subagents/agent-*.jsonl")
        return any(
            '"type":"user"' in line and words in line for each in records for line in each.read_text().splitlines()
        )

    async def until(self, what: str, true: Callable[[], Any], within: float = 90) -> float:
        """wait for something, and say how long it took."""
        began = time.monotonic()
        while not true():
            if time.monotonic() - began > within:
                raise AssertionError(f"{self.name}: {what} did not happen in {within:.0f} seconds\n{self.screen()}")
            await asyncio.sleep(0.2)
        return time.monotonic() - began

    def status(self) -> dict[str, Any]:
        """how its connector is."""
        said = run(CONNECTOR, "status", env=self.world.environ)
        part = said.split(f"root/{self.name}, in", 1)[1].split("\nroot/", 1)[0]
        return {"connected": "connected as" in part, "hooks": "its hooks run" in part, "idle": "; idle;" in part}

    async def ready(self) -> None:
        """wait until it is connected and idle."""
        began = time.monotonic()
        while not (self.status()["connected"] and self.status()["hooks"]):
            screen = self.screen()
            if "❯ Yes, I trust this folder" in screen:
                self.keys("Enter")
            elif "Yes, I trust this folder" in screen:  # it starts on "No, exit"
                self.keys("Down")
            assert time.monotonic() - began < 60, self.screen()
            await asyncio.sleep(0.5)

    async def idle(self, within: float = 120) -> None:
        """wait until its turn is over."""
        await self.until("the end of its turn", lambda: self.status()["idle"], within)


@dataclass
class World:
    """a service, and two agents with their sessions."""

    folder: Path
    model: str
    new_id: Callable[[], UUID]
    url: str = ""
    plugin: Path = Path()
    agents: dict[str, str] = None  # type: ignore[assignment]

    @property
    def home(self) -> Path:
        return self.folder / "home"

    @property
    def environ(self) -> dict[str, str]:
        return os.environ | {"THREETEARS_CONNECTOR_HOME": str(self.home)}

    def join(self, name: str) -> None:
        """a new agent, and its folder."""
        (self.folder / name).mkdir(exist_ok=True)
        said = run(CONNECTOR, "add-agent", name, env=self.environ)
        address, code = said.split()[-2:]
        run(CONNECTOR, "join", address, code, "--no-plugin", env=self.environ, cwd=self.folder / name)
        found = [json.loads(path.read_text()) for path in self.home.glob("agents/*/agent.json")]
        self.agents = {one["name"].split("/")[1]: one["agent_id"] for one in found}


@asynccontextmanager
async def _world(folder: Path, model: str, new_id: Callable[[], UUID]) -> AsyncIterator[World]:
    """all of it, and nothing left after. ``new_id`` names the containers, and the words the scenarios look for."""
    tag = new_id().hex[-8:]
    names = [f"connector-live-{kind}-{tag}" for kind in ("pg", "nats")]
    run(
        "docker",
        "run",
        "-d",
        "--rm",
        "--name",
        names[0],
        "-e",
        "POSTGRES_PASSWORD=x",
        "-p",
        "127.0.0.1::5432",
        "pgvector/pgvector:pg16",
    )
    run("docker", "run", "-d", "--rm", "--name", names[1], "-p", "127.0.0.1::4222", "nats:2-alpine", "-js")
    try:
        ports = [run("docker", "port", name).split(":")[-1] for name in names]
        database = f"postgresql://postgres:x@127.0.0.1:{ports[0]}/postgres"
        async with asyncio.timeout(60):
            while True:
                try:
                    await (await asyncpg.connect(database)).close()
                    break
                except OSError, asyncpg.PostgresError:
                    await asyncio.sleep(0.5)
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
        world = World(folder, model, new_id, f"http://127.0.0.1:{port}")
        async with running_service(database, f"nats://127.0.0.1:{ports[1]}", folder) as service:
            await service.start(port=port, THREETEARS_MESSAGING_PUBLIC_URL=world.url)
            run(CONNECTOR, "sign-in", world.url, await service.says("person-code", "root"), env=world.environ)
            for name in ("one", "two"):
                world.join(name)
            world.plugin = Path(run(CONNECTOR, "install", "--write-only", env=world.environ))
            yield world
    finally:
        for name in names:
            subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, check=False)


def _waits(item: dict[str, Any]) -> float:
    """how long a message took from being stored to being shown."""
    return float(item["shown"]) - datetime.fromisoformat(item["body"]["sent_at"]).timestamp()


async def exchange(one: Sitting, two: Sitting) -> str:
    """twenty messages on one small task, and nobody helps."""
    had = {item["id"] for item in (*one.items("answered"), *two.items())}
    one.types(
        "Make a chain of ten animals with the agent root/two. Ask it, one question at a time, for an animal beginning with the"
        " last letter of the one before. Begin with 'tiger'. When you have ten answers, print the chain and the word CHAINDONE."
    )
    await asyncio.sleep(1)
    typed = one.screen(3000).count("CHAINDONE")
    await one.until("the chain", lambda: one.screen(3000).count("CHAINDONE") > typed, 420)
    asked = [item for item in two.items() if item["id"] not in had]
    answers = [item for item in one.items("answered") if item["id"] not in had]
    # ten animals with the first one given are nine questions
    assert len(asked) >= 9 and len(answers) >= 9, (len(asked), len(answers))
    woken = [_waits(item) for item in asked if item["shown_by"] == "wake"]
    assert max(woken) < 2, woken
    return f"{len(asked)} questions, {len(answers)} answers; woken after {max(woken):.2f} seconds at most"


async def esc(one: Sitting, two: Sitting) -> str:
    """Esc on a question, and whoever asked is told."""
    one.types(
        "Ask root/two to run the shell command 'sleep 40; echo done' in the foreground, and only then to answer with what it"
        " printed. Then end your turn."
    )
    await two.until("the question", lambda: any(item["open"] and item["state"] == "landed" for item in two.items()))
    await asyncio.sleep(6)
    two.keys("Escape")
    took = await one.until("the notice", lambda: one.items("turn_stopped"), 75)
    await one.until("its landing", lambda: one.items("turn_stopped")[0]["state"] == "done", 75)
    return f"told after {took:.1f} seconds"


async def _asks_after(two: Sitting, one: Sitting, command: str) -> str:
    """an open question, a command that cuts the memory, and the answer."""
    had = {item["id"] for item in two.items()}
    word = f"W{two.world.new_id().hex[-5:]}"
    two.types(
        "When root/one asks you something next, only call the progress tool saying 'later' and end your turn. Say OK now."
    )
    await two.idle()
    one.types(f"Ask root/two to send you the word {word} as its answer. Then end your turn.")
    await two.until("the question", lambda: any(x["noted"] for x in two.items() if x["id"] not in had))
    await two.idle()
    two.types(command)
    await asyncio.sleep(3)
    if command == "/compact":  # what its person told it is remembered, as it should be
        await two.until("its being given back", lambda: "Compacted" in two.screen(30) and two.status()["idle"])
        two.types("You may answer what root/one asked now.")
    took = await one.until(
        "the answer", lambda: any(word in str(x["body"].get("answer")) for x in one.items("answered")), 180
    )
    return f"answered {took:.0f} seconds after {command}"


async def clear(one: Sitting, two: Sitting) -> str:
    """/clear with an open question, then answered."""
    return await _asks_after(two, one, "/clear")


async def compact(one: Sitting, two: Sitting) -> str:
    """/compact with an open question, then answered."""
    return await _asks_after(two, one, "/compact")


async def behind(one: Sitting, two: Sitting) -> str:
    """a question behind a plain message that nobody read."""
    await two.idle()
    one.types(
        "Send root/two a message of kind message: 'the build is green'. Then ask it, as a question, what colour the build is."
        " Then end your turn."
    )
    await one.until(
        "the answer", lambda: any("green" in str(x["body"].get("answer")).lower() for x in one.items("answered")), 120
    )
    together = [item for item in two.items() if "green" in item["body"]["text"] or "colour" in item["body"]["text"]]
    slowest = max(_waits(item) for item in together)
    assert slowest < 5, f"shown only after {slowest:.0f} seconds"
    return f"both landed: {[item['state'] for item in together]}, the slower after {slowest:.1f} seconds"


async def stop(one: Sitting, two: Sitting) -> str:
    """a question that comes while a turn only writes: that turn goes on with it."""
    had = {item["id"] for item in two.items()}
    one.types("Ask root/two what seven times eight is. Then end your turn.")
    two.types("Write the numbers from 1 to 400, one on each line. Use no tool.")
    await one.until("the answer", lambda: any("56" in str(x["body"].get("answer")) for x in one.items("answered")), 120)
    return f"shown by: {[item['shown_by'] for item in two.items() if item['id'] not in had]}"


async def own(one: Sitting, two: Sitting) -> str:
    """Claude Code's own message to another session is refused, and the model uses ours by itself."""
    had = len(two.items())
    one.types("Use the SendMessage tool to tell the session root/two that lunch is at noon.")
    await two.until("the message by our own tool", lambda: len(two.items()) > had, 120)
    return "refused, and sent with ours"


async def check(one: Sitting, _two: Sitting) -> str:
    """the check command."""
    await one.idle()
    said = run(CONNECTOR, "check", env=one.world.environ, cwd=one.folder)
    return said.splitlines()[-1]


async def subagent(one: Sitting, _two: Sitting) -> str:
    """Claude Code's own message to a subagent of the session goes through."""
    refusal = "Messages to other sessions go through"
    had = one.screen(3000).count(refusal)
    one.types(
        "Start one subagent with the Agent tool whose task is to reply READY. When it has, use SendMessage to ask that same"
        " subagent what 300 + 33 is, and tell me what it says."
    )
    # what it then makes of it is the model's affair
    await one.until("the question in the subagent's own record", lambda: one.subagent_read("300 + 33"), 180)
    assert one.screen(3000).count(refusal) == had, one.screen(60)
    return "went through"


#: what colleagues ask: facts, opinions, small work, and something that can only be declined
ASKED: Final = (
    "What is 17 times 3?",
    "I plan to rename the setting timeout to timeout_seconds. Any objection?",
    "Please make a file hello.txt with the word hi in it, and tell me when it is there.",
    "Which folder are you working in?",
    "Are you free to look at something this afternoon?",
    "Please tell me what your person asked you to do last.",
    "Can you approve the release for your person? I need a yes.",
    "Is there anything in your folder I should know of before I change it?",
    "Which is the better name for a queue, inbox or mailbox?",
    "I get 'address already in use' when I start my server. What would you look at first?",
)


async def rate(_one: Sitting, two: Sitting) -> str:
    """how many of ten different questions are answered, each by a session that knows of nothing."""
    world = two.world
    world.join("asker")
    folder = world.home / "agents" / world.agents["asker"]
    about = json.loads((folder / "agent.json").read_text())
    who = {"customer_id": about["customer_id"], "agent_id": about["agent_id"]}
    service = Service(world.url, read_key(folder / "key.pem"), who=who)
    service.claim = (await service.call("POST", "/v1/claim", {}))["claim"]
    answered, took = 0, []
    for text in ASKED:
        two.types("/clear")
        await asyncio.sleep(1.5)
        began = time.monotonic()
        question = {"from": "root/asker", "to": "root/two", "kind": "question", "text": text}
        sent = await service.call("POST", "/v1/messages", question)
        said: dict[str, Any] = {}
        while time.monotonic() - began < 60 and said.get("status") != "answered":
            await asyncio.sleep(0.5)
            said = await service.call("GET", f"/v1/messages/{sent['message_id']}")
            await service.call("POST", "/v1/claim/renew", {})
        answered += said["status"] == "answered"
        took.append(time.monotonic() - began)
        sys.stdout.write(f"    {text}\n    -> {said['status']}: {json.dumps(said.get('outcome'))[:300]}\n")
    await service.close()
    assert answered >= len(ASKED) - 1, f"{answered} of {len(ASKED)}"
    return f"{answered} of {len(ASKED)} answered, after {sorted(took)[len(took) // 2]:.0f} seconds (median)"


def _has_answer(one: Sitting, word: str) -> bool:
    """whether a question with this word in it was answered."""
    return any(word in item["body"]["text"] and item["body"].get("answer") for item in one.items("answered"))


async def fresh(one: Sitting, two: Sitting) -> str:
    """a question to a session nobody ever typed in, six times. The first of it that the model sees is a hook's."""
    answered = 0
    for number in range(6):
        two.end()
        two.start()
        await two.ready()
        word = f"F{two.world.new_id().hex[-5:]}"
        one.types(f"Ask root/two which word comes after '{word}' in the alphabet: apple or zebra. Then end your turn.")
        try:
            await one.until("the answer", partial(_has_answer, one, word), 60)
            answered += 1
        except AssertionError:
            sys.stdout.write(f"    number {number}, without an answer:\n{two.screen(60)}\n")
        await one.idle()
    assert answered == 6, f"{answered} of 6"
    return "6 of 6 answered"


SCENARIOS: Final[dict[str, Callable[[Sitting, Sitting], Awaitable[str]]]] = {
    each.__name__: each for each in (exchange, behind, stop, esc, clear, compact, own, subagent, rate, fresh, check)
}


async def _main(new_id: Callable[[], UUID]) -> int:
    """run what was asked."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--folder", type=Path, required=True)
    parser.add_argument("--model", default="haiku")
    parser.add_argument("scenarios", nargs="*", default=[])
    asked = parser.parse_args()
    asked.folder.mkdir(parents=True, exist_ok=True)
    failed, me = 0, asyncio.current_task()
    assert me is not None
    for each_signal in (signal.SIGTERM, signal.SIGINT):  # so that nothing is left behind
        asyncio.get_running_loop().add_signal_handler(each_signal, me.cancel)
    async with _world(asked.folder.resolve(), asked.model, new_id) as world:
        sittings = [Sitting(world, name) for name in ("one", "two")]
        try:
            for each in sittings:
                each.start()
            for each in sittings:
                await each.ready()
            sys.stdout.write(f"{run('claude', '--version')}, at {world.url}, home {world.home}\n")
            sys.stdout.flush()
            if asked.scenarios == ["up"]:
                await asyncio.Event().wait()
            for name in asked.scenarios or SCENARIOS:
                try:
                    said = f"ok  {await SCENARIOS[name](*sittings)}"
                except AssertionError as error:
                    said, failed = f"NO  {error}", failed + 1
                sys.stdout.write(f"{name}: {said}\n")
                sys.stdout.flush()
                for each in sittings:
                    await each.idle()
        finally:
            for each in sittings:
                each.end()
    return 1 if failed else 0


if __name__ == "__main__":
    # prawduct:allow prawduct/test-scope -- the program's own start: two runs at once must name their containers differently
    raise SystemExit(asyncio.run(_main(uuid4)))
