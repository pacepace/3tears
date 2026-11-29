"""Where an L3 rail request's time goes on the caller's side (``request_timing``): its encode, its wait for the thread
that encodes it, and its round trip, noted into every timing open while the proxy builds and sends it.

The broker's own parts are inside the round trip and are the broker's to log; these are the caller's.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from threetears.nats import Subject
from threetears.nats.errors import RequestTimeoutError

from threetears.core.backends import nats_proxy
from threetears.core.backends.arrow_copy import COPY_ARROW_FIELD, copy_rows_arrow
from threetears.core.backends.nats_proxy import NatsProxyL3Backend
from threetears.core.backends.request_timing import timing_requests
from threetears.core.exceptions import DataLayerUnavailableError

_TX_ID = "019d9a00-0000-7000-8000-000000000000"

#: how long the stand-in broker takes to answer each request
_ANSWER_S = 0.03

#: how long a build or a held thread is made to take
_SLOW_S = 0.05

_COLUMNS = ["k", "n"]
_RECORDS = [(f"k{n}", n) for n in range(50)]


class _Hub:
    """a broker that answers each request after :data:`_ANSWER_S`, ``tx.begin`` announcing Arrow copies."""

    def __init__(self, *, failing: str | None = None) -> None:
        self.subjects: list[str] = []
        self._failing = failing

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta | None = None) -> bytes:
        del payload, timeout
        self.subjects.append(subject.path)
        await asyncio.sleep(_ANSWER_S)
        if self._failing is not None and subject.path.endswith(self._failing):
            raise RequestTimeoutError("no reply within the bound")
        begin = {"success": True, "tx_id": _TX_ID, COPY_ARROW_FIELD: True}
        reply = begin if subject.path.endswith("tx.begin") else {"success": True, "row_count": len(_RECORDS)}
        return json.dumps(reply).encode("utf-8")

    def proxy(self) -> NatsProxyL3Backend:
        nats = MagicMock()
        nats.request_raw = self.request_raw
        nats.max_payload = 64 * 1024 * 1024
        return NatsProxyL3Backend(
            nats_client=nats, namespace_prefix="test", agent_id="agent-1", identity_token=lambda: "token"
        )


async def _copy(hub: _Hub) -> None:
    async with hub.proxy().acquire() as conn, conn.transaction():
        await conn.copy_records_to_table("rows", records=_RECORDS, columns=_COLUMNS)


async def test_each_request_sent_is_timed_sent_to_answered_and_the_parts_sum_within_the_block() -> None:
    hub = _Hub()
    began = time.perf_counter()
    with timing_requests() as timings:
        await _copy(hub)
    elapsed = time.perf_counter() - began

    assert timings.round_trips == len(hub.subjects) == 3, "begin, the copy, the commit"
    assert timings.round_trip_s >= 3 * _ANSWER_S
    assert timings.encode_s > 0, "the copy's rows laid out and its request encoded"
    assert timings.encode_wait_s >= 0
    assert timings.encode_s + timings.encode_wait_s + timings.round_trip_s <= elapsed


async def test_a_slow_build_is_encode_time(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(columns: Any, records: Any, **kwargs: Any) -> Any:
        time.sleep(_SLOW_S)
        return copy_rows_arrow(columns, records, **kwargs)

    monkeypatch.setattr(nats_proxy, "copy_rows_arrow", slow)
    with timing_requests() as timings:
        await _copy(_Hub())

    assert timings.encode_s >= _SLOW_S
    assert timings.round_trip_s < 3 * _ANSWER_S + _SLOW_S, "the build is not inside any round trip"


async def test_a_build_waiting_for_the_busy_copy_thread_is_encode_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    real = copy_rows_arrow
    builds = 0

    def slow_first(*args: Any, **kwargs: Any) -> Any:
        nonlocal builds
        builds += 1
        if builds == 1:
            time.sleep(_SLOW_S)
        return real(*args, **kwargs)

    monkeypatch.setattr(nats_proxy, "copy_rows_arrow", slow_first)
    hub = _Hub()
    # the one copy build thread held by another copy's slow build, handed before this copy's (started outside the
    # timing, so its own requests are not counted)
    held = asyncio.ensure_future(_copy(hub))
    await asyncio.sleep(_SLOW_S / 10)
    async with hub.proxy().acquire() as conn, conn.transaction():
        with timing_requests() as timings:
            await conn.copy_records_to_table("rows", records=_RECORDS, columns=_COLUMNS)
    await held

    assert timings.encode_wait_s >= _SLOW_S * 0.9
    assert timings.round_trips == 1


async def test_a_request_that_failed_is_timed_too() -> None:
    hub = _Hub(failing="tx.copy")
    with timing_requests() as timings, pytest.raises(DataLayerUnavailableError):
        await _copy(hub)

    copies = sum(1 for subject in hub.subjects if subject.endswith("tx.copy"))
    assert copies >= 1
    assert timings.round_trips == len(hub.subjects), "every attempt, the failed one and the rollback included"
    assert timings.round_trip_s >= len(hub.subjects) * _ANSWER_S


async def test_a_timing_inside_another_adds_to_both_and_none_open_keeps_nothing() -> None:
    hub = _Hub()
    await _copy(hub)  # nothing open: nothing kept, nothing raised
    with timing_requests() as outer:
        async with hub.proxy().acquire() as conn, conn.transaction():
            with timing_requests() as inner:
                await conn.copy_records_to_table("rows", records=_RECORDS, columns=_COLUMNS)

    assert inner.round_trips == 1
    assert outer.round_trips == 3
    assert outer.round_trip_s >= inner.round_trip_s
    assert outer.encode_s >= inner.encode_s > 0
