"""The one failure claims grading raises: recorded per criterion on the cell, never a judge error or an apparatus fault.

Engine-internal: the claims steps raise it, and the judge phase records it.
"""

from __future__ import annotations

from threetears.evals.schema.models import KnownClaimFailureStep, KnownClaimLoss


class ClaimGradingFailed(Exception):
    """Claims grading could not grade a cell's text: a reply was cut short, a reply would not parse after its retries,
    the extraction dropped more items than its ceiling allows, or a truth answer still failed its checks after the
    repair rounds.

    It is no :class:`~threetears.evals.kernel.host.apparatus.ApparatusError` and no judge error: it costs the cell
    only that criterion's readings, so the trial's pass, its rubric readings and every other criterion keep the cell.

    :ivar loss: Why, as the cell's ``claim_failures`` records it: ``cut_short``, ``unreadable`` or
        ``repair_budget_spent`` from the steps that raise it here; or, for the ground step alone, which records it
        and never raises it, ``unresolved_over_ceiling``.
    :ivar step: The claim step that raised it, as the cell's ``claim_failure_steps`` records it: ``extraction`` or
        ``truth``; None where no claim step raised it (the cost cap, a hold, the deadline, the trace's cap, a ground
        or web step's own loss, which never costs the criterion).
    """

    def __init__(self, message: str, *, loss: KnownClaimLoss, step: KnownClaimFailureStep | None = None) -> None:
        """Say what failed, which loss it is, and which claim step raised it.

        :param message: What failed, naming the claims and checks involved.
        :param loss: The loss the cell records for it.
        :param step: The claim step that raised it; None where none did.
        """
        super().__init__(message)
        self.loss: KnownClaimLoss = loss
        self.step: KnownClaimFailureStep | None = step


__all__: list[str] = []
