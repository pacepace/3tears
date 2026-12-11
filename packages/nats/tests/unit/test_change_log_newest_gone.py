"""``NatsChangeLog.newest_gone``: the newest sequence the log no longer holds, read back from its head by sequence (the
owner's ruling 2026-12-11 19:58Z, plan 2 T7b): one message get a sequence, from the head down, stopping at the first
the stream answers it does not hold; never past the lower bound."""

from __future__ import annotations

from typing import Any

import pytest
from nats.js.errors import NotFoundError

from threetears.nats import NatsChangeLog


# parity-exempt: a stream whose message get by sequence answers the held sequences and refuses the rest, as nats-py does
class _Stream:
    """a JetStream context holding ``held`` sequences of one key; every get by sequence recorded."""

    def __init__(self, held: set[int]) -> None:
        self.held = held
        self.asked: list[int] = []

    def jetstream_context(self) -> _Stream:
        return self

    async def get_msg(self, stream: str, *, seq: int, **_kwargs: object) -> Any:
        self.asked.append(seq)
        if seq not in self.held:
            raise NotFoundError
        return type("_Msg", (), {"seq": seq, "subject": "$KV.epoch_changes.t", "data": b"{}", "headers": None})()


def _log(stream: _Stream, monkeypatch: pytest.MonkeyPatch) -> NatsChangeLog:
    change_log = NatsChangeLog(stream, "epoch_changes", "ns_epoch_changes")  # type: ignore[arg-type]

    async def present() -> object:
        return object()

    # a missing message is told from a missing stream by asking for the stream: here it is there
    monkeypatch.setattr(change_log, "state", present)
    return change_log


async def test_it_reads_back_from_the_head_one_sequence_at_a_time_to_the_newest_it_no_longer_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if it answers other than the newest sequence the stream no longer holds, reads any sequence below it, or
    reads more than the held ones above it plus one."""
    stream = _Stream({1, 2, 3, 7, 8, 9})
    assert await _log(stream, monkeypatch).newest_gone(1, 9) == (6, 4)
    assert stream.asked == [9, 8, 7, 6]


async def test_it_answers_none_where_the_stream_holds_every_sequence_down_to_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if it reads below its lower bound, or answers a sequence where every one from the bound to the head is
    held."""
    stream = _Stream({1, 2, 3, 7, 8, 9})
    assert await _log(stream, monkeypatch).newest_gone(7, 9) == (None, 3)
    assert stream.asked == [9, 8, 7]
