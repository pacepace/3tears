"""a change log that is back empty under the settings it had is a lost log, whatever its numbers say.

Servers that all restart with their disks kept bring a memory stream back with its name, its settings, its incarnation and
its creation time, and with no message: it numbers from one again. A reader that compares numbers under one incarnation
then takes what it never heard for known. The log's first record tells: it is not the one the stream is labelled with.
"""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from nats.errors import TimeoutError as NatsTimeoutError
from nats.js.api import StreamConfig

from threetears.nats import KvError, NatsClient
from threetears.nats.change_log import (
    CHANGE_LOG_AGED_OUT_THROUGH_METADATA,
    CHANGE_LOG_BEGAN_METADATA,
    CHANGE_LOG_CONTINUES_METADATA,
    CHANGE_LOG_INCARNATION_METADATA,
)

_BUCKET = "3tears-epoch-changes"
_STREAM = f"KV_{_BUCKET}"
_KEY = "_all.groups.e"


class _Server:
    """the one stream of a broker, as its API answers of it: its settings, and the times of the messages it holds."""

    def __init__(self) -> None:
        self.config: StreamConfig | None = None
        self.held: list[tuple[int, str]] = []
        self.last_seq = 0
        self.clock = 0
        self.updates: list[StreamConfig] = []
        self.answers_updates = True

    def all_restart(self) -> None:
        """the settings stay, the messages do not."""
        self.held, self.last_seq = [], 0

    def append(self) -> None:
        self.clock += 1
        self.last_seq += 1
        self.held.append((self.last_seq, f"2026-01-01T00:00:{self.clock:02}Z"))

    async def request(self, subject: str, _payload: bytes, **_options: Any) -> Any:
        assert subject == f"$JS.API.STREAM.INFO.{_STREAM}"
        answer: dict[str, Any] = {"error": {"code": 404, "err_code": 10059, "description": "stream not found"}}
        if self.config is not None:
            first, at = self.held[0] if self.held else (self.last_seq + 1, "0001-01-01T00:00:00Z")
            state = {"messages": len(self.held), "bytes": 0, "first_seq": first, "last_seq": self.last_seq}
            answer = {
                "config": self.config.as_dict(),
                "created": "2026-01-01T00:00:00Z",
                "state": state | {"first_ts": at, "consumer_count": 0},
            }
        return SimpleNamespace(data=json.dumps(answer).encode(), headers=None)

    async def add_stream(self, config: StreamConfig) -> None:
        self.config = config

    async def update_stream(self, config: StreamConfig) -> None:
        self.updates.append(config)
        if not self.answers_updates:
            raise NatsTimeoutError
        self.config = config

    def label(self, name: str) -> str | None:
        assert self.config is not None
        return (self.config.metadata or {}).get(name)


async def _log_on(server: _Server) -> Any:
    raw = MagicMock()
    raw.jetstream.return_value = server
    raw.request = server.request

    async def connected(_servers: list[str], _options: dict[str, Any], _url: str) -> Any:
        return raw

    client = await NatsClient.connect(
        establish_connection=connected,
        nats_url="nats://localhost:4222",
        nats_subject_namespace="3tears",
        client_name="hub-x",
        verify_jetstream=False,
    )
    return client.change_log("epoch-changes")


async def _declare(log: Any, **more: Any) -> Any:
    return await log.declare(max_age=timedelta(hours=24), max_bytes=4096, replicas=3, **more)


async def _running(records: int = 3) -> tuple[_Server, Any]:
    """a log that holds some records and is labelled with its first."""
    server = _Server()
    log = await _log_on(server)
    await _declare(log)
    for _ in range(records):
        server.append()
    assert (await _declare(log)).tells_its_loss
    return server, log


async def test_a_log_is_labelled_with_its_first_record_once_it_holds_one() -> None:
    server = _Server()
    log = await _log_on(server)
    assert not (await _declare(log)).tells_its_loss
    server.append()
    assert not (await log.state()).tells_its_loss
    assert (await _declare(log)).tells_its_loss
    assert server.label(CHANGE_LOG_BEGAN_METADATA) == server.held[0][1]
    await _declare(log)
    assert len(server.updates) == 1, "labelled once"


@pytest.mark.parametrize("since", [0, 1, 3, 9])
async def test_a_log_back_empty_is_lost_whatever_it_numbered_since(since: int) -> None:
    """below the last number it had, at it, and past it."""
    server, log = await _running(records=3)
    server.all_restart()
    for _ in range(since):
        server.append()
    assert await log.state() is None


async def test_the_first_record_aging_out_is_no_loss() -> None:
    server, log = await _running()
    del server.held[0]
    assert (await log.state()).first_seq == 2
    server.held.clear()
    assert (await log.state()).last_seq == 3


@pytest.mark.parametrize("since", [0, 9])
async def test_a_declare_begins_a_lost_log_again_under_another_incarnation(since: int) -> None:
    server, log = await _running()
    await log.label_aged_out_through(1)
    was = (await log.state()).incarnation
    server.all_restart()
    for _ in range(since):
        server.append()
    state = await _declare(log)
    assert state.incarnation != was
    assert state.last_seq == since, "what was appended since it came back stays"
    assert state.tells_its_loss is (since > 0)
    assert server.label(CHANGE_LOG_AGED_OUT_THROUGH_METADATA) is None
    assert server.config is not None and server.config.num_replicas == 3
    # and the next loss is told as well
    if not since:
        server.append()
        await _declare(log)
    server.all_restart()
    assert await log.state() is None
    assert (await _declare(log)).incarnation not in {was, state.incarnation}


async def test_two_that_begin_it_at_once_agree_on_its_incarnation() -> None:
    first, log = await _running()
    second = _Server()
    second.config = first.config
    for server in (first, second):
        server.all_restart()
    assert (await _declare(log)).incarnation == (await _declare(await _log_on(second))).incarnation


async def test_a_restore_begins_it_under_the_incarnation_it_was_given() -> None:
    server, log = await _running()
    was = (await log.state()).incarnation
    server.all_restart()
    state = await _declare(log, incarnation="the-restored", restoring=was)
    assert (state.incarnation, state.restoring) == ("the-restored", was)
    assert server.label(CHANGE_LOG_CONTINUES_METADATA) is None


async def test_a_log_first_labelled_late_still_tells() -> None:
    """a log from before there was a label, whose first record is long gone."""
    server, log = await _running()
    assert server.config is not None and server.config.metadata is not None
    del server.config.metadata[CHANGE_LOG_BEGAN_METADATA]
    del server.held[0]
    assert (await _declare(log)).tells_its_loss
    assert (await log.state()) is not None
    server.all_restart()
    server.append()
    assert await log.state() is None


async def test_a_label_nobody_may_write_does_not_stop_the_log() -> None:
    server = _Server()
    log = await _log_on(server)
    await _declare(log)
    server.append()
    server.answers_updates = False
    state = await _declare(log)
    assert state.last_seq == 1 and not state.tells_its_loss


async def test_a_lost_log_that_cannot_be_begun_again_is_an_error() -> None:
    """going on under the old incarnation would say that nothing was lost."""
    server, log = await _running()
    incarnation = server.label(CHANGE_LOG_INCARNATION_METADATA)
    server.all_restart()
    server.answers_updates = False
    with pytest.raises(KvError):
        await _declare(log)
    assert server.label(CHANGE_LOG_INCARNATION_METADATA) == incarnation
    assert await log.state() is None


async def test_a_log_that_is_not_there_has_no_state() -> None:
    assert await (await _log_on(_Server())).state() is None
