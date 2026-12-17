"""A whole file read from the event loop by awaiting :func:`aread_bytes`: the bytes and errors of ``Path.read_bytes``,
read on a thread while the loop runs.

Why: a consumer's serving process may await IO but may not hand work to a thread itself (reports' rule, owner ruling
2026-12-11); the read's hand-off is 3tears', as ``atomic_write``'s write is.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest

from threetears.core.utils import aread_bytes


async def test_it_reads_what_read_bytes_reads(tmp_path: Path) -> None:
    """Flips if the bytes differ from ``Path.read_bytes``' for the same file, by Path or by str."""
    path = tmp_path / "stored.gz"
    path.write_bytes(b"\x1f\x8b" + bytes(range(256)) * 40)
    assert await aread_bytes(path) == path.read_bytes()
    assert await aread_bytes(str(path)) == path.read_bytes()


async def test_a_missing_file_raises_as_read_bytes_does(tmp_path: Path) -> None:
    """Flips if a missing file is answered (empty, None) instead of raising ``FileNotFoundError``."""
    with pytest.raises(FileNotFoundError):
        await aread_bytes(tmp_path / "absent")


async def test_the_read_runs_off_the_loop_which_runs_meanwhile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the read runs on the event loop's own thread. The read waits for a callback the loop runs: run on the
    loop, it could never run."""
    path = tmp_path / "spec.json"
    path.write_bytes(b"{}")
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    ran = threading.Event()
    seen: dict[str, Any] = {}
    read_bytes = Path.read_bytes

    def waiting(self: Path) -> bytes:
        seen["thread"] = threading.get_ident()
        seen["loop ran"] = threading.get_ident() != loop_thread and ran.wait(timeout=30)
        return read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", waiting)
    loop.call_soon(ran.set)
    assert await aread_bytes(path) == b"{}"
    assert seen["thread"] != loop_thread, "the read ran on the event loop's thread"
    assert seen["loop ran"], "the loop did not run while the file was read"
