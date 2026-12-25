"""The label queue's actions: the items a person should label next, and the person's label of one.

Each is the catalogue's door onto one operation of :mod:`threetears.evals.ops.label_queue`, which holds the rules (what
an item may show, who may label, what a label is stored as). The engine's catalogue includes them
(:func:`~threetears.evals.actions.engine.eval_catalogue`), beside the blind read's.
"""

from __future__ import annotations

from functools import partial
from typing import Annotated, Literal, get_args

from pydantic import Field, model_validator

from threetears.evals.actions import render
from threetears.evals.actions.blind_reads import Rater, ReadId
from threetears.evals.actions.catalogue import Action, Caller
from threetears.evals.actions.params import CampaignId, Limit, Offset, refused_as_input
from threetears.evals.kernel.offload import run_blocking
from threetears.evals.ops.blind_reads import refuse_a_skip_that_answers
from threetears.evals.ops.host import OpsHost
from threetears.evals.ops.label_queue import (
    LABEL_QUEUE_RATE_ACTION,
    LabelQueue,
    LabelRecorded,
    label_queue_list,
    label_queue_rate,
    refuse_a_draft_of_a_read,
    refuse_a_preference_of_an_output,
    refuse_a_rater_of_outputs,
    refuse_criteria_of_a_read,
    refuse_not_one_source,
)
from threetears.evals.ops.runs import PERSON_DESCRIPTION
from threetears.evals.schema.base import EvalBaseModel

#: How many items a page of the queue holds when its caller names no ``limit``: a short sitting's worth.
_QUEUE_PAGE: int = 20

#: What ``run_ids`` means, as every action naming runs words it (one name, one meaning across a tool).
_RUNS = "Runs, by id, as runs_list names them; every one in the caller's scope."


#: The parameters naming the queue's source, exactly one of which a call gives.
_SOURCES = ("campaign_id", "run_ids", "read_id")


class _Source(EvalBaseModel):
    """The queue's one source: a campaign, runs, or a blind read."""

    campaign_id: Annotated[str | None, get_args(CampaignId)[1]] = None
    run_ids: Annotated[list[str] | None, Field(description=_RUNS)] = None
    read_id: Annotated[str | None, get_args(ReadId)[1]] = None


class LabelQueueListParams(_Source):
    """``label_queue_list``."""

    rater: Rater = None
    criteria: Annotated[
        list[str] | None,
        Field(description="Criteria, by dimension name; omitted takes every dimension a result was judged on."),
    ] = None
    limit: Limit = _QUEUE_PAGE
    offset: Offset = 0

    @model_validator(mode="after")
    def _what_the_source_serves(self) -> LabelQueueListParams:
        """Refuse a queue naming no source or several, criteria of a blind read, or a rater of judged outputs, as the
        queue does.

        :raises RefusedInput: Naming which.
        """
        refused_as_input(
            lambda: refuse_not_one_source(self.campaign_id, self.run_ids, self.read_id), parameters=_SOURCES
        )
        refused_as_input(
            lambda: refuse_criteria_of_a_read(self.read_id, self.criteria), parameters=("read_id", "criteria")
        )
        refused_as_input(lambda: refuse_a_rater_of_outputs(self.read_id, self.rater), parameters=("read_id", "rater"))
        return self


class LabelQueueRateParams(_Source):
    """``label_queue_rate``."""

    handle: Annotated[
        str, Field(min_length=1, description="The item labelled, by the handle label_queue_list gave it.")
    ]
    person: Annotated[str, Field(min_length=1, description=PERSON_DESCRIPTION)]
    verdicts: Annotated[
        dict[str, str],
        Field(
            description=(
                "A verdict per output and criterion the item shows, keyed '<slot>/<criterion>' (e.g. "
                "'A/answer.grounded'), each answered as the sheet's levels word it: pass or fail, or 1 to 5."
            )
        ),
    ] = Field(default_factory=dict)
    prefer: Annotated[
        Literal["A", "B", "tie"] | None,
        Field(description="Of an item showing two outputs: the better slot, or tie."),
    ] = None
    skip: Annotated[
        bool, Field(description="The person passes on the item: no verdict or preference. A skip is an answer.")
    ] = False
    answer_reason: Annotated[str, Field(description="The person's own words for the answer, where given.")] = ""
    draft_by: Annotated[
        str | None,
        Field(
            min_length=1,
            description=(
                "The model whose drafted label the person confirmed, by id: recorded as a confirmed draft, kept "
                "apart from the person's own labels and never counted as one. Omitted: the person's own label."
            ),
        ),
    ] = None

    @model_validator(mode="after")
    def _what_the_source_takes(self) -> LabelQueueRateParams:
        """Refuse a label naming no source or several, a confirmed draft of a blind read's item, a preference or a
        skip of a judged output, or a skip carrying an answer, as the queue does.

        :raises RefusedInput: Naming which.
        """
        refused_as_input(
            lambda: refuse_not_one_source(self.campaign_id, self.run_ids, self.read_id), parameters=_SOURCES
        )
        refused_as_input(
            lambda: refuse_a_draft_of_a_read(self.read_id, self.draft_by), parameters=("read_id", "draft_by")
        )
        refused_as_input(
            lambda: refuse_a_preference_of_an_output(self.read_id, self.prefer, self.skip),
            parameters=("read_id", "prefer", "skip"),
        )
        refused_as_input(
            lambda: refuse_a_skip_that_answers(
                self.handle, skipped=self.skip, verdicts=self.verdicts, prefer=self.prefer
            ),
            parameters=("skip", "verdicts", "prefer"),
        )
        return self


async def _list(host: OpsHost, caller: Caller, params: LabelQueueListParams) -> LabelQueue:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(
            label_queue_list,
            campaign_id=params.campaign_id,
            run_ids=params.run_ids,
            read_id=params.read_id,
            rater=params.rater,
            criteria=params.criteria,
            limit=params.limit,
            offset=params.offset,
        ),
        eval_host,
        caller.scope_id,
    )


async def _rate(host: OpsHost, caller: Caller, params: LabelQueueRateParams) -> LabelRecorded:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(
            label_queue_rate,
            collected_by=caller.identity,
            person=params.person,
            handle=params.handle,
            campaign_id=params.campaign_id,
            run_ids=params.run_ids,
            read_id=params.read_id,
            verdicts=params.verdicts,
            prefer=params.prefer,
            skipped=params.skip,
            reason=params.answer_reason,
            draft_by=params.draft_by,
        ),
        eval_host,
        caller.scope_id,
    )


def label_queue_actions(workflow: str) -> tuple[Action, ...]:
    """The label queue's two actions, in the order help lists them.

    :param workflow: The help index's group they are listed under.
    :return: The actions.
    """
    return (
        Action(
            name="label_queue_list",
            summary="List the items a person should label next, blind: most judge disagreement first, or a read's order.",
            workflow=workflow,
            permission="read",
            params=LabelQueueListParams,
            result=LabelQueue,
            handler=_list,
            render=render.render_model,
            paged=True,
            example={"campaign_id": "0193a1b2-campaign", "limit": 12},
            detail=(
                "Over a campaign's or runs' judged outputs (one item per output and criterion, and on a unit dimension "
                "one per unit, shown as its judge read it; most disagreement "
                "between the judges' readings first, an output read once after every one read more), or over an open "
                "blind read (its items in the drawn order, a pair asking which is better; with several people "
                "answering one read, name each as rater, so each answers the whole order). An item shows the case, "
                "the output(s) and the criteria as worded, and nothing that says which arm wrote it or how anyone "
                "scored it. An item a person has labelled has left the queue: read the first page again after each "
                "label. Answer an item with label_queue_rate, naming the same source and the item's handle."
            ),
        ),
        Action(
            name=LABEL_QUEUE_RATE_ACTION,
            summary="Record a person's label of one queue item, relayed by a caller the host attests for them.",
            workflow=workflow,
            permission="write",
            params=LabelQueueRateParams,
            result=LabelRecorded,
            handler=_rate,
            render=render.render_model,
            example={
                "campaign_id": "0193a1b2-campaign",
                "handle": "3f9a0c1d2e4b5a6978c0d1e2/answer.grounded",
                "person": "ana@example.com",
                "verdicts": {"A/answer.grounded": "fail"},
                "answer_reason": "cites a page the case never shows",
            },
            detail=(
                "Name the source label_queue_list was read with. A judged output's label is written now as the "
                "person's rating of it (one verdict, keyed A/<criterion>); with draft_by, it is a model's draft the "
                "person confirmed, kept apart and never counted as a person's label. A blind read's item is answered "
                "on the read (verdicts, prefer of a pair, or skip), and its close writes the ratings. The host "
                "decides whether this caller relays this person's labels; without its word the call is refused "
                "(refused, 403) and nothing is read or written."
            ),
        ),
    )


__all__ = ["label_queue_actions"]
