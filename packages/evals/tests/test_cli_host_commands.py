"""A host's own subcommands beside the engine's: mounted, parsed, handed the factory's host, and refused on a clash.

A product mounting :func:`~threetears.evals.quick.run_cli` under its own CLI passes
:class:`~threetears.evals.quick.HostCommand` values; each is parsed like the engine's commands and its
handler is handed the very host object the factory built. A name the engine already uses — or one two
host commands share — is refused before anything is parsed.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from typing import Any

import pytest

from threetears.evals import Eval
from threetears.evals.kernel.errors import NotFoundError
from threetears.evals.kernel.host import EvalHost
from threetears.evals.kernel.host import ReplayMiss
from threetears.evals.quick import HostCommand, as_host, run_cli
from threetears.evals.quick.cli import ENGINE_COMMANDS


def _graded(case: Mapping[str, Any], answer: Any) -> float:
    return 1.0


async def _answer(case: Mapping[str, Any]) -> float:
    return 1.0


def _host() -> EvalHost:
    """A fresh host for one eval, in memory."""
    return as_host([Eval([{"q": "a"}], _answer, [_graded])], store=":memory:")


def host_for_the_command_line() -> EvalHost:
    """The host a ``--host`` spec names, as a product's module would expose its factory."""
    return _host()


class _Capture:
    """A host command that records what it was handed, and exits with a chosen code."""

    def __init__(self, exit_code: int = 0) -> None:
        self.exit_code = exit_code
        self.seen: list[tuple[Any, argparse.Namespace]] = []

    def configure(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("session", help="the session to capture")
        parser.add_argument("--note", default=None)

    def handle(self, host: Any, args: argparse.Namespace) -> int:
        self.seen.append((host, args))
        return self.exit_code

    def command(self, name: str = "capture") -> HostCommand:
        return HostCommand(name=name, help="Record a witnessed session.", configure=self.configure, handler=self.handle)


def test_a_host_command_runs_with_the_host_the_factory_built() -> None:
    built: list[Any] = []

    def factory() -> Any:
        # A fresh host per call, so "the host the factory built" is one object and not merely an equal one.
        built.append(_host())
        return built[-1]

    capture = _Capture(exit_code=7)
    code = run_cli(
        ["capture", "s-1", "--scope", "dev", "--note", "tuesday"], host_factory=factory, commands=[capture.command()]
    )
    assert code == 7
    ((handed, args),) = capture.seen
    assert len(built) == 1 and handed is built[0]
    assert (args.command, args.scope, args.session, args.note) == ("capture", "dev", "s-1", "tuesday")


def test_a_coroutine_handler_is_run_to_completion() -> None:
    seen: list[str] = []

    async def handle(host: Any, args: argparse.Namespace) -> int:
        seen.append(args.scope)
        return 0

    command = HostCommand(name="capture", help="capture", configure=lambda _parser: None, handler=handle)
    assert run_cli(["capture", "--scope", "dev"], host_factory=_host, commands=[command]) == 0
    assert seen == ["dev"]


def test_a_host_command_named_on_the_command_line_takes_host_too() -> None:
    capture = _Capture()
    spec = f"{__name__}:host_for_the_command_line"
    assert run_cli(["capture", "s-1", "--scope", "dev", "--host", spec], commands=[capture.command()]) == 0
    ((_, args),) = capture.seen
    assert (args.host, args.session) == (spec, "s-1")


def test_a_refusal_a_host_command_raises_exits_two(capsys: pytest.CaptureFixture[str]) -> None:
    def handle(host: Any, args: argparse.Namespace) -> int:
        raise NotFoundError("session", "s-404", remedy="list them first")

    command = HostCommand(name="capture", help="capture", configure=lambda _parser: None, handler=handle)
    assert run_cli(["capture", "--scope", "dev"], host_factory=_host, commands=[command]) == 2
    assert "capture: " in capsys.readouterr().err


def test_a_replay_miss_a_host_command_meets_is_a_refusal_and_no_traceback(capsys: pytest.CaptureFixture[str]) -> None:
    def handle(host: Any, args: argparse.Namespace) -> int:
        raise ReplayMiss("recording judge.jsonl: no call is recorded for the prompt 'x'")

    command = HostCommand(name="capture", help="capture", configure=lambda _parser: None, handler=handle)
    assert run_cli(["capture", "--scope", "dev"], host_factory=_host, commands=[command]) == 2
    said = capsys.readouterr().err
    assert "no call is recorded" in said and "Traceback" not in said


@pytest.mark.parametrize("name", ENGINE_COMMANDS)
def test_a_host_command_taking_an_engine_commands_name_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match=f"host command '{name}' collides with the engine's own"):
        run_cli([name, "--scope", "dev"], host_factory=_host, commands=[_Capture().command(name)])


def test_two_host_commands_sharing_a_name_are_refused() -> None:
    with pytest.raises(ValueError, match="two host commands are both named 'capture'"):
        run_cli(
            ["capture", "s-1", "--scope", "dev"],
            host_factory=_host,
            commands=[_Capture().command(), _Capture().command()],
        )


def test_the_engine_commands_still_work_beside_a_host_command(capsys: pytest.CaptureFixture[str]) -> None:
    capture = _Capture()
    assert run_cli(["ls", "--scope", "empty"], host_factory=_host, commands=[capture.command()]) == 0
    assert capsys.readouterr().out.splitlines() == ["templates (0)", "runs (0)", "campaigns (0)"]
    assert capture.seen == []


def test_the_usage_line_names_the_host_commands(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        run_cli([], host_factory=_host, commands=[_Capture().command()])
    assert "{run,ls,report,bundle,spend,gate,frontier,judge-temperature,capture}" in capsys.readouterr().err
