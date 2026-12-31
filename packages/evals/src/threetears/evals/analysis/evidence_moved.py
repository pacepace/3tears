"""Whether a campaign's evidence has moved since its report was written, and the one line a page says it in.

A report reads the evidence frozen when it was written. Two things move it after that, and both are read here, once,
for every surface that asks: the campaign's listing (``ops/analysis.py``, its line's ``why_regenerate``) and the
analyst's page the campaign is served (:func:`~threetears.evals.analysis.service.campaign_report`), which opens with
:attr:`EvidenceMoved.line` so a headline over evidence that has since moved never reads as the campaign's current
takeaway (``information-architecture.md`` §3.4, T2; owner 2026-12-10).

- **Other runs.** The runs the campaign held then are the ones the report read (its ``observation_refs``: those that
  resolved, not archived) and the ones its frozen bundle names as not resolving or archived, so a run id that no
  longer resolves never reads as a move. A run held now and not then *joined*; one held then and not now *left*.
  Curating a run in or out (archiving it) is not a change of what the campaign holds, and does not read as one.
- **A run finished since.** A report written over a run that did not finish
  (:func:`~threetears.evals.analysis.completeness.bundle_stopped_short`) reads stale once every such run has
  completed, been archived or left the campaign: what it froze is no longer the campaign's evidence. Read off the
  store, one batch read of those runs, and only for a report written over one. A run the campaign still names that
  the store no longer holds is not read as finished: nothing says it did.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

from threetears.evals.analysis.completeness import bundle_stopped_short

if TYPE_CHECKING:
    # Named for the checker alone, as the report service names them: neither is read at run time here.
    from threetears.evals.analysis.campaign_bundle import CampaignBundle
    from threetears.evals.kernel.campaign import EvalCampaign
    from threetears.evals.kernel.storage import EvalStorage

#: What the module exports: the check the served page makes over the bundle it holds (:func:`evidence_moved`), and its two
#: halves, which the campaign listing makes apart: what a report read (:func:`runs_read`), kept with its analysis, and
#: what moved since (:func:`moved_since`). What they return, :class:`EvidenceMoved`, is reached through them alone.
__all__ = ["evidence_moved", "moved_since", "runs_read"]

#: What the page's line asks of its reader once it has said what moved.
_REGENERATE = "regenerate the report to read the campaign as it stands."


def _runs(count: int) -> str:
    return f"{count} run" if count == 1 else f"{count} runs"


@dataclass(frozen=True, slots=True)
class EvidenceMoved:
    """What moved in a campaign's evidence since its report was written.

    :ivar joined: Runs the campaign holds now that it did not hold then.
    :ivar left: Runs it held then that it holds no longer.
    :ivar finished_since: Whether the report was written over a run that did not finish, and every such run has since
        completed, been archived or left the campaign. False for a report written over finished runs.
    :ivar finished: Of the runs the report read unfinished, how many the campaign still holds and have since completed.
    :ivar archived: Of the runs the report read unfinished, how many the campaign still holds and are now archived.
    """

    joined: int
    left: int
    finished_since: bool
    finished: int
    archived: int

    @property
    def runs_moved(self) -> bool:
        """Whether the campaign holds other runs than the report was written over."""
        return bool(self.joined or self.left)

    @property
    def moved(self) -> bool:
        """Whether the report no longer reads the campaign's evidence: other runs, or a run finished since."""
        return self.runs_moved or self.finished_since

    @property
    def line(self) -> str:
        """The page's one line saying what moved and what to do, every count from the data; empty where nothing did.

        ``Written before 2 of its runs finished; regenerate the report to read the campaign as it stands.``
        """
        if not self.moved:
            return ""
        said = []
        if self.finished_since and self.finished:
            said.append(f"{self.finished} of its runs finished")
        if self.finished_since and self.archived:
            said.append(f"{_runs(self.archived)} it read unfinished {'was' if self.archived == 1 else 'were'} archived")
        if self.joined:
            said.append(f"{self.joined} more {'run' if self.joined == 1 else 'runs'} joined the campaign")
        if self.left:
            said.append(f"{_runs(self.left)} left {'it' if self.joined else 'the campaign'}")
        # Never empty: a report finished since counts each run it read unfinished as finished or archived, or, where the
        # campaign holds it no longer, among ``left`` (the runs held then name every one of them).
        moved = said[0] if len(said) == 1 else f"{', '.join(said[:-1])} and {said[-1]}"
        return f"Written before {moved}; {_REGENERATE}"


class ReportRuns(NamedTuple):
    """The runs a report was written over, as :func:`moved_since` compares them with what its campaign holds now.

    :ivar held: Every run the campaign held then: those the report read, and those that did not resolve or were
        archived.
    :ivar unfinished: Of those, the ones that had not finished.
    :ivar stopped: Whether a run that did not finish left the report without a verdict
        (:func:`~threetears.evals.analysis.completeness.bundle_stopped_short`).
    """

    held: Collection[str]
    unfinished: Collection[str]
    stopped: bool


def runs_read(observation_refs: Collection[str], frozen: CampaignBundle) -> ReportRuns:
    """The runs a report was written over, read off what was frozen with it.

    :param observation_refs: The runs the report read (``EvalAnalysis.observation_refs``).
    :param frozen: The campaign bundle the report was written over.
    :return: The runs.
    """
    unfinished = {run_id for aspect in frozen.aspects for run_id in aspect.incomplete_runs}
    # A run the report read unfinished was one the campaign held then, whether or not the report's refs name it.
    held = set(observation_refs) | unfinished
    for aspect in frozen.aspects:
        held |= {*aspect.unresolved_run_ids, *aspect.archived_run_ids}
    stopped = any(bundle_stopped_short(aspect) is not None for aspect in frozen.aspects)
    return ReportRuns(held=held, unfinished=unfinished, stopped=stopped)


def evidence_moved(
    storage: EvalStorage, observation_refs: Collection[str], campaign: EvalCampaign, frozen: CampaignBundle
) -> EvidenceMoved:
    """What moved in ``campaign``'s evidence since a report read ``frozen`` (the module docstring's two checks). Blocking
    where the report was written over a run that did not finish: those runs are read in one batch.

    :param storage: Where the campaign's runs are read.
    :param observation_refs: The runs the report read (``EvalAnalysis.observation_refs``).
    :param campaign: The campaign as it stands now.
    :param frozen: The campaign bundle the report was written over.
    :return: What moved; :attr:`EvidenceMoved.moved` is False where nothing did.
    """
    return moved_since(storage, campaign, runs_read(observation_refs, frozen))


def moved_since(storage: EvalStorage, campaign: EvalCampaign, read: ReportRuns) -> EvidenceMoved:
    """:func:`evidence_moved` over the runs a report read, for a caller that holds them and not the bundle. Blocking
    where one of them stopped the report.

    :param storage: Where the campaign's runs are read.
    :param campaign: The campaign as it stands now.
    :param read: The runs the report was written over (:func:`runs_read`).
    :return: What moved.
    """
    held_then = set(read.held)
    held_now = set(campaign.run_ids)
    finished = archived = 0
    finished_since = False
    if read.stopped:
        still_held = sorted(set(read.unfinished) & held_now)
        runs = storage.load_eval_runs(still_held, campaign.scope_id) if still_held else []
        # The batch read skips an id the store no longer holds; such a run is not read as finished, since nothing
        # says it did, so the line claims nothing of it.
        missing = set(still_held) - {run.id for run in runs}
        finished_since = not missing and not any(run.status != "completed" and not run.archived for run in runs)
        archived = sum(1 for run in runs if run.archived)
        finished = sum(1 for run in runs if run.status == "completed" and not run.archived)
    return EvidenceMoved(
        joined=len(held_now - held_then),
        left=len(held_then - held_now),
        finished_since=finished_since,
        finished=finished,
        archived=archived,
    )
