"""What Claude Code runs at each step: hand the hook's input to the connector beside this session, and print what it says.

    python -I -S hook.py hook     a step: answers at once, or not at all
    python -I -S hook.py wait     the waiting hook: stays until there is something to wake the session for, and exits 2 with it

Copied into the plugin and run by itself, so it imports the little it needs and nothing else: it runs at every step, and an
import costs more than all it does. Whatever goes wrong here exits 0 and prints nothing. A message waits; Claude never does.
"""

from __future__ import annotations

import os
import socket
import sys
from time import monotonic, sleep

__all__ = ["main"]

#: how long a step may take in all before it goes on without us, in seconds
_STEP = 1.0
#: how long the waiting hook looks for a connector that is not there, in seconds: it starts beside us, or starts again
_ABSENT = 60


def _parent() -> str:
    """the Claude Code process this hook is of.

    :return: its process id
    :rtype: str
    """
    return os.environ.get("CLAUDE_PID") or str(os.getppid())


def _connect(pid: str) -> socket.socket:
    """a connection to the connector beside a Claude Code process.

    :param pid: that process
    :ptype pid: str
    :return: the connection
    :rtype: socket.socket
    :raises OSError: when none listens, or the directory is not this user's own
    """
    # as places.py makes it; held to its owner here
    folder = os.environ.get("THREETEARS_CONNECTOR_RUN") or f"/tmp/3tears-connector-{os.getuid()}"  # noqa: S108
    found = os.lstat(folder)
    if found.st_uid != os.getuid() or found.st_mode & 0o077:
        raise OSError("not ours")
    made = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    made.settimeout(_STEP)
    made.connect(f"{folder}/{int(pid)}.sock")
    return made


def _ask(pid: str, mode: str, said: bytes, patience: float | None) -> bytes:
    """hand over a hook's input and take what comes back.

    :param pid: the Claude Code process
    :ptype pid: str
    :param mode: ``hook`` or ``wait``
    :ptype mode: str
    :param said: the hook's input
    :ptype said: bytes
    :param patience: how long to wait for each part, in seconds; ``None`` for ever
    :ptype patience: float | None
    :return: what the connector says; empty for nothing
    :rtype: bytes
    :raises OSError: when it is not there, or goes away before it has answered
    """
    sock = _connect(pid)
    head = f"{mode} {len(said)}\n".encode()
    sock.sendall(head + said)
    sock.settimeout(patience)
    got = b""
    while part := sock.recv(65536):
        got += part
    size, _, body = got.partition(b"\n")
    if not size or len(body) != int(size):
        raise OSError("it went away")
    return body


def _alive(pid: str) -> bool:
    """whether a process still runs.

    :param pid: it
    :ptype pid: str
    :return: whether
    :rtype: bool
    """
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    return True


def _wait(pid: str, said: bytes) -> bytes:
    """stay until there is something to wake the session for.

    :param pid: the Claude Code process
    :ptype pid: str
    :param said: the hook's input
    :ptype said: bytes
    :return: what to wake it with; empty for nothing
    :rtype: bytes
    """
    gone = monotonic()
    while monotonic() - gone < _ABSENT and _alive(pid):
        began = monotonic()
        try:
            return _ask(pid, "wait", said, None)
        except OSError, ValueError:
            # one that was there for a while has gone just now, and may come back
            gone = monotonic() if monotonic() - began > 2 * _STEP else gone
        sleep(0.3)
    return b""


def main() -> int:
    """run the hook.

    :return: the exit status: 2 wakes the session, 0 says nothing
    :rtype: int
    """
    try:
        mode, said, pid = sys.argv[1], sys.stdin.buffer.read(), _parent()
        if mode == "wait" and os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
            return 0  # ``claude -p`` ends when its hooks have, so one that waits would keep it for ever
        if mode == "wait":
            words = _wait(pid, said)
            sys.stderr.buffer.write(words)
            sys.stderr.flush()
            return 2 if words else 0
        sys.stdout.buffer.write(_ask(pid, "hook", said, _STEP))
        sys.stdout.flush()
    except Exception:  # noqa: BLE001, S110
        # NOSILENT: a hook's failure is read by Claude as an instruction. The connector says when it has heard no hook
        pass
    return 0


if __name__ == "__main__":
    status = main()
    # no clean-up to wait for: what was written is flushed
    os._exit(status)
