"""An estimate asks what its launch asks: every argument reaches both, and a hypothetical grid is planned as priced.

``launch_estimate`` and ``run_launch`` each hand a :class:`~threetears.evals.ops.LaunchArguments` to the engine, field
by field, so a field one of them leaves out makes an estimate of another launch. Pinned on the toy host, whose kind is
wrapped to keep the request it is asked to plan and then refuse, so a launch stops where an estimate does and starts
nothing:

- **Every field reaches both alike**: a launch stating it and an estimate stating it are refused in the same words, or
  ask the kind the same thing. A field :data:`_STATED` does not state fails the test that names it, so a field added
  later is either passed on by both operations or seen here.
- **A metered-call ceiling the launch would refuse is refused by the estimate**, through the action an agent calls.
- **An estimate given a case count prices the largest call at that count**, the count its arm is priced at; without
  one, at the plan's own.

Mutations that turn this file red: any ``arguments.<field>`` dropped from ``launch_estimate``'s call; ``quote_launch``
not handing ``cell_timeout_s``, ``measure_latency`` or ``arm_schedule`` on; the case count replaced on the plans after
``price_largest_call`` was asked.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import fields, replace
from typing import Any

import pytest

from threetears.evals.actions import eval_catalogue, standard_tools
from threetears.evals.kernel import EvalServiceError, EvalStorage, ValidationFailedError
from threetears.evals.ops import LaunchArguments, OpsHost, launch_estimate, run_launch
from threetears.evals.run import ArmPlan, ArmPrice, ArmQuote, CallCeiling, LaunchRequest, UnpricedCall
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_SCOPE, TOYHOST_SUBJECT
from packages.evals.tests.fixtures.toyhost.host import with_registry
from packages.evals.tests.fixtures.toyhost.kind import TOY_EXTRACTOR_KIND
from packages.evals.tests.fixtures.toyhost.launch import TOYHOST_LAUNCH_SETTINGS, toyhost_launch_host
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_template
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import CALLER

#: The launch every field below is stated on top of.
_BASE: dict[str, Any] = {
    "template_id": toyhost_template().id,
    "subject_id": TOYHOST_SUBJECT.subject_id,
    "models": list(RUN_MODELS),
}

#: Every launch argument, stated at a value that is not the base launch's: what a launch stating it names.
_STATED: dict[str, dict[str, Any]] = {
    "template_id": {"template_id": "another-template"},
    "subject_id": {"subject_id": "another-subject"},
    "models": {"models": [RUN_MODELS[0]]},
    "k_runs": {"k_runs": 2},
    "n_variations": {"n_variations": 2},
    "variation_model": {"variation_model": "a-writer"},
    "overlays": {"overlays": {"prompt_style": "verbose"}},
    "apparatus_settings": {"apparatus_settings": {"reviewer_pool": "pool-b"}},
    "max_cost_usd": {"max_cost_usd": 0.5},
    "max_metered_calls": {"max_metered_calls": 1},
    "judge_model": {"judge_model": "a-judge"},
    "simulator_model": {"simulator_model": "a-simulator"},
    "cell_timeout_s": {"cell_timeout_s": 7.0},
    # One names a set's version and the other a version of it, so each is stated with the other.
    "case_set_name": {"case_set_name": "no-such-set", "case_set_version": 1},
    "case_set_version": {"case_set_name": "no-such-set", "case_set_version": 2},
    "measure_latency": {"measure_latency": True},
    "arm_schedule": {"arm_schedule": "sequential"},
    "spend_mode": {"spend_mode": "decision"},
}

#: What the wrapped kind refuses every arm with once it has kept what it was asked.
_ASKED = "the kind has kept what it was asked"

type _Operation = Callable[[OpsHost, LaunchArguments, str], Awaitable[Any]]


class _KeepingKind:
    """The toy kind, wrapped to keep every request it is asked to plan, and what each arm was priced at."""

    def __init__(self, *, refusing: bool) -> None:
        """
        :param refusing: Refuse each arm once its request is kept, so a launch ends where an estimate does.
        """
        storage = EvalStorage(InMemoryDocumentStore())
        storage.save_template(toyhost_template())
        toy, _client = toyhost_launch_host(storage=storage)
        (launchable,) = toy.kinds.values()
        assert launchable.plan_arm is not None
        own_plan = launchable.plan_arm
        self.asked: list[LaunchRequest] = []
        #: The case count each arm's largest call was priced at, then the one the host's pricer was handed.
        self.largest_call_counts: list[int] = []
        self.priced_counts: list[int] = []

        def plan(request: LaunchRequest) -> ArmPlan:
            self.asked.append(request)
            if refusing:
                raise ValidationFailedError(_ASKED, remedy="nothing was launched")
            return own_plan(request)

        async def largest(request: LaunchRequest) -> CallCeiling | UnpricedCall | None:
            assert request.arm_plan is not None
            self.largest_call_counts.append(request.arm_plan.case_count)
            return None

        def price(quote: ArmQuote) -> ArmPrice:
            self.priced_counts.append(quote.case_count)
            return ArmPrice(predicted_usd=0.0, basis="a rate card")

        self.host = OpsHost(
            launch=replace(
                toy,
                launch_pricer=price,
                eval_host=with_registry(
                    toy.eval_host,
                    {TOY_EXTRACTOR_KIND: replace(launchable, plan_arm=plan, price_largest_call=largest)},
                ),
            )
        )


def _as_asked(request: LaunchRequest) -> dict[str, Any]:
    """One arm's request, less what each launch mints for itself: its group's id and its generation's budget."""
    asked = {field.name: getattr(request, field.name) for field in fields(request)}
    del asked["generation_budget"]
    group = asked.pop("launch_group")
    return asked | {
        "group": (group.candidate_models, group.asked_schedule, group.spend_mode, group.schedule),
    }


async def _met(operation: _Operation, stated: dict[str, Any]) -> tuple[str, str | None, list[dict[str, Any]]]:
    """What a launch or an estimate stating ``stated`` met: its refusal, the way out it named, and what the kind was
    asked before it."""
    kind = off_loop(_KeepingKind, refusing=True)
    with pytest.raises(EvalServiceError) as refused:
        await operation(kind.host, LaunchArguments(**{**_BASE, **stated}), TOYHOST_SCOPE)
    return str(refused.value), refused.value.remedy, [_as_asked(request) for request in kind.asked]


def test_every_launch_argument_is_stated_here() -> None:
    assert set(_STATED) == set(LaunchArguments.model_fields), (
        "a launch argument is compared between an estimate and its launch by stating it in _STATED"
    )


@pytest.mark.parametrize("field", sorted(_STATED))
async def test_an_estimate_and_its_launch_read_every_argument_alike(field: str) -> None:
    launched = await _met(run_launch, _STATED[field])

    assert launched != await _met(run_launch, {}), f"the value stated for {field} is one a launch reads"
    assert await _met(launch_estimate, _STATED[field]) == launched


async def test_an_estimate_refuses_a_metered_ceiling_above_the_hosts_as_its_launch_does() -> None:
    kind = off_loop(_KeepingKind, refusing=False)
    evals = eval_catalogue().mount_all(standard_tools())[0]
    above = (TOYHOST_LAUNCH_SETTINGS.max_metered_calls or 0) + 1
    launching = {**_BASE, "max_metered_calls": above}

    estimated = await evals.call({"action": "launch_estimate", **launching}, host=kind.host, caller=CALLER)
    launched = await evals.call({"action": "run_launch", **launching}, host=kind.host, caller=CALLER)

    assert estimated.is_error and f"max_metered_calls={above} is above the host's ceiling" in estimated.text
    assert estimated.text.replace("launch_estimate", "run_launch") == launched.text
    assert kind.asked == []


@pytest.mark.parametrize("hypothetical", [None, 40])
async def test_an_estimate_prices_the_largest_call_at_the_case_count_it_prices_the_arm_at(
    hypothetical: int | None,
) -> None:
    kind = off_loop(_KeepingKind, refusing=False)

    estimate = await launch_estimate(kind.host, LaunchArguments(**_BASE), TOYHOST_SCOPE, n_test_cases=hypothetical)

    assert estimate.hypothetical_case_count == hypothetical
    counts = [arm.case_count for arm in estimate.arms]
    assert kind.largest_call_counts == kind.priced_counts == counts
    assert hypothetical is None or set(counts) == {hypothetical}
