"""The one way an existing campaign is changed: read, changed and written back only if nothing wrote it since.

A campaign document has several writers (a launch adding runs, an operator recording a decision, a run delete
detaching the run), and they may be in different processes sharing one store. :func:`rewrite_campaign` is the
read-modify-write all of them go through, so none can overwrite a change it never read:

- **Between processes**, the save is conditional on the etag the campaign was read with. A save that finds the campaign
  changed is refused by the store; the campaign is read again and the change applied to what is there now, up to
  :data:`CAMPAIGN_WRITE_ATTEMPTS` times, and then refused as a
  :class:`~threetears.evals.kernel.errors.ConflictError` naming the campaign. Nothing is ever lost in silence.
- **Within a process**, a lock is held for the whole read-modify-write. It is not what makes the write safe; it keeps
  one process's own writers from costing each other a retry.

It lives in the kernel because the writers live in two packages that may not import each other: the campaign family and
the decisions recorded on a campaign (:mod:`threetears.evals.analysis.campaigns`,
:mod:`threetears.evals.analysis.service`), and the archive and the run-delete cascade
(:mod:`threetears.evals.run.curation`). The kernel is the only package both rows of the dependency matrix admit.

``tests/test_campaign_write_serialization.py`` derives the callers of ``save_campaign`` from the code and refuses any
but this one and the create, which writes a campaign no other writer can have read.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, NamedTuple, Protocol

from threetears.evals.kernel.errors import ConflictError, NotFoundError
from threetears.evals.kernel.remedies import FIND_CAMPAIGN, REREAD_AND_RETRY
from threetears.evals.schema.logs import get_logger

if TYPE_CHECKING:
    from threetears.evals.kernel.campaign import EvalCampaign

log = get_logger(__name__)

#: How many times a campaign is read and changed before :func:`rewrite_campaign` gives up. An attempt is lost only when
#: another process's write landed inside it, so two processes each launching a sweep into one campaign can cost one of
#: them several in a row, and giving up there leaves a launched run outside its campaign: more than the three a run
#: document gets, whose writers are few. Each attempt costs one small read and the change's own reads.
CAMPAIGN_WRITE_ATTEMPTS = 8

# Re-entrant, so a writer that calls another writer while holding it does not deadlock on itself.
_CAMPAIGN_WRITES = threading.RLock()


class CampaignRewriteStore(Protocol):
    """The conditional read-modify-write of one campaign: what :func:`rewrite_campaign` is made through."""

    def load_campaign_with_etag(self, campaign_id: str, scope_id: str, /) -> tuple[EvalCampaign | None, str | None]:
        """Load one campaign plus the token a conditional write of it must present, or ``(None, None)``."""
        ...

    def save_campaign(self, campaign: EvalCampaign, /, *, if_match: str | None = None) -> None:
        """Write a campaign; with ``if_match``, only if nothing wrote it since. Raises ``ConflictError`` when something
        did, and ``StorageError`` on any other failure, rather than returning a flag."""
        ...


class CampaignRewrite(NamedTuple):
    """A campaign as a write found it and as it left it: one object, in both, when the change wrote nothing."""

    before: EvalCampaign
    after: EvalCampaign


def rewrite_campaign(
    storage: CampaignRewriteStore,
    campaign_id: str,
    scope_id: str,
    change: Callable[[EvalCampaign], EvalCampaign | None],
) -> CampaignRewrite:
    """Read a campaign, apply ``change`` and write it back, reading and applying again when another writer got there first.

    **``change`` may run more than once**, each time on the campaign as it then stands, so it makes every check the
    write depends on and does nothing that must happen once. A time it stamps is the attempt's own, and only the attempt
    that lands is stored, so a stored time is the write's. A log line or a call out belongs after this returns.

    What ``change`` raises is its answer about the campaign it was given and is raised as it is, a
    :class:`~threetears.evals.kernel.errors.ConflictError` included: only a refused save is tried again.

    :param storage: Where the campaign lives.
    :param campaign_id: The campaign.
    :param scope_id: The scope it lives in.
    :param change: Given the campaign as stored, the campaign to store, or None to write nothing.
    :return: The campaign as the attempt that settled it read it, and as it wrote it.
    :raises NotFoundError: No campaign with that id in the scope, including one deleted between two attempts.
    :raises ConflictError: Another writer changed the campaign within every attempt; nothing was written.
    :raises StorageError: The read or the write failed.
    """
    with _CAMPAIGN_WRITES:
        for attempt in range(1, CAMPAIGN_WRITE_ATTEMPTS + 1):
            before, etag = storage.load_campaign_with_etag(campaign_id, scope_id)
            if before is None:
                raise NotFoundError("campaign", campaign_id, remedy=FIND_CAMPAIGN)
            after = change(before)
            if after is None:
                return CampaignRewrite(before, before)
            try:
                storage.save_campaign(after, if_match=etag)
            except ConflictError as lost:
                if attempt == CAMPAIGN_WRITE_ATTEMPTS:
                    raise ConflictError(
                        f"campaign '{campaign_id}' was changed by another writer within each of {attempt} attempts to "
                        "write it, so nothing was written",
                        remedy=REREAD_AND_RETRY,
                    ) from lost
                log.info(
                    "eval.rewrite_campaign campaign=%s scope=%s changed since it was read (attempt %d/%d); reading it "
                    "again",
                    campaign_id,
                    scope_id,
                    attempt,
                    CAMPAIGN_WRITE_ATTEMPTS,
                )
                continue
            return CampaignRewrite(before, after)
    raise AssertionError("unreachable: the last attempt returns or raises")


__all__ = [
    "CAMPAIGN_WRITE_ATTEMPTS",
    "CampaignRewrite",
    "CampaignRewriteStore",
    "rewrite_campaign",
]
