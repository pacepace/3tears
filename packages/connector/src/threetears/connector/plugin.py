"""the Claude Code plugin: the hooks and the tools' server, written for this installation and handed to Claude Code.

Its files name the Python and the program of this installation, as a hook runs at every step and must not look for either.
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Any, Final

from threetears.connector.places import ConnectorError, Places
from threetears.connector.program import SERVER_NAME

__all__ = ["PLUGIN", "install_plugin", "program_path", "uninstall_plugin", "write_plugin"]

#: the plugin's name, and its marketplace's
PLUGIN: Final[str] = "3tears"

#: two weeks. At its end the waiting hook is ended and not started again until the session's next turn
_WAITS: Final[int] = 1_209_600

#: the tools a hook runs before. The rest run without one
_BEFORE: Final[str] = r"SendMessage|Agent|Task|mcp__(plugin_.*_)?messages__.*"


def program_path() -> Path:
    """this program, as another is told to start it.

    :return: its path
    :rtype: Path
    :raises ConnectorError: when it is not installed anywhere it will stay
    """
    here = Path(sys.prefix) / "bin" / "3tears-connector"
    if not here.exists():
        raise ConnectorError(
            "3tears-connector is not installed here. Install it with `uv tool install 3tears-connector`"
        )
    return here


def _server_for(program: Path) -> dict[str, Any]:
    """the tools' server, as an MCP configuration names it.

    :param program: this program
    :ptype program: Path
    :return: the configuration
    :rtype: dict[str, Any]
    """
    return {"mcpServers": {SERVER_NAME: {"command": str(program), "args": ["mcp"]}}}


def _hooks_for(hook: str) -> dict[str, Any]:
    """the hooks, as Claude Code's settings and a plugin have them.

    :param hook: ``hook.py`` as the command names it, quoted
    :ptype hook: str
    :return: the configuration
    :rtype: dict[str, Any]
    """
    # -I and -S: it needs nothing installed, and starts in half the time without looking for it
    run = f"{shlex.quote(sys.executable)} -I -S {hook}"
    step = {"type": "command", "command": f"{run} hook", "timeout": 5}
    wait = {"type": "command", "command": f"{run} wait", "asyncRewake": True, "timeout": _WAITS}
    plain = ("PostToolBatch", "StopFailure", "Notification", "SessionEnd")
    return {
        "hooks": {
            **{name: [{"hooks": [step]}] for name in plain},
            # a prompt starts a waiting hook too: after Esc no other hook runs, and the session could not be woken again
            **{name: [{"hooks": [step, wait]}] for name in ("SessionStart", "UserPromptSubmit", "Stop")},
            "PreToolUse": [{"matcher": _BEFORE, "hooks": [step]}],
        }
    }


def write_plugin(places: Places, program: Path) -> Path:
    """write the plugin, in a marketplace of its own.

    :param places: where things are kept
    :ptype places: Places
    :param program: this program
    :ptype program: Path
    :return: the marketplace's folder; the plugin is the folder of its name in it
    :rtype: Path
    """
    market = places.home / "plugin"
    if market.exists():
        shutil.rmtree(market)
    plugin = market / PLUGIN
    about = {
        "name": PLUGIN,
        "description": "Messages between agents and people, in any session and on any machine",
        "version": version("3tears-connector"),
    }
    files = {
        market / ".claude-plugin" / "marketplace.json": {
            "name": PLUGIN,
            "owner": {"name": "3tears"},
            "plugins": [about | {"source": f"./{PLUGIN}"}],
        },
        plugin / ".claude-plugin" / "plugin.json": about,
        plugin / ".mcp.json": _server_for(program),
        plugin / "hooks" / "hooks.json": _hooks_for('"${CLAUDE_PLUGIN_ROOT}/hook.py"'),
    }
    for path, said in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(said, indent=2) + "\n")
    shutil.copyfile(Path(__file__).with_name("hook.py"), plugin / "hook.py")
    return market


def _claude(*arguments: str) -> None:
    """run a command of Claude Code's.

    :param arguments: the command
    :ptype arguments: str
    :return: nothing
    :rtype: None
    :raises ConnectorError: when it failed
    """
    try:
        ran = subprocess.run(["claude", *arguments], capture_output=True, text=True, timeout=120, check=False)  # noqa: S603, S607
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConnectorError(f"`claude {' '.join(arguments)}` could not be run ({type(exc).__name__})") from exc
    if ran.returncode != 0:
        raise ConnectorError(f"`claude {' '.join(arguments)}` failed: {(ran.stderr or ran.stdout).strip()[:400]}")


def install_plugin(places: Places) -> Path:
    """write the plugin and have Claude Code use it in every session that starts from now on.

    :param places: where things are kept
    :ptype places: Places
    :return: the marketplace's folder
    :rtype: Path
    :raises ConnectorError: when Claude Code did not take it
    """
    market = write_plugin(places, program_path())
    _claude("plugin", "marketplace", "add", str(market))
    _claude("plugin", "marketplace", "update", PLUGIN)  # when it was known already, with files of an older version
    _claude("plugin", "install", f"{PLUGIN}@{PLUGIN}")
    return market


def uninstall_plugin(places: Places) -> None:
    """have Claude Code use it no more. Keys and messages stay.

    :param places: where things are kept
    :ptype places: Places
    :return: nothing
    :rtype: None
    :raises ConnectorError: when Claude Code did not let go of it
    """
    _claude("plugin", "uninstall", f"{PLUGIN}@{PLUGIN}")
    _claude("plugin", "marketplace", "remove", PLUGIN)
    if (places.home / "plugin").exists():
        shutil.rmtree(places.home / "plugin")
