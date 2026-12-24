"""Which re-grade is applying to a stored result now: one guard document per result, held in the store.

A claims re-judge or re-grade writes a result's trace and then the result, each write conditional on what it read
(:func:`~threetears.evals.run.lifecycle.rejudge_result`). Two of them on one result can interleave so the second's
trace write lands between the first's two writes, leaving the result's tallies and the trace's grades from different
re-grades. A conditional write on each document cannot stop that, so a re-grade first takes the result's guard: a
document of its own at an id derived from the result's (:func:`regrade_guard_doc_id`), so every process asking for the
same result names the same document, and of two processes taking it at once exactly one write lands.

The guard carries the job lease's shape (:class:`~threetears.evals.schema.job_lease.JobLease`: holder, expiry, epoch)
and is held on the job lease's numbers: renewed every :data:`~threetears.evals.schema.job_lease.JOB_LEASE_RENEWAL_FRACTION`
of :data:`~threetears.evals.schema.job_lease.DEFAULT_JOB_LEASE_S` while the re-grade runs, and free once released or
once its expiry passes in the store's time, so a process that dies holding it frees it within one lease. It is no job
record: no job runs under it and nothing settles it on read; the run layer takes, renews and releases it
(:mod:`threetears.evals.run.guarded_regrade`).

**Kept** (:mod:`threetears.evals.schema.versioning`, core minor 15.30), as a campaign's generation slot is: a build that
refused it would refuse every re-grade of its result, and one that read it as free would apply beside a live holder.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator, model_validator

from threetears.evals.schema.base import CoreDocumentModel
from threetears.evals.schema.job_lease import JobLease
from threetears.evals.schema.models import CoreSchemaVersion
from threetears.evals.schema.versioning import CORE_SCHEMA_VERSION


def regrade_guard_doc_id(result_id: str) -> str:
    """The id of a result's re-grade guard: one per result, so every process applying to it names one document.

    Suffixed rather than the bare result id because the guard shares the result's scope, where an identical id is the
    same row (:func:`~threetears.evals.schema.models.eval_trace_doc_id` is suffixed for the same reason).

    :param result_id: The result's id.
    :return: ``<result_id>:regrade-guard``.
    """
    return f"{result_id}:regrade-guard"


class EvalRegradeGuard(CoreDocumentModel):
    """Which re-grade holds a result, and until when: the document two appliers race to take.

    Created with a create-only write the first time any re-grade applies to the result, and taken again with a
    conditional write once released or once its lease has lapsed in the store's time; renewed and released by its holder
    with a conditional write on what it read. A released guard is left in the store, and the next re-grade reuses it.
    """

    id: str = Field(min_length=1, description="regrade_guard_doc_id(result_id): one guard per result.")
    doc_type: Literal["eval_regrade_guard"] = "eval_regrade_guard"
    schema_version: CoreSchemaVersion = CORE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)

    result_id: str = Field(min_length=1, description="The result whose re-grades the guard admits one at a time.")
    holding: JobLease | None = Field(
        default=None,
        description=(
            "The re-grade holding it: its holder id, minted for this holding alone, and when the guard lapses unless "
            "renewed (in the store's time). None once released. A guard whose expiry has passed is free though this "
            "is set."
        ),
    )
    taken_at: str = Field(
        min_length=1,
        description="When the current or last holding took the guard (ISO-8601, UTC, in the store's time).",
    )

    @field_validator("doc_type")
    @classmethod
    def check_doc_type(cls, v: str) -> str:
        """Reject documents loaded into the wrong model class."""
        if v != "eval_regrade_guard":
            raise ValueError(f"doc_type must be 'eval_regrade_guard', got '{v}'")
        return v

    @model_validator(mode="after")
    def check_guard_id(self) -> EvalRegradeGuard:
        """Refuse a guard stored anywhere but its result's one id.

        :raises ValueError: ``id`` is not ``regrade_guard_doc_id(result_id)``.
        """
        if self.id != regrade_guard_doc_id(self.result_id):
            raise ValueError(f"a re-grade guard's id is {regrade_guard_doc_id(self.result_id)!r}; got {self.id!r}")
        return self


__all__ = ["EvalRegradeGuard", "regrade_guard_doc_id"]
