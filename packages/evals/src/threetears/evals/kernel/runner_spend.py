"""What a runner's own model calls leave behind that its return value does not say: what they spent, and a replay miss.

A runner an eval calls may call a model itself (``await model.text(...)``) and return a plain value, reporting nothing
of what that cost. So every runner call is made inside :func:`cell_spend`, a ledger for that one call, and a client
that reports its completions (the shipped :class:`~threetears.evals.providers.Model` does) adds each one while it is
open (:func:`note_spend`); :func:`spent` folds the ledger's rows into the call's telemetry, as the ``candidate``
role's usage, unpriced where a completion was. Outside a runner call, :func:`note_spend` keeps nothing.

**A replay miss is the rig's, even when the runner catches it.** A recording that cannot serve a call raises a
:class:`~threetears.evals.kernel.host.ReplayMiss` at the runner's ``await``, and a runner catching every exception would
turn it into an answer of its own, scored as if the model had given it. So a recorder raises inside
:func:`noting_misses`, which notes the miss, and :func:`cell_spend` raises it again once the runner is done, whatever the runner made of it: the
engine records the cell ``apparatus_failed`` and fails the run, as it does for a tool recording's miss. Only a miss is
noted; any other error the runner catches is the runner's to answer.

The ledger and the misses are held in one context variable, so the cells of one run, each its own task, never share
them, and a synchronous runner run in a worker thread (which copies the context) writes to its own cell's.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import NamedTuple

from threetears.evals.kernel.candidate_kind import CandidateTelemetry
from threetears.evals.kernel.host.apparatus import ReplayMiss
from threetears.evals.kernel.usage_capture import RoleUsageLedger
from threetears.evals.schema.completion import CompletionResult


class _RunnerCall(NamedTuple):
    """What one runner call in progress has left behind so far: its spend, and the replay misses it has met."""

    ledger: RoleUsageLedger
    misses: list[ReplayMiss]


#: The runner call in progress in this context, or ``None`` outside one.
_SPEND: ContextVar[_RunnerCall | None] = ContextVar("threetears_evals_runner_spend", default=None)


@contextmanager
def cell_spend() -> Iterator[RoleUsageLedger]:
    """A ledger for one runner call: every completion :func:`note_spend` is handed while it is open is added to it.

    :yield: The ledger, the ``candidate`` role's, whose rows are the call's spend.
    :raises ReplayMiss: The first miss :func:`noting_misses` saw while it was open, once the call ends, whether the
        runner returned or raised an error of its own.
    """
    call = _RunnerCall(RoleUsageLedger(role="candidate"), [])
    token = _SPEND.set(call)
    try:
        yield call.ledger
    except Exception:
        if call.misses:
            raise call.misses[0]  # what the runner raised instead is what it made of the miss
        raise
    else:
        if call.misses:
            raise call.misses[0]
    finally:
        _SPEND.reset(token)


@contextmanager
def noting_misses() -> Iterator[None]:
    """What a recorder serves a call inside: a replay miss raised from it is remembered by the runner call in progress.

    The miss is raised on unchanged. Outside a runner call, nothing is kept.

    :yield: Nothing.
    :raises ReplayMiss: The miss the block raised.
    """
    try:
        yield
    except ReplayMiss as miss:
        call = _SPEND.get()
        if call is not None:
            call.misses.append(miss)
        raise


def note_spend(completion: CompletionResult) -> None:
    """Add one completion to the ledger of the runner call in progress; outside a runner call, nothing is kept.

    :param completion: What the call returned: its model, tokens and cost, unpriced when ``cost_usd`` is ``None``.
    """
    call = _SPEND.get()
    if call is not None:
        call.ledger.add_llm_result(completion)


def spent(ledger: RoleUsageLedger, telemetry: CandidateTelemetry) -> CandidateTelemetry:
    """``telemetry`` with ``ledger``'s rows added: what the runner's model calls cost beside what it reported.

    :param ledger: The runner call's ledger (:func:`cell_spend`).
    :param telemetry: What the runner's return reported (an ``Answer``'s usage, or none).
    :return: The telemetry carrying both; ``telemetry`` itself when no completion was noted.
    """
    rows = ledger.rows()
    if not rows:
        return telemetry
    return telemetry.model_copy(update={"usage": [*telemetry.usage, *rows]})


__all__ = ["cell_spend", "note_spend", "noting_misses", "spent"]
