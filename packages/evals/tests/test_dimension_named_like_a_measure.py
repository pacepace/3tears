"""A rubric or unit dimension may not take the name of a measure the host describes.

A bar, a reading and a report name both kinds by name alone, and a described code-graded measure is resolved first, so
a shared name would read the host's number where the judged score was meant. The clash is refused at every door a
template comes through (create, seed, update) and again at launch, since a host's measures may grow after a template
is written.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable

import pytest

from threetears.evals.kernel import ValidationFailedError
from threetears.evals.kernel.host import HostProfile, MeasureRegistry
from threetears.evals.kernel.metrics import MetricDescriptor
from threetears.evals.run import SeedCorpus, create_template, quote_launch, seed_eval_definitions, update_template
from threetears.evals.schema import EvalTemplate, RubricDim

from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_SCOPE, TOYHOST_SUBJECT
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.fixtures.toyhost.launch import toyhost_launch_host
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_EXTRACTION_FAMILY, TOYHOST_MEASURES, toyhost_profile
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_template
from packages.evals.tests.off_loop import off_loop

DIM = "extraction.layout"


def _describing(measure: str) -> HostProfile:
    """The toy host's profile with one more described measure, ``measure``."""
    described = MetricDescriptor(
        name=measure,
        reader_name="A host's own count",
        data_type="numeric",
        family="mechanical",
        transferability_class="mechanical",
        attribution_scope="end_to_end",
        description="A count the host takes, for the test.",
        higher_is_better=False,
        nonnegative=True,
    )
    return dataclasses.replace(
        toyhost_profile(),
        measures=MeasureRegistry((*TOYHOST_MEASURES, described), families=(TOYHOST_EXTRACTION_FAMILY,)),
    )


def _with_dim(field: str) -> EvalTemplate:
    """The toy template with :data:`DIM` in ``field``: its rubric, or its unit rubric."""
    dim = RubricDim(name=DIM, description="Fields sit where the invoice put them.", scale="pass_fail", judge="builtin")
    return toyhost_template().model_copy(update={field: [dim]})


def _create(profile: HostProfile, template: EvalTemplate) -> None:
    create_template(toyhost_host(profile=profile), template.model_dump(mode="json"), scope_id=TOYHOST_SCOPE)


def _seed(profile: HostProfile, template: EvalTemplate) -> None:
    seed_eval_definitions(toyhost_host(profile=profile), SeedCorpus(scope_id=TOYHOST_SCOPE, templates=(template,)))


def _update(profile: HostProfile, template: EvalTemplate) -> None:
    host = toyhost_host(profile=profile)
    host.storage.save_template(toyhost_template())
    stated = template.model_dump(mode="json")
    written = {name: stated[name] for name in ("rubric", "unit_rubric") if stated.get(name)}
    update_template(host, template.id, TOYHOST_SCOPE, written)


@pytest.mark.parametrize(
    ("field", "measure", "said"),
    [
        ("rubric", DIM, f"rubric dimension '{DIM}'"),
        ("unit_rubric", DIM, f"unit dimension '{DIM}'"),
        ("unit_rubric", f"{DIM}_units", f"unit dimension '{DIM}'"),
    ],
    ids=["rubric", "unit", "unit-count"],
)
@pytest.mark.parametrize("door", [_create, _seed, _update])
def test_a_dimension_named_like_a_described_measure_is_refused_where_it_is_written(
    door: Callable[[HostProfile, EvalTemplate], None], field: str, measure: str, said: str
) -> None:
    with pytest.raises(ValidationFailedError) as refused:
        door(_describing(measure), _with_dim(field))

    assert said in refused.value.message and f"measure '{measure}'" in refused.value.message, refused.value.message
    door(_describing("extraction.other"), _with_dim(field))


@pytest.mark.parametrize("field", ["rubric", "unit_rubric"])
async def test_a_launch_refuses_a_dimension_a_measure_the_host_added_since_now_names(field: str) -> None:
    template = _with_dim(field)
    host, _ = toyhost_launch_host(profile=_describing(DIM))
    off_loop(host.eval_host.storage.save_template, template)

    with pytest.raises(ValidationFailedError, match=f"dimension '{DIM}'.*measure '{DIM}'"):
        await quote_launch(
            host,
            template_id=template.id,
            subject_id=TOYHOST_SUBJECT.subject_id,
            models=[RUN_MODELS[0]],
            scope_id=TOYHOST_SCOPE,
        )


def test_a_stored_template_whose_dimension_a_later_measure_names_stays_editable_in_its_other_fields() -> None:
    host = toyhost_host(profile=_describing(DIM))
    host.storage.save_template(_with_dim("rubric"))

    edited = update_template(host, toyhost_template().id, TOYHOST_SCOPE, {"intent": "Read the form carefully."})

    assert edited.intent == "Read the form carefully."
