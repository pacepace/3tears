"""The client against the real number service: one copy, built from services/numbers and started on loopback.

Not collected by the suites (the file name is not ``test_*.py``): it builds the Go binary, and the testament pool's
image has no Go. Run it by name on a machine with Go (packages/numbers/README.md):

    TESTAMENT=off TESTAMENT_OFF_REASON="builds the Go number service; the pool image has no Go" \\
      ./scripts/test.sh numbers packages/numbers/tests/live/number_service_live.py

It fails, never skips, when Go is missing: it only runs when asked for by name.
"""

from __future__ import annotations

import json
import secrets
import shutil
import socket
import subprocess
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from threetears.numbers import (
    MAX_ENTRY_BYTES,
    EntryContent,
    EntryTooLargeError,
    KeyRange,
    NotWriterError,
    NumbersClient,
    WriterHeldError,
)
from threetears.numbers.entries import stored_entry_json

_SERVICE_DIR = Path(__file__).resolve().parents[4] / "services" / "numbers"
_SHA = "0123456789abcdef" * 4
_START_SECONDS = 60.0


@dataclass(frozen=True)
class _Copy:
    """One running copy: where it answers and where its caller token is."""

    url: str
    caller_token_ref: str
    caller_token: str


def _free_port() -> int:
    """A loopback port nothing listens on now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


def _log_tail(path: Path) -> str:
    """The last lines a copy wrote, for a failure message."""
    return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]) if path.exists() else ""


@pytest.fixture(scope="module")
def numbers_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The service built from this tree."""
    go = shutil.which("go")
    if go is None:
        pytest.fail("Go is not on PATH: this test builds services/numbers (see the module docstring)")
    binary = tmp_path_factory.mktemp("numbers-bin") / "numbers"
    built = subprocess.run(
        [go, "build", "-o", str(binary), "./cmd/numbers"],
        cwd=_SERVICE_DIR,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert built.returncode == 0, f"go build failed:\n{built.stdout}\n{built.stderr}"
    return binary


@pytest.fixture
def one_copy(numbers_binary: Path, tmp_path: Path) -> Iterator[_Copy]:
    """One copy with its own data directory, a caller and an operator token in files, ready to serve."""
    caller_token = secrets.token_urlsafe(36)
    caller_file = tmp_path / "caller-token"
    caller_file.write_text(caller_token + "\n", encoding="utf-8")
    operator_file = tmp_path / "operator-token"
    operator_file.write_text(secrets.token_urlsafe(36), encoding="utf-8")
    peer = f"http://127.0.0.1:{_free_port()}"
    http_port = _free_port()
    log_path = tmp_path / "copy.log"
    with log_path.open("w", encoding="utf-8") as log_file:
        process = subprocess.Popen(
            [
                str(numbers_binary),
                "-name=n0",
                f"-data-dir={tmp_path / 'data'}",
                f"-peer-listen={peer}",
                f"-peer-advertise={peer}",
                f"-initial-cluster=n0={peer}",
                "-TEST-ONLY-plain-loopback-peers",
                f"-listen=127.0.0.1:{http_port}",
                f"-caller-token-ref=file://{caller_file}",
                f"-operator-token-ref=file://{operator_file}",
            ],
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    url = f"http://127.0.0.1:{http_port}"
    try:
        deadline = time.monotonic() + _START_SECONDS
        while True:
            assert process.poll() is None, f"the copy exited ({process.returncode}):\n{_log_tail(log_path)}"
            try:
                if httpx.get(f"{url}/readyz", timeout=1.0).status_code == 200:
                    break
            except httpx.TransportError:
                pass  # NOSILENT: not listening yet; the deadline below bounds the wait
            assert time.monotonic() < deadline, f"the copy was not ready in {_START_SECONDS} s:\n{_log_tail(log_path)}"
            time.sleep(0.2)
        yield _Copy(url=url, caller_token_ref=f"file://{caller_file}", caller_token=caller_token)
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=15)


@pytest.fixture
async def client(one_copy: _Copy) -> AsyncIterator[NumbersClient]:
    async with NumbersClient([one_copy.url], caller_token_ref=one_copy.caller_token_ref) as numbers:
        yield numbers


def _content(name: str) -> EntryContent:
    return EntryContent(
        tables=("results",),
        file=f"live/results/{name}",
        sha256=_SHA,
        ranges=(KeyRange("results", "VA|<1&2>", "VA|9\u2028"),),
    )


async def test_claim_append_read_and_a_stale_token_refused(client: NumbersClient) -> None:
    writer = await client.claim("live", "writer-a", 10)
    assert writer.head == 0
    with pytest.raises(WriterHeldError):
        await client.claim("live", "writer-b", 10)

    commit = await client.append("live", 0, writer.token, "req-1", _content("n1"))
    assert (commit.number, commit.head, commit.read_back) == (1, 1, False)
    assert commit.revision is not None and commit.revision > 0
    again = await client.append("live", 0, writer.token, "req-1", _content("n1"))
    assert again.number == 1, "a repeat of a committed append, same request id, answers committed again"

    page = await client.read("live", after=0)
    assert page.head == 1
    [entry] = page.entries
    assert (entry.number, entry.request_id, entry.token, entry.file) == (1, "req-1", writer.token, "live/results/n1")
    assert entry.ranges == (KeyRange("results", "VA|<1&2>", "VA|9\u2028"),)

    await client.renew("live", writer.token)
    await client.release("live", writer.token)
    newer = await client.claim("live", "writer-b", 10)
    assert newer.token > writer.token and newer.head == 1

    with pytest.raises(NotWriterError):
        await client.append("live", 1, writer.token, "req-2", _content("n2"))
    with pytest.raises(NotWriterError):
        await client.renew("live", writer.token)
    with pytest.raises(NotWriterError):
        await client.release("live", writer.token)
    assert (await client.read("live", after=1)).entries == ()
    assert (await client.append("live", 1, newer.token, "req-2", _content("n2"))).number == 2


async def test_the_client_counts_an_entry_as_the_service_stores_it(client: NumbersClient, one_copy: _Copy) -> None:
    """the stored bytes are the client's text with the real time; an entry the client counts at the limit is taken."""
    writer = await client.claim("sizes", "writer-a", 10)
    plain = stored_entry_json("sizes", 1, writer.token, "req-1", EntryContent(("results",), "f", _SHA))
    pad = MAX_ENTRY_BYTES - len(plain.encode("utf-8")) - len('{"table":"results","first":"","last":""}')
    at_limit = EntryContent(("results",), "f", _SHA, (KeyRange("results", "x" * pad, ""),))
    assert len(stored_entry_json("sizes", 1, writer.token, "req-1", at_limit).encode("utf-8")) == MAX_ENTRY_BYTES
    assert (await client.append("sizes", 0, writer.token, "req-1", at_limit)).number == 1

    over = EntryContent(("results",), "f", _SHA, (KeyRange("results", "x" * (pad + 1), ""),))
    with pytest.raises(EntryTooLargeError):
        await client.append("sizes", 1, writer.token, "req-2", over)

    tricky = _content("n2")
    assert (await client.append("sizes", 1, writer.token, "req-2", tricky)).number == 2
    raw = httpx.post(
        f"{one_copy.url}/v1/read",
        json={"log": "sizes", "after": 1, "limit": 1, "wait_seconds": 0},
        headers={"Authorization": f"Bearer {one_copy.caller_token}"},
        timeout=5.0,
    ).text
    stamped = json.loads(raw)["entries"][0]["time"]
    assert stored_entry_json("sizes", 2, writer.token, "req-2", tricky, stamped) in raw
