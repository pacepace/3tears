"""falling behind on a table logs what the judgement saw, so it names its own cause.

A hub on cobalt dev judged its own ``namespaces`` table missed every few seconds with nothing in the log to say
whether an advance went unheard, arrived out of order, or was its own write left unaccounted. A catch-up that
stops short is logged at error with the epoch it could not apply, the generation read and the mark.

A record the log dropped for good (the walk's ``record_dropped``) is said as gone for good: its behind reason has its
own words, and no reason the walk answers says a dropped record ends on its own (owner's ruling 2026-12-04).
"""

from __future__ import annotations

import logging

import pytest

from threetears.core.collections.epoch_change import RECORD_DROPPED, EpochChange, EpochWalk
from threetears.core.collections.generation import GenerationMarks, GenerationVerdict
from threetears.core.collections.registry import BEHIND_REASONS, CollectionRegistry


def _settle(marks: GenerationMarks, table: str, token: str | None) -> GenerationVerdict:
    """judge ``token`` and take it as the mark unless current: a catch-up whose epochs all applied."""
    verdict = marks.judge(table, token)
    if verdict is not GenerationVerdict.CURRENT:
        marks.adopt_generation(table, token)
    return verdict


def test_an_advance_heard_past_a_gap_waits_as_pending() -> None:
    marks = GenerationMarks()
    marks.follow("namespaces")
    _settle(marks, "namespaces", "inc:1")
    marks.hear("namespaces", "inc:3", 1)
    assert marks.pending("namespaces") == ("inc:3 (1/1)",)
    assert marks.pending("not_followed") == ()
    assert not marks.heard_in_full("namespaces", "inc:2")
    assert marks.heard_in_full("namespaces", "inc:3")


async def test_falling_behind_logs_the_epoch_the_generation_read_and_the_mark(
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = CollectionRegistry()
    registry.follow_generation("namespaces")
    await registry.catch_up_generation("namespaces", "inc:1", changes=None)
    registry.generation_marks.hear("namespaces", "inc:3", 1)

    with caplog.at_level(logging.INFO):
        verdict = await registry.catch_up_generation("namespaces", "inc:3", changes=None)

    assert verdict is GenerationVerdict.MISSED
    assert registry.behind_on("namespaces")
    (seen,) = [
        r.__dict__.get("extra_data", {}) for r in caplog.records if r.getMessage().startswith("behind on a table")
    ]
    assert seen == {
        "table": "namespaces",
        "reason": "record_missing",
        "epoch": "inc:2",
        "read": "inc:3",
        "recorded": "inc:1",
    }


async def test_the_writers_own_advance_is_never_judged_behind() -> None:
    registry = CollectionRegistry()
    registry.follow_generation("namespaces")
    await registry.catch_up_generation("namespaces", "inc:1", changes=None)
    registry.account_generation("namespaces", "inc:2")
    assert await registry.catch_up_generation("namespaces", "inc:2", changes=None) is GenerationVerdict.CURRENT
    assert not registry.behind_on("namespaces")


class _DroppedLog:
    """an epoch log whose walk of ``namespaces`` stops short of the generation read under the mark's own incarnation,
    its front not past the mark: the record at ``inc:3`` is gone for good (the walk's ``record_dropped``)."""

    def __init__(self) -> None:
        self.walks = 0

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        self.walks += 1
        return EpochWalk(changes=(), complete=False, first_missing="inc:2", reason=RECORD_DROPPED)


async def test_a_record_dropped_for_good_is_said_gone_for_good_never_that_it_ends_on_its_own(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Flips if a follower whose walk meets a record the log dropped for good falls behind under any reason but
    ``record_dropped``, or says it in words that are not that reason's own (the fallback "see the counter"), or if any
    reason's words say a dropped record ends on its own once it can be read: nothing brings a dropped record back."""
    registry = CollectionRegistry()
    registry.follow_generation("namespaces")
    await registry.catch_up_generation("namespaces", "inc:1", changes=None)
    log = _DroppedLog()

    with caplog.at_level(logging.ERROR):
        verdict = await registry.catch_up_generation("namespaces", "inc:3", changes=log)

    assert verdict is GenerationVerdict.MISSED
    assert registry.behind_reason("namespaces") == RECORD_DROPPED
    (said,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("behind on a table")]
    assert f"{RECORD_DROPPED}: {BEHIND_REASONS[RECORD_DROPPED]}" in said
    assert not any("once the record can be read" in words for words in BEHIND_REASONS.values())
