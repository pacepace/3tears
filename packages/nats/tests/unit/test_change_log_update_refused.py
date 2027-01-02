"""an in-place update of the change log's stream that the server refused fails loudly, naming the grant to add.

The log's owner opens a log declared with its anchor to every key, and raises its bound and turns rollups on, each by
``js.update_stream`` (``$JS.API.STREAM.UPDATE.<stream>``). A principal may hold ``STREAM.CREATE`` and lack
``STREAM.UPDATE``. A permissions violation answers the refused request with nothing, so the update ends at its deadline
as on an unreachable broker; the violation itself reaches only the connection's error callback, which records its
subject (``NatsClient.publish_refused_since``). Where it names this stream's update, the log raises
``ChangeLogUpdateRefusedError``, whose message says the owner lacks stream update on the change-log stream, what to
grant, and the state the log is left in. A deadline with no such violation stays an ordinary ``KvError``.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from nats.errors import Error as NatsError
from nats.errors import TimeoutError as NatsTimeoutError
from nats.js.api import StreamConfig

from threetears.nats import ChangeLogUpdateRefusedError, KvError, NatsClient

_NAMESPACE = "3tears"
_LOG = "epoch-changes"
_BUCKET = f"{_NAMESPACE}-{_LOG}"
_STREAM = f"KV_{_BUCKET}"
_ANCHOR_KEY = "_all.threetears_log_anchor.e"


def _violation(subject: str) -> Exception:
    """the error nats-py hands ``error_cb`` for a refused publish: its parser lowercases the server's text."""
    return NatsError(f'nats: Permissions Violation for Publish to "{subject}"'.lower())


class _UpdateUnanswered:
    """a JetStream context holding one live log, whose stream update is never answered: when ``refuse`` is set the
    server says so on the connection's error callback first, as a permissions violation does."""

    def __init__(self, *, subjects: list[str], max_bytes: int) -> None:
        self.on_error: Callable[[Exception], Awaitable[None]] | None = None
        self.refuse = True
        self.updates: list[StreamConfig] = []
        self._config = StreamConfig(
            name=_STREAM, subjects=subjects, max_bytes=max_bytes, allow_rollup_hdrs=False, metadata={}
        )

    async def request(self, subject: str, payload: bytes, **_options: Any) -> Any:
        """the connection's request, as the log's state is read: the server's own answer to one ``STREAM.INFO``."""
        assert (subject, payload) == (f"$JS.API.STREAM.INFO.{_STREAM}", b"")
        state = {"messages": 1, "bytes": 100, "first_seq": 1, "last_seq": 1, "consumer_count": 0, "first_ts": "t1"}
        answer = {"config": self._config.as_dict(), "state": state, "created": "2026-01-01T00:00:00Z"}
        return SimpleNamespace(data=json.dumps(answer).encode(), headers=None)

    async def get_last_msg(self, stream: str, subject: str, *, direct: bool = False) -> Any:
        del direct
        return SimpleNamespace(subject=subject, seq=1, data=b"anchor")

    async def update_stream(self, config: StreamConfig) -> Any:
        self.updates.append(config)
        if self.refuse and self.on_error is not None:
            await self.on_error(_violation(f"$JS.API.STREAM.UPDATE.{_STREAM}"))
        raise NatsTimeoutError


async def _client_over(js: Any) -> tuple[NatsClient, Callable[[Exception], Awaitable[None]]]:
    """a client connected over a stand-in connection whose JetStream context is ``js``, and its ``error_cb``."""
    captured: dict[str, Any] = {}
    raw = MagicMock()
    raw.jetstream.return_value = js
    raw.request = js.request

    async def _fake_establish(servers: list[str], options: dict[str, Any], nats_url: str) -> Any:
        del servers, nats_url
        captured["options"] = options
        return raw

    client = await NatsClient.connect(
        establish_connection=_fake_establish,
        nats_url="nats://localhost:4222",
        nats_subject_namespace=_NAMESPACE,
        client_name="hub-x",
        verify_jetstream=False,
    )
    error_cb: Callable[[Exception], Awaitable[None]] = captured["options"]["error_cb"]
    return client, error_cb


async def test_a_refused_bound_raise_names_the_grant_and_the_log_s_state() -> None:
    """Flips if the owner's refused ``raise_bound`` fails as a bare deadline: the keeper then logs a timeout every
    lease claim and nobody learns its grant lacks ``STREAM.UPDATE`` on the change-log stream."""
    js = _UpdateUnanswered(subjects=[f"$KV.{_BUCKET}.>"], max_bytes=1024)
    client, js.on_error = await _client_over(js)

    with pytest.raises(ChangeLogUpdateRefusedError) as refused:
        await client.change_log(_LOG).raise_bound(4096, rollups=True)
    message = str(refused.value)
    assert f"$JS.API.STREAM.UPDATE.{_STREAM}" in message, message
    assert "lacks stream update on the change-log stream" in message, message
    assert "keeps its bound and takes no rollups" in message, message
    assert (refused.value.bucket, refused.value.stream) == (_BUCKET, _STREAM)
    assert isinstance(refused.value, KvError), "still a KvError for a caller that tells nothing apart"


async def test_a_refused_opening_says_the_log_holds_its_anchor_closed_to_writers() -> None:
    """Flips if a declaration whose opening the server refused fails without saying the log holds its anchor, is
    closed to every writer, and opens at the keeper's next pass."""
    js = _UpdateUnanswered(subjects=[f"$KV.{_BUCKET}.{_ANCHOR_KEY}"], max_bytes=4096)
    client, js.on_error = await _client_over(js)

    with pytest.raises(ChangeLogUpdateRefusedError) as refused:
        await client.change_log(_LOG).declare(
            max_age=timedelta(minutes=1),
            max_bytes=4096,
            replicas=None,
            anchor=(_ANCHOR_KEY, b"anchor"),
        )
    message = str(refused.value)
    assert f"$JS.API.STREAM.UPDATE.{_STREAM}" in message, message
    assert "holds its anchor and stays closed to every writer" in message, message
    assert "next pass declares the log again and retries the opening" in message, message
    assert [config.subjects for config in js.updates] == [[f"$KV.{_BUCKET}.>"]], "the one update was the opening"


async def test_an_update_that_only_timed_out_is_an_ordinary_failure() -> None:
    """Flips if a deadline with no violation heard (a broker outage) is blamed on the grant."""
    js = _UpdateUnanswered(subjects=[f"$KV.{_BUCKET}.>"], max_bytes=1024)
    js.refuse = False
    client, js.on_error = await _client_over(js)

    with pytest.raises(KvError) as failed:
        await client.change_log(_LOG).raise_bound(4096, rollups=True)
    assert not isinstance(failed.value, ChangeLogUpdateRefusedError)
    assert "keeps its bound and takes no rollups" in str(failed.value)


async def test_a_log_whose_stream_covers_only_its_anchor_is_not_open_to_writers() -> None:
    """Flips if ``state`` says a log is open to writers while its stream takes only the anchor's subject (a write
    waiting for the restore would then append, and be refused), or says a log opened to every key is still closed."""
    anchored = _UpdateUnanswered(subjects=[f"$KV.{_BUCKET}.{_ANCHOR_KEY}"], max_bytes=4096)
    client, anchored.on_error = await _client_over(anchored)
    state = await client.change_log(_LOG).state()
    assert state is not None and not state.open_to_writers, state

    opened = _UpdateUnanswered(subjects=[f"$KV.{_BUCKET}.>"], max_bytes=4096)
    client, opened.on_error = await _client_over(opened)
    state = await client.change_log(_LOG).state()
    assert state is not None and state.open_to_writers, state
