"""An estimate plans and prices its arms under the launch's spend mode, and says what the kind disclosed (#1618).

A host can refuse or report on a launch by what it spends for, where a kind plans and prices each arm
(``LaunchableKind.plan_arm``, ``price_largest_call``): a monthly allowance of development searches refuses an
``apparatus`` launch that would pass it and never a ``decision`` one, and shows the launch's search ceiling beside
its price. An estimate plans and prices every arm there too, so it must do so under the same mode and carry what the
kind told its caller. Pinned on the toy host, whose kind is wrapped to read the mode, disclose and refuse:

- **The mode the caller states is the mode the kind reads**, on an estimate (the ``launch_estimate`` action and the
  operation) as on the launch; stating none reads ``apparatus``; ``monitoring`` is refused on a hand estimate in the
  launch's own words.
- **What the kind discloses while it plans and prices reaches the estimate's caller** in the order told, as it
  reaches the launch's ``JobsStarted.notices``, in the structured result and in the text an agent reads.
- **A refusal in ``price_largest_call`` refuses an estimate and a launch alike**, word for word, nothing admitted.
- **A sweep quotes each arm under the sweep's mode** before it creates anything, and its job's notices carry the
  kind's disclosures.

Mutations that turn this file red: ``quote_launch``'s provisional group built without ``spend_mode``;
``launch_estimate`` not passing ``arguments.spend_mode``; ``LaunchEstimate.notices`` left empty; the sweep's quote
not passing ``shared.spend_mode``.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from threetears.evals.actions import MountedTool, eval_catalogue, standard_tools
from threetears.evals.kernel import EvalStorage, ValidationFailedError
from threetears.evals.ops import (
    JobsStarted,
    LaunchArguments,
    LaunchEstimate,
    OpsHost,
    SweepArguments,
    SweepArm,
    launch_estimate,
    run_launch,
    sweep_launch,
)
from threetears.evals.run import CallCeiling, LaunchRequest, UnpricedCall
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_SCOPE, TOYHOST_SUBJECT
from packages.evals.tests.fixtures.toyhost.host import with_registry
from packages.evals.tests.fixtures.toyhost.kind import TOY_EXTRACTOR_KIND
from packages.evals.tests.fixtures.toyhost.launch import toyhost_launch_host
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_template
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import CALLER, settled

#: The mode the wrapped kind refuses a launch in when its pricing is asked to refuse one.
_REFUSED_MODE = "decision"

#: What the wrapped kind refuses in, and the remedy it names.
_REFUSAL = "the month's development searches would pass the allowance"
_REMEDY = "launch it as decision, or wait for next month's allowance"


class _ModeAwareKind:
    """The toy kind, wrapped to read each arm's spend mode where it plans and prices, disclose, and refuse."""

    def __init__(self, *, refuse_in: str | None = None) -> None:
        self.storage = EvalStorage(InMemoryDocumentStore())
        self.storage.save_template(toyhost_template())
        toy, _client = toyhost_launch_host(storage=self.storage)
        (launchable,) = toy.kinds.values()
        assert launchable.plan_arm is not None
        own_plan = launchable.plan_arm
        #: Each (step, arm's model, mode it read), in the order the kind was asked.
        self.read: list[tuple[str, str | None, str]] = []

        def plan(request: LaunchRequest) -> Any:
            mode = request.launch_group.spend_mode
            self.read.append(("plan", request.candidate_model, mode))
            request.launch_group.disclose(f"{request.candidate_model} planned for {mode}")
            return own_plan(request)

        async def price(request: LaunchRequest) -> CallCeiling | UnpricedCall | None:
            mode = request.launch_group.spend_mode
            self.read.append(("price", request.candidate_model, mode))
            if mode == refuse_in:
                raise ValidationFailedError(_REFUSAL, remedy=_REMEDY)
            request.launch_group.disclose(f"{request.candidate_model}: up to 12 searches, billed to {mode}")
            return None

        self.host = OpsHost(
            launch=replace(
                toy,
                eval_host=with_registry(
                    toy.eval_host,
                    {TOY_EXTRACTOR_KIND: replace(launchable, plan_arm=plan, price_largest_call=price)},
                ),
            )
        )

    def modes(self) -> set[str]:
        return {mode for _step, _model, mode in self.read}

    def assert_nothing_admitted(self) -> None:
        assert self.storage.query_eval_runs(TOYHOST_SCOPE) == []
        assert self.storage.list_campaigns(TOYHOST_SCOPE) == []
        assert self.host.launch.job_manager.admitted_count == 0


@pytest.fixture
def evals() -> MountedTool:
    return eval_catalogue().mount_all(standard_tools())[0]


def _launching(**arguments: Any) -> dict[str, Any]:
    return {
        "template_id": toyhost_template().id,
        "subject_id": TOYHOST_SUBJECT.subject_id,
        "models": list(RUN_MODELS),
        "k_runs": 1,
        **arguments,
    }


def _told(mode: str) -> list[str]:
    """What the wrapped kind tells, arm by arm: each arm is planned, then its largest call priced."""
    return [
        notice
        for model in RUN_MODELS
        for notice in (f"{model} planned for {mode}", f"{model}: up to 12 searches, billed to {mode}")
    ]


@pytest.mark.parametrize(("stated", "mode"), [({}, "apparatus"), ({"spend_mode": "decision"}, "decision")])
async def test_an_estimate_plans_and_prices_under_the_stated_mode_and_carries_what_the_kind_told(
    evals: MountedTool, stated: dict[str, Any], mode: str
) -> None:
    kind = off_loop(_ModeAwareKind)

    outcome = await evals.call({"action": "launch_estimate", **_launching(**stated)}, host=kind.host, caller=CALLER)

    assert not outcome.is_error, outcome.text
    estimate = LaunchEstimate.model_validate(outcome.structured)
    assert estimate.spend_mode == mode and kind.modes() == {mode}
    assert [step for step, _model, _mode in kind.read] == ["plan", "price"] * len(RUN_MODELS)
    assert estimate.notices == _told(mode)
    assert f"spend mode {mode};" in outcome.text, "an agent reading the text reads the mode it was priced under"
    assert [line for line in outcome.text.splitlines() if line.startswith("note: ")] == [
        f"note: {notice}" for notice in _told(mode)
    ]

    kind.read.clear()
    launched = await evals.call({"action": "run_launch", **_launching(**stated)}, host=kind.host, caller=CALLER)
    assert not launched.is_error, launched.text
    started = JobsStarted.model_validate(launched.structured)
    (job,) = started.jobs
    assert (await settled(kind.host, job.job_id)).state == "completed"
    assert kind.modes() == {mode}, "the launch plans and prices under the mode its estimate did"
    assert started.notices == estimate.notices, "the estimate tells what the launch tells"
    assert [line for line in launched.text.splitlines() if line.startswith("note: ")] == [
        f"note: {notice}" for notice in _told(mode)
    ], "and the launch's text tells it too"


async def test_a_hand_estimate_stating_monitoring_is_refused_as_a_hand_launch_is(evals: MountedTool) -> None:
    kind = off_loop(_ModeAwareKind)
    arguments = LaunchArguments(**_launching(spend_mode="monitoring"))

    with pytest.raises(ValidationFailedError) as estimated:
        await launch_estimate(kind.host, arguments, TOYHOST_SCOPE)
    with pytest.raises(ValidationFailedError) as launched:
        await run_launch(kind.host, arguments, TOYHOST_SCOPE)
    outcome = await evals.call(
        {"action": "launch_estimate", **_launching(spend_mode="monitoring")}, host=kind.host, caller=CALLER
    )

    assert str(estimated.value) == str(launched.value)
    assert "states spend mode 'monitoring', which only a schedule's tick launches in" in str(estimated.value)
    assert outcome.is_error and "which only a schedule's tick launches in" in outcome.text
    assert kind.read == [], "refused before any arm is planned"
    off_loop(kind.assert_nothing_admitted)


async def test_a_refusal_in_pricing_the_largest_call_refuses_an_estimate_and_a_launch_alike(
    evals: MountedTool,
) -> None:
    kind = off_loop(_ModeAwareKind, refuse_in=_REFUSED_MODE)
    arguments = LaunchArguments(**_launching(spend_mode=_REFUSED_MODE))

    with pytest.raises(ValidationFailedError) as estimated:
        await launch_estimate(kind.host, arguments, TOYHOST_SCOPE)
    with pytest.raises(ValidationFailedError) as launched:
        await run_launch(kind.host, arguments, TOYHOST_SCOPE)
    outcome = await evals.call(
        {"action": "launch_estimate", **_launching(spend_mode=_REFUSED_MODE)}, host=kind.host, caller=CALLER
    )

    assert (estimated.value.message, estimated.value.remedy) == (_REFUSAL, _REMEDY)
    assert (launched.value.message, launched.value.remedy) == (_REFUSAL, _REMEDY)
    assert outcome.is_error and f"{_REFUSAL}\nremedy: {_REMEDY}" in outcome.text
    off_loop(kind.assert_nothing_admitted)
    # And the mode it refuses in is the only one: the same launch as apparatus is estimated, priced.
    admitted = await launch_estimate(kind.host, LaunchArguments(**_launching()), TOYHOST_SCOPE)
    assert admitted.spend_mode == "apparatus" and admitted.would_launch


def _sweep(**overrides: Any) -> SweepArguments:
    fields: dict[str, Any] = {
        "template_id": toyhost_template().id,
        "subject_id": TOYHOST_SUBJECT.subject_id,
        "campaign_name": "prompt styles",
        "campaign_behavior": "extraction accuracy",
        "k_runs": 1,
        "arms": [
            SweepArm(model=RUN_MODELS[0], label=style, overlays={"prompt_style": style})
            for style in ("terse", "verbose")
        ],
        **overrides,
    }
    return SweepArguments(**fields)


async def test_a_sweep_quotes_its_arms_under_its_own_mode_before_it_creates_anything() -> None:
    refusing = off_loop(_ModeAwareKind, refuse_in=_REFUSED_MODE)

    with pytest.raises(ValidationFailedError, match=f"arm 'terse' would be refused: {_REFUSAL}"):
        await sweep_launch(refusing.host, _sweep(spend_mode=_REFUSED_MODE), TOYHOST_SCOPE, created_by="agent:test")
    off_loop(refusing.assert_nothing_admitted)

    kind = off_loop(_ModeAwareKind)
    started = await sweep_launch(kind.host, _sweep(spend_mode="decision"), TOYHOST_SCOPE, created_by="agent:test")
    (job,) = started.jobs
    assert (await settled(kind.host, job.job_id)).state == "completed"
    assert kind.modes() == {"decision"}
    model = RUN_MODELS[0]
    assert started.notices == [
        f"{model} planned for decision",
        f"{model}: up to 12 searches, billed to decision",
    ], "each arm's quote says what its kind disclosed, once"
