"""A report that ended with no document, whose sessions the store then refuses: the job says so where a poll reads it.

The sessions are what the paid turns did, kept so a refused or failed report can be read back. When the store refuses
them the job's error is the one place a host learns they are gone; the result fields the error is built from are
``test_report_writer_loop.py``'s.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from packages.evals.tests.doc_writer_support import FakeAnalystClient, scripted_reply
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import TOYHOST_SCOPE, generate, ops_fixture, settled
from threetears.evals.kernel.campaign import EvalAnalysisAttempt
from threetears.evals.schema import StoreConflict
from threetears.evals.schema.turns import TurnText
from threetears.evals.storage import InMemoryDocumentStore


class _SessionRefusingStore(InMemoryDocumentStore):
    """A store holding a document already under every id a report session is written to."""

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Refuse a session as one already stored; write anything else."""
        if document.get("doc_type") == "eval_report_session":
            raise StoreConflict(f"{document['id']} is already stored")
        super().upsert(document, if_match=if_match, create_only=create_only)


async def test_a_job_whose_report_sessions_the_store_refuses_says_they_were_not_stored() -> None:
    fixture = off_loop(ops_fixture, store=_SessionRefusingStore())
    host = fixture.host
    # The draft and its three bounces, none holding a document: the report ends refused, with sessions to keep.
    turns = [scripted_reply(TurnText("no document here")) for _ in range(4)]
    eval_host = dataclasses.replace(
        host.eval_host, clients=lambda _role, _model, *, temperature=None: FakeAnalystClient({"analyst": turns})
    )
    host = dataclasses.replace(host, launch=dataclasses.replace(host.launch, eval_host=eval_host))

    (job,) = (await generate(host, fixture.campaign.id)).jobs
    status = await settled(host, job.job_id)

    assert (status.state, status.status) == ("failed", "refused")
    assert status.detail is not None and status.detail.startswith("the report writer ended refused: ")
    assert "; its sessions were not stored (ConflictError: eval_report_session " in status.detail
    assert "its sessions are stored under" not in status.detail, "a refused write is not offered to be read back"
    attempt, _ = off_loop(
        host.eval_host.storage.load_job_record, EvalAnalysisAttempt, job.job_id.rsplit(":", 1)[1], TOYHOST_SCOPE
    )
    assert attempt is not None and attempt.outcome == "refused"
    assert attempt.error == status.detail, "the attempt records what the poll says"
    assert attempt.calls == 4, "the paid turns stay counted"
    assert status.refusals == attempt.refusals != [], "and why the report was refused is served beside it"
