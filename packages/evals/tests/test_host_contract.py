"""The engine has no first host — asserted against a second one that shares none of its nouns.

Engine machinery lands host-agnostic by construction, and the toy host is what proves it: *an
engine feature the toy host cannot exercise is a host feature wearing the wrong label.* Every test
here is that sentence applied to one surface.

The four companion gates, and where each lives:

1. **The AST import gate** — ``threetears/evals/kernel/host/**`` and ``threetears/evals/analysis/**``
   import nothing from a host. ``test_package_matrix.py`` holds it, for every placed package: each row
   of the allowed-dependency matrix forbids the host.
2. **No host names in the shared registry** — ``test_no_host_names_in_shared_contract.py`` runs the
   whole-tree version; the registry-shaped half is here.
3. **A well-formed empty answer** — the sweepables suite.
4. **No style fields** — a host's tone register and caveat kinds were read only by the retired writers' prompts, and
   ``HostProfile`` takes neither: a host still passing ``style=`` or ``caveat_kinds=`` is refused at construction.

Profiles and observations are really constructed; nothing here is mocked.
"""

from __future__ import annotations

import ast
import warnings
from collections.abc import Callable
from dataclasses import fields, replace
from pathlib import Path

import pytest

from threetears.evals.analysis import declarable_axes
from threetears.evals.kernel.host.bars import Bar, BarRegistrationError, BarRegistry
from threetears.evals.kernel.host.measures import MeasureRegistrationError, MeasureRegistry
from threetears.evals.kernel.host.profile import HostProfile, ProfileRegistrationError
from threetears.evals.kernel.host.sweepables import (
    CANDIDATE_KIND_LEVER,
    CANDIDATE_MODEL_LEVER,
    SHARED_CORE,
    Sweepable,
    SweepableRegistry,
)
from threetears.evals.kernel.identity import LeverCoordinateError, derive_variant_identity
from threetears.evals.kernel.metrics import METRIC_DESCRIPTORS, MetricDescriptor
from threetears.evals.schema.values import SweepableValue

from packages.evals.tests.fixtures.toyhost.corpus import (
    clean_sweep,
    confounded_sweep,
    toyhost_observation,
    unrecorded_apparatus,
)
from packages.evals.tests.fixtures.toyhost.profile import (
    TOYHOST_EXTRACTION_FAMILY,
    TOYHOST_ID,
    TOYHOST_MEASURES,
    toyhost_profile,
)
from packages.evals.tests.unchecked import unchecked

#: One arbitrary lever level, for the tests that care which NAMES a map carries rather than what
#: they resolved to.
_A_LEVEL = SweepableValue.of("whatever", display="a level")

#: The toy host's lever names, so a test that must resolve "all of them plus one" does not restate
#: the list and drift from it.
_TOYHOST_LEVERS = toyhost_profile().sweepables.lever_names

#: The fixed levers the toy host declares itself — what its variant-lever reader resolves. The candidate
#: model and kind, and the extractor contract's levers, are the engine's.
_TOYHOST_OWN_LEVERS = tuple(
    name
    for name in toyhost_profile().host_sweepables.lever_names
    if name not in {CANDIDATE_MODEL_LEVER, CANDIDATE_KIND_LEVER}
)

#: The package's own source tree, resolved from this file so the scans below cannot be pointed at a
#: stale tree.
_EVAL_ROOT = Path(__file__).resolve().parents[1] / "src" / "threetears" / "evals"


def test_the_engine_reads_a_second_hosts_vocabulary_off_the_same_carrier() -> None:
    """One carrier, two vocabularies. The engine calls the host's readers and inspects none.

    The toy host's values arrive through the same ``read_all`` the bisection uses for any
    other host, and the engine never learns what a ``chunk_tokens`` is.
    """
    profile = toyhost_profile()
    values = profile.sweepables.read_all(clean_sweep()[0])

    assert values["chunk_tokens"] == 256
    assert values["reviewer_pool"] == "pool-a"
    # The shared core is read too: a run is one arm, so its candidate model is one level.
    assert values["model"] == "extractor-v2"


def test_a_clean_sweep_over_a_second_hosts_vocabulary_reports_no_confound() -> None:
    """The engine must not invent a rival explanation where the host held everything still.

    An engine that reported a confound here would be unusable by any consumer, and a host whose
    every run moves several dimensions at once cannot show it from its own corpus.
    """
    profile = toyhost_profile()
    sweepables = profile.sweepables
    observed = [sweepables.read_all(run) for run in clean_sweep()]
    apparatus = [d.name for d in sweepables.declarations if d.role == "apparatus"]
    verdicts = {name: sweepables.comparability(name, [row[name] for row in observed]) for name in apparatus}

    assert verdicts["reviewer_pool"] == "same"
    assert verdicts["ocr_engine_version"] == "same"
    assert sweepables.comparability("chunk_tokens", [row["chunk_tokens"] for row in observed]) == "differs"


def test_a_moved_apparatus_surfaces_with_the_hosts_own_reason_attached() -> None:
    """A bare dimension name is a label; the reason is the value.

    ``reviewer_pool`` is a confound no generic engine could guess — pools disagree on borderline
    fields, so a measured accuracy gain can be a change in who was grading. The engine cannot
    know that and does not have to: the host declared it.
    """
    profile = toyhost_profile()
    sweepables = profile.sweepables
    observed = [sweepables.read_all(run) for run in confounded_sweep()]
    verdict = sweepables.comparability("reviewer_pool", [row["reviewer_pool"] for row in observed])
    reason = sweepables.confound_reason("reviewer_pool")

    assert verdict == "differs"
    assert "pools disagree" in reason


def test_an_unrecorded_apparatus_dimension_is_neither_agreement_nor_difference() -> None:
    """``unknown`` as a designed state rather than a legacy accident.

    A host can read ``unknown`` on a dimension because the record predates a stamp. A real
    second consumer has this permanently — metallm's config epoch is a clock, not a value — so
    the fixture declares a dimension that is simply not recorded on part of its corpus.

    Both wrong answers assert an observation nobody made: ``same`` claims the builds matched,
    ``differs`` claims they did not.
    """
    profile = toyhost_profile()
    sweepables = profile.sweepables
    observed = [sweepables.read_all(run) for run in unrecorded_apparatus()]
    verdict = sweepables.comparability("ocr_engine_version", [row["ocr_engine_version"] for row in observed])

    assert verdict == "unknown"


def test_coverage_is_derived_from_the_profile_and_cannot_drift_from_it() -> None:
    """The registry *is* the map. Nothing is declared beside it, so nothing can disagree.

    A hand-written coverage document fails in the reassuring direction — it goes on saying
    "supported" after the support is refactored away. Both answers are computed from the same
    registries the engine reads to do its work.

    Observability is derived the same way and has no method to assert here: the measures registry
    is that map, and it is read by the callers that need a descriptor rather than by a predicate
    over one (:class:`~threetears.evals.kernel.host.profile.HostProfile` carries why).
    """
    toy = toyhost_profile()

    assert toy.controllable("chunk_tokens").state == "covered"
    assert toy.representable("scan_quality").state == "covered"

    # A surface absent from a registry is uncovered, and the reason names the DIMENSION.
    uncontrollable = toy.controllable("subject_id")
    assert uncontrollable.state == "uncovered"
    assert "subject_id" in uncontrollable.reason


def test_controllable_refuses_an_apparatus_input_as_a_declared_sweep_axis() -> None:
    """Registration is not enough — only a ``lever`` is a knob a campaign may declare it swept.

    The failure this refuses: a campaign declares ``simulator_model``, which IS registered, so an
    authoring gate checking registration alone accepts it. It is registered ``apparatus``, and
    ``derive_variant_identity`` builds the variant key from levers alone — so every run carrying it
    resolves to the same variant, the bundle maps one lever instead of two, the run that moved it
    reads as "a repeat of the control, not an arm", and the analysis can only report a design gap
    no amount of further data closes. The runs are already bought by then.

    Both non-lever roles are refused, because the reason is the same for both: an apparatus input
    is the measuring rig and a label identifies rather than determines, and neither is something an
    experiment varies on purpose.
    """
    toy = toyhost_profile()

    for dimension, role in (("ocr_engine_version", "apparatus"), ("batch_label", "label")):
        coverage = toy.controllable(dimension)
        assert coverage.state == "uncovered", f"{dimension} ({role}) was accepted as a sweep axis"
        assert dimension in coverage.reason
        assert role in coverage.reason


def test_controllable_distinguishes_unregistered_from_registered_but_not_a_lever() -> None:
    """The two ``uncovered`` reasons differ because the remedies do.

    Exactly the distinction :meth:`HostProfile.representable` already draws on the world registry:
    an unregistered dimension needs somebody to declare it, a non-lever one needs the campaign
    redesigned to hold it fixed. Collapsing them into one message sends an author to re-declare an
    axis that is already declared, which is the loop this asserts against.
    """
    toy = toyhost_profile()

    unregistered = toy.controllable("no_such_input_anywhere")
    not_a_lever = toy.controllable("ocr_engine_version")

    assert unregistered.state == not_a_lever.state == "uncovered"
    assert unregistered.reason != not_a_lever.reason
    assert "not registered as sweepable" in unregistered.reason
    assert "not registered as sweepable" not in not_a_lever.reason


def test_lever_names_is_the_sweepable_subset_and_excludes_every_other_role() -> None:
    """The registry answers "which axes may be declared" once, so the gate and its message agree.

    Derived from the declarations rather than listed, so a role change moves both surfaces at once.
    A hand-written filter in the error message is the copy that drifts, and the error message is
    the half an operator acts on.
    """
    sweepables = toyhost_profile().sweepables

    levers = set(sweepables.lever_names)
    by_role = {d.name: d.role for d in sweepables.declarations}
    families = {d.name for d in sweepables.open_families}

    assert families, "the toy host's kind contract registers an open family, so the exclusion below is exercised"
    assert levers == {name for name, role in by_role.items() if role == "lever"} - families
    assert levers < set(sweepables.names), "lever_names must be a strict subset of names here"
    assert all(by_role[name] == "lever" for name in levers)


def test_every_coverage_predicate_on_the_profile_has_a_production_caller() -> None:
    """A predicate with no caller is a declaration nothing reads, and this catches one.

    The failure this refuses is specific and has happened on this class: a predicate lands ahead
    of the gate that would call it, reads as a live axis of the coverage map, and is never asked. Nothing
    else can catch it — the method compiles, type-checks, and its own unit test passes.

    Derived rather than listed, because a hand-kept roster of "methods that must have callers"
    fails by omission: the entry for the next unwired predicate is the one nobody adds. The method
    set comes from the class's own annotations and the call sites from an AST walk of the package,
    so the only way to satisfy it is to be called. The annotation test is a substring of the
    unparsed return, so ``Coverage | None`` and a quoted forward reference are selected too — a
    selector that under-selects is a gate with a silent hole in it.

    **Two populations, because the rule names two levels and a reader re-adding at the lower
    one would meet nothing.** ``HostProfile``'s ``Coverage``-returning methods are the family the
    map is made of; ``MeasureRegistry``'s public ``bool`` methods are the membership predicates
    that were deleted in favour of the coverage map, and the site somebody re-adding one would
    reach for. That second set is empty today, which is the point — it arms itself the moment a
    predicate lands there, rather than waiting for someone to notice the level was uncovered.

    A call anywhere in the engine counts, including one predicate calling another —
    ``presumable`` reaching ``representable`` is a real production path, reached by the authoring
    gate. What does not count is a test: a caller that only exists to exercise the callee is the
    defect, not the refutation.

    **The shape of the search, and what it cannot see.** Call sites match on the attribute NAME,
    because AST alone cannot say what an expression is an instance of. So a same-named method on
    an unrelated object would satisfy this for the wrong reason — today ``HostProfile`` is the
    only definer of any of these names in the engine, which is what makes the match unambiguous
    rather than lucky. It also reads the source rather than running it, so a call reachable only
    through ``getattr`` is invisible; a predicate reached that way is not wired in any sense this
    is meant to credit.
    """

    def _public_methods_returning(module: str, class_name: str, annotation: str) -> set[str]:
        source = ast.parse((_EVAL_ROOT / "kernel" / "host" / module).read_text())
        class_def = next(n for n in ast.walk(source) if isinstance(n, ast.ClassDef) and n.name == class_name)
        return {
            node.name
            for node in class_def.body
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and not node.name.startswith("_")
            and node.returns is not None
            and annotation in ast.unparse(node.returns)
        }

    coverage_family = _public_methods_returning("profile.py", "HostProfile", "Coverage")
    assert coverage_family, "the walk found no Coverage-returning methods, so it is asserting nothing"
    predicates = coverage_family | _public_methods_returning("measures.py", "MeasureRegistry", "bool")

    called: set[str] = set()
    for path in _EVAL_ROOT.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in predicates:
                called.add(node.func.attr)

    assert not (uncalled := sorted(predicates - called)), (
        f"{', '.join(uncalled)} on the host contract is a predicate no engine code asks for. "
        "Either give it the gate or reporting surface that reads its answer, or delete it — the coverage map "
        "is derived from the registries, and a predicate nothing calls is a claim under test that "
        "nothing tests."
    )


def test_a_second_products_measures_land_on_all_four_engine_owned_merit_axes() -> None:
    """The claim behind the axis enum being closed, tested against a host that never saw it.

    "Best" is never unqualified — a memo states position along quality, cost, latency and
    reliability. The enum is only defensible as *engine-owned and closed* if a product with an
    unrelated domain fills all four without being made to. Invoice extraction does: accuracy,
    dollars per document, p95 latency, and how often the pipeline gave up.

    Generic axis, host-declared assignment — the same split the sweepables registry draws one
    level up. A declared diagnostic serves no axis and contributes to no verdict, so it is the one
    measure allowed to name none — and only a diagnostic may.
    """
    toy = toyhost_profile()

    declared = {toy.measures.merit_axis(name) for name in toy.measures.names}
    axisless = {name for name in toy.measures.names if toy.measures.merit_axis(name) is None}

    assert declared - {None} == {"quality", "cost", "latency", "reliability"}
    assert axisless == {name for name in toy.measures.names if toy.measures.get(name).diagnostic}  # type: ignore[union-attr]


def test_a_bar_reads_its_measures_better_direction_rather_than_assuming_higher_is_better() -> None:
    """A ceiling and a floor are both standards, and a bar that assumes one silently inverts.

    ``field_accuracy`` clears upward; a cost or latency bar clears downward. The toy host has
    measures in both directions, which is why the fixture can catch an inverted comparison that
    a quality-only catalogue would hide.
    """
    accuracy_bar = toyhost_profile().bars.get("extract_invoice_fields", "field_accuracy")
    assert accuracy_bar is not None
    assert accuracy_bar.clears(0.95)
    assert not accuracy_bar.clears(0.90)

    latency_bar = Bar(
        behavior="extract_invoice_fields",
        measure="p95_extract_ms",
        threshold=2000.0,
        higher_is_better=False,
        rationale="beyond this the upload UI times out before the fields come back",
    )
    assert latency_bar.clears(1500.0)
    assert not latency_bar.clears(2500.0)


def test_a_host_with_no_world_reports_inapplicable_rather_than_uncovered() -> None:
    """Three states, not two — the distinction a second consumer actually needs.

    metallm instantiates no simulated world; its preconditions are whatever a real conversation
    happened to contain. Rendering that as "unsupported" would be the error the coverage model
    itself warns against: *"this area is unevaluable" is a conclusion the map is not entitled to
    draw.*
    """
    worldless = toyhost_profile(with_world=False)

    answer = worldless.representable("scan_quality")

    assert answer.state == "inapplicable"


def test_the_default_profile_is_built_without_a_warning_and_holds_no_style_field() -> None:
    """The toy host's profile is built without a warning, and a profile has no field a retired writer read."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        toy = toyhost_profile()

    assert not {"style", "caveat_kinds"} & {f.name for f in fields(toy)}


@pytest.mark.parametrize("retired", ["style", "caveat_kinds"])
def test_passing_a_retired_style_field_is_refused_naming_it(retired: str) -> None:
    """A host still passing ``style=`` or ``caveat_kinds=`` is refused, the field named, rather than ignored."""
    with pytest.raises(TypeError, match=retired):
        unchecked(replace)(toyhost_profile(), **{retired: frozenset({"adjudication_scope"})})


def test_a_campaign_bar_looser_than_the_registered_one_is_refused_quoting_the_incumbent() -> None:
    """The ratchet only tightens, and the refusal names what it is protecting.

    A standard the run being measured against it can lower is not a standard. A host may register
    no bars at all, so without the toy host this mechanism would ship with nothing holding it.
    """
    toy = toyhost_profile()
    looser = Bar(
        behavior="extract_invoice_fields",
        measure="field_accuracy",
        threshold=0.80,
        higher_is_better=True,
        rationale="we would like to ship",
    )

    with pytest.raises(BarRegistrationError, match="0.92"):
        toy.bars.check_override(looser)

    # The attack the ratchet was actually vulnerable to: state the opposite direction, and a
    # threshold BELOW the incumbent computes as "stricter". Refused before the comparison is
    # reached — a proposal does not restate the rule its own threshold is judged by.
    inverted = Bar(
        behavior="extract_invoice_fields",
        measure="field_accuracy",
        threshold=0.80,
        higher_is_better=False,
        rationale="we would like to ship, stated sideways",
    )
    with pytest.raises(BarRegistrationError, match="the opposite"):
        toy.bars.check_override(inverted)

    tighter = Bar(
        behavior="extract_invoice_fields",
        measure="field_accuracy",
        threshold=0.95,
        higher_is_better=True,
        rationale="this campaign is chasing the manual-review queue",
    )
    toy.bars.check_override(tighter)


def test_a_lower_is_better_bar_ratchets_downward_not_upward() -> None:
    """The branch whose inversion was the finding, executed rather than assumed.

    Every earlier bar in this fixture clears upward, so ``is_tighter_than``'s lower-is-better
    branch was never reached through ``check_override`` — and a latency bar "tightened" from
    2000ms to 5000ms would have registered as stricter with the whole suite green.
    """
    bars = toyhost_profile().bars

    slower = Bar(
        behavior="extract_invoice_fields",
        measure="p95_extract_ms",
        threshold=5000.0,
        higher_is_better=False,
        rationale="the box is busy",
    )
    with pytest.raises(BarRegistrationError, match="2000"):
        bars.check_override(slower)

    faster = replace(slower, threshold=1200.0, rationale="this campaign is chasing the upload timeout")
    bars.check_override(faster)


def test_a_bar_naming_a_measure_the_host_never_declared_is_refused_at_profile_construction() -> None:
    """The cross-check runs where both registries are in hand, so this is the wiring under test.

    ``Bar.measure``'s docstring says it must be a measure the host declares. Before this it was a
    claim with nothing behind it — the kind that stays true only while somebody checks.
    """
    toy = toyhost_profile()
    orphan = Bar(
        behavior="extract_invoice_fields",
        measure="hallucination_rate",
        threshold=0.1,
        higher_is_better=False,
        rationale="a measure this host cannot see",
    )

    with pytest.raises(BarRegistrationError, match="does not declare"):
        replace(toy, bars=BarRegistry([*toy.bars.bars, orphan]))


def test_a_bar_contradicting_its_measures_direction_is_refused_at_profile_construction() -> None:
    """Two copies of one discrete fact stay agreed only while something forces them to.

    ``field_accuracy`` declares ``higher_is_better=True``; a bar claiming otherwise is one of the
    two being wrong, and the descriptor owns the fact.
    """
    toy = toyhost_profile()
    contradicting = Bar(
        behavior="extract_invoice_fields",
        measure="manual_review_rate",
        threshold=0.05,
        higher_is_better=True,
        rationale="asserts the opposite of what the measure declares",
    )

    with pytest.raises(BarRegistrationError, match="the descriptor owns the fact"):
        replace(toy, bars=BarRegistry([*toy.bars.bars, contradicting]))


# ---------------------------------------------------------------------------
# The ratchet proposes, a person adopts
# ---------------------------------------------------------------------------


def test_the_ratchet_proposes_the_measured_baseline_and_registers_nothing() -> None:
    """A proposal is a thing to look at, not a thing that happened.

    The engine can compute what the incumbent configuration measures; what it cannot know is
    whether that number is a standard worth holding. Adoption is a person's, and it is
    structural rather than promised — this registry has no mutation API, so the assertion that
    the registry is unchanged is checking the shape as much as the call.
    """
    toy = toyhost_profile()

    proposal = toy.bars.propose(
        behavior="reconcile_statements",
        measure="field_accuracy",
        observed=0.87,
        measures=toy.measures,
        rationale="the incumbent extractor's measured baseline over the July corpus",
    )

    assert proposal.bar.threshold == 0.87
    assert proposal.bar.higher_is_better is True, "the direction comes from the descriptor, never from the proposer"
    assert not proposal.vacuous
    assert proposal.reason == ""
    assert toy.bars.get("reconcile_statements", "field_accuracy") is None, "a proposal must not register itself"


def test_a_baseline_nothing_could_fail_is_flagged_as_a_vacuous_seed() -> None:
    """Never ship worse than something already broken, stated in checkable terms.

    An incumbent bottomed out at its measure's permissive extreme proposes a bar every value
    the measure can take already clears. That records the current state as the standard instead
    of setting one, and the flag is what stops it being adopted by a reader skimming a number.
    """
    toy = toyhost_profile()

    floored = toy.bars.propose(
        behavior="reconcile_statements",
        measure="field_accuracy",
        observed=0.0,
        measures=toy.measures,
        rationale="the incumbent is failing outright",
    )
    assert floored.vacuous
    assert floored.bar.vacuous_seed, "the flag rides on the bar, so it survives adoption"
    assert "cleared by every value" in floored.reason

    # The same vacuity from the other end, because a lower-is-better measure's permissive
    # extreme is its CEILING — a ratchet that only ever saw one direction would pass this while
    # proposing "escalate to a human at most every single time", which nothing can fail.
    ceilinged = toy.bars.propose(
        behavior="reconcile_statements",
        measure="manual_review_rate",
        observed=1.0,
        measures=toy.measures,
        rationale="the incumbent escalates everything",
    )
    assert ceilinged.vacuous

    # And the strictest bar a lower-is-better measure can have — at its FLOOR — discriminates: every value above
    # 0.0 fails it. A ratchet that read every measure's floor as its permissive end would flag it vacuous and let
    # the ceiling case above pass anyway, since a bar at the ceiling also clears the floor.
    strictest = toy.bars.propose(
        behavior="reconcile_statements",
        measure="manual_review_rate",
        observed=0.0,
        measures=toy.measures,
        rationale="the incumbent escalates nothing",
    )
    assert not strictest.vacuous and strictest.reason == ""

    # An UNBOUNDED measure cannot be judged this way and is not flagged — `p95_extract_ms`
    # declares no range, so there is no permissive extreme to sit at. Stated rather than left
    # implicit: silence here is "cannot tell", not "discriminates".
    unbounded = toy.bars.propose(
        behavior="reconcile_statements",
        measure="p95_extract_ms",
        observed=60_000.0,
        measures=toy.measures,
        rationale="the incumbent times out",
    )
    assert not unbounded.vacuous


def test_a_seed_that_would_loosen_a_registered_bar_is_flagged_rather_than_adopted() -> None:
    """A ratchet that can turn the other way is not a ratchet.

    ``check_override`` refuses a looser CAMPAIGN bar; this is the other door — a seed arriving
    from a measurement rather than from an author, which is exactly the arrival nobody scrutinises.
    """
    toy = toyhost_profile()

    slipped = toy.bars.propose(
        behavior="extract_invoice_fields",
        measure="field_accuracy",
        observed=0.80,
        measures=toy.measures,
        rationale="what the incumbent measures today",
    )

    assert slipped.vacuous
    assert "does not tighten" in slipped.reason
    incumbent = toy.bars.get("extract_invoice_fields", "field_accuracy")
    assert incumbent is not None and incumbent.threshold == 0.92, "the incumbent stands"

    # And a genuine tightening is not flagged, or the flag would mean nothing.
    tightened = toy.bars.propose(
        behavior="extract_invoice_fields",
        measure="field_accuracy",
        observed=0.95,
        measures=toy.measures,
        rationale="the incumbent improved",
    )
    assert not tightened.vacuous


def test_a_proposal_on_a_measure_the_host_cannot_see_or_cannot_rank_is_refused() -> None:
    """A bar nobody can check is worse than no bar: it reads as a standard and enforces nothing."""
    toy = toyhost_profile()

    with pytest.raises(BarRegistrationError, match="does not declare it"):
        toy.bars.propose(
            behavior="extract_invoice_fields",
            measure="hallucination_rate",
            observed=0.1,
            measures=toy.measures,
            rationale="a measure this host cannot see",
        )

    # A measure with no better direction has no notion of clearing at all — a coordinate, a
    # condition or a raw count. Proposing a bar on one invents an ordering the host declined.
    # Declared here rather than borrowed from the fixture, which has no such measure: reaching
    # into the registry for "whichever one happens to be unranked" would make this test pass
    # for the wrong reason the day one is added.
    unranked = MeasureRegistry(
        [
            MetricDescriptor(
                name="page_index",
                reader_name="Page index",
                data_type="numeric",
                family="mechanical",
                transferability_class="mechanical",
                attribution_scope="end_to_end",
                description="Which page of the document a field came from — a coordinate, not a score.",
            )
        ]
    )
    with pytest.raises(BarRegistrationError, match="no better direction"):
        toy.bars.propose(
            behavior="extract_invoice_fields",
            measure="page_index",
            observed=1.0,
            measures=unranked,
            rationale="no such thing as clearing this",
        )


def test_a_registry_declaration_that_cannot_answer_a_lookup_is_refused_at_construction() -> None:
    """The two defects `BarRegistry.__init__` reports, neither of which any test reached.

    A duplicated ``(behavior, measure)`` means one bar shadows the other and a lookup silently
    returns whichever was declared second — a standard nobody chose. A blank rationale means a
    threshold that can only be obeyed, which is the whole reason the field is not optional.
    Both are reported together, because an author fixing one wants to see the other.
    """
    shadowed = (
        Bar(behavior="b", measure="m", threshold=0.9, higher_is_better=True, rationale="first"),
        Bar(behavior="b", measure="m", threshold=0.5, higher_is_better=True, rationale="second"),
    )
    with pytest.raises(BarRegistrationError, match="declared twice"):
        BarRegistry(shadowed)

    with pytest.raises(BarRegistrationError, match="states no rationale"):
        BarRegistry([Bar(behavior="b", measure="m", threshold=0.9, higher_is_better=True, rationale="   ")])

    # A host with no standards yet is a well-formed empty registry, not a defect — asserted so
    # the checks above cannot be tightened into refusing a host that registers no bars.
    assert BarRegistry().bars == ()


def test_a_proposal_with_no_rationale_is_refused_like_a_registered_bar_with_none() -> None:
    """The ratchet does not get to skip the rule registration enforces.

    A proposal is a bar a person is being asked to adopt, and one arriving with no reason is the
    hardest kind to argue with — it looks like arithmetic. Refusing here keeps the seed at the
    same bar as a hand-authored one rather than one rung below it.
    """
    toy = toyhost_profile()

    with pytest.raises(BarRegistrationError, match="states no rationale"):
        toy.bars.propose(
            behavior="reconcile_statements",
            measure="field_accuracy",
            observed=0.87,
            measures=toy.measures,
            rationale="  ",
        )


#: Kinds shipped INSIDE the package whose payloads are a schema they define themselves, each key
#: a constant they own and written by a function they own: ``{module: ((key constant, writer), ...)}``.
#: A separate lane from the adapter tree's exemption because it is a different claim. An adapter
#: reads a HOST's shape, which is what the adapter is for; a module here reads no host's shape at
#: all — every key it reads is its own, so the engine learns nothing about any host. A module may
#: own more than one key when it writes more than one payload (a run's and a test case's are two
#: different objects); each is registered with its own writer. Admission is checked structurally by
#: :func:`test_a_self_keyed_payload_reader_reads_only_the_key_it_writes`.
_SELF_KEYED_PAYLOAD_READERS: dict[str, tuple[tuple[str, str], ...]] = {
    # The judge kind's case is a frozen output, criterion and labels (JudgeCase, #628), defined, written and read
    # in this one module; the kind and the freeze in run/judge_kind.py go through its writer and reader.
    "kernel/judge_cases.py": (("JUDGE_CASE_KEY", "judge_case_payload"),),
    # The report writer's case is a frozen report snapshot and the notes it withholds (WriterCase), defined, written and
    # read in this one module; the bank mints through its writer and the kind reads through its reader.
    "ops/report_writer/writer_kind.py": (("WRITER_CASE_KEY", "writer_case_payload"),),
    # An eval's kind hands the runner the caller's case, which the eval stored under its own key
    # in this module, beside a classifier's expected label under another of its own; the payload is this
    # module's schema, not a host's. Separately, a comparison's plainly named arm states its name on
    # its RUN's payload under the module's arm key, which the module's own arm-lever reader reads back:
    # the run payload is not the case payload, so the arm is not nested under the case key.
    "quick/ran.py": (("RAN_KEY", "ran_payload"),),
    "quick/one_call.py": (("_CASE_KEY", "_case_payload"), ("_ARM_PAYLOAD_KEY", "_arm_payload")),
    # A world run's kind seeds each cell from the starting state the eval stored beside the case, under
    # the world module's own key, which that module writes and reads.
    "quick/world.py": (("SEED_KEY", "world_case_payload"),),
}


def _host_payload_reads(tree: ast.AST) -> list[ast.AST]:
    """Every attribute or subscript access to ``host_payload`` in a parsed module.

    :param tree: The parsed module.
    :ptype tree: ast.AST
    :return: The reaching nodes.
    :rtype: list[ast.AST]
    """
    return [
        node
        for node in ast.walk(tree)
        if (isinstance(node, ast.Attribute) and node.attr == "host_payload")
        or (
            isinstance(node, ast.Subscript)
            and isinstance(node.slice, ast.Constant)
            and node.slice.value == "host_payload"
        )
    ]


def _self_keyed_violations(source: str, keys: tuple[tuple[str, str], ...]) -> list[str]:
    """Why a module does NOT qualify as a self-keyed payload reader; empty when it does.

    Three conditions: each key is a module-level string constant; its writer returns a dict
    literal keyed by that constant; and every function reading ``host_payload`` names one of the
    module's constants and reads nothing by a string literal (subscript or ``.get``) — so the
    only keys it can reach are its own.

    :param source: The module's source.
    :ptype source: str
    :param keys: The module's ``(key constant, writer)`` pairs: each constant naming a payload key it
        owns, and the function that writes that payload.
    :ptype keys: tuple[tuple[str, str], ...]
    :return: The failed conditions, as sentences.
    :rtype: list[str]
    """
    tree = ast.parse(source)
    problems: list[str] = []
    assigned = {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    for key_constant, writer in keys:
        if key_constant not in assigned:
            problems.append(f"{key_constant} is not a module-level string constant")
        keyed = any(
            isinstance(ret.value, ast.Dict)
            and any(isinstance(k, ast.Name) and k.id == key_constant for k in ret.value.keys)
            for f in functions
            if f.name == writer
            for ret in ast.walk(f)
            if isinstance(ret, ast.Return) and ret.value is not None
        )
        if not keyed:
            problems.append(f"{writer} does not return a dict keyed by {key_constant}")
    owned = {key_constant for key_constant, _writer in keys}
    for function in functions:
        if not _host_payload_reads(function):
            continue
        names = {node.id for node in ast.walk(function) if isinstance(node, ast.Name)}
        if not owned & names:
            problems.append(f"{function.name} reads host_payload without naming any of {sorted(owned)}")
        literal = [
            node.slice.value
            for node in ast.walk(function)
            if isinstance(node, ast.Subscript)
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
        ] + [
            node.args[0].value
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ]
        if literal:
            problems.append(f"{function.name} reads by string literal(s) {literal}, a key it does not own")
    return problems


def test_a_self_keyed_payload_reader_reads_only_the_key_it_writes() -> None:
    """Admission to ``_SELF_KEYED_PAYLOAD_READERS`` is a property of the module, checked here.

    Both directions on one module: the registered file qualifies, and the same file with one
    foreign-key read added — by subscript or by ``.get`` — does not, so the check cannot be
    satisfied by a register entry alone.
    """
    for relative, keys in _SELF_KEYED_PAYLOAD_READERS.items():
        source = (_EVAL_ROOT / relative).read_text()
        assert _self_keyed_violations(source, keys) == [], relative
        assert _host_payload_reads(ast.parse(source)), f"{relative} reads no host_payload — drop it from the register"
        for reach in ('case.host_payload["someone_elses_key"]', 'case.host_payload.get("someone_elses_key")'):
            foreign = source + f"\n\ndef _peek(case):\n    return {reach}\n"
            assert _self_keyed_violations(foreign, keys), (
                f"{relative}: a read of a key the module does not own was admitted ({reach})"
            )


def test_no_engine_module_reaches_into_the_hosts_opaque_payload() -> None:
    """``EvalRun.host_payload`` is opaque, and opacity is a gate rather than a promise.

    The field exists because ``subject_snapshot`` holds content hashes and structurally cannot
    carry the rich object three host consumers need — a live subject to instantiate, a subject to
    render into a judge prompt, one to show an operator in a diff. That is a real seam, and the
    cost of it is stated in the design: an opaque field is a rule the engine must be *held* to,
    not merely told. This is the holding.

    **What counts as a reach is attribute or subscript access, not the identifier.** Passing the
    payload along as a whole — ``EvalRun(host_payload=…)`` at the launch seam — never learns a key
    inside it and is the seam working; so is prose describing the field. Reading ``run.host_payload``
    is the thing that would make the engine depend on a host's shape, and it is what this catches.

    ``adapters`` is exempt for the reason it is exempt from the import gate: reaching the host is
    the whole of what it is for. A host's ``CandidateKind`` lives on the adapter side, and a
    kind is the one thing that MUST read its own host's
    payload: its factory is built from the run's, and ``invoke`` takes a test case carrying one.

    **A kind whose payload is its own schema is exempt through a second, separate lane**,
    ``_SELF_KEYED_PAYLOAD_READERS``: it reads no host's shape, so it is not what this gate
    guards against, and its admission is checked structurally rather than taken on the entry.
    """
    exempt_files = set(_SELF_KEYED_PAYLOAD_READERS)
    offenders: list[str] = []
    for path in sorted(_EVAL_ROOT.rglob("*.py")):
        relative = path.relative_to(_EVAL_ROOT)
        if relative.parts[0] == "adapters" or relative.as_posix() in exempt_files:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            reached = (isinstance(node, ast.Attribute) and node.attr == "host_payload") or (
                isinstance(node, ast.Subscript)
                and isinstance(node.slice, ast.Constant)
                and node.slice.value == "host_payload"
            )
            if reached:
                assert isinstance(node, ast.Attribute | ast.Subscript)
                offenders.append(f"{relative.as_posix()}:{node.lineno}")

    assert offenders == [], (
        "the engine reached into the host's opaque payload — the one thing the field's existence is "
        "conditional on it never doing: " + ", ".join(offenders)
    )


def test_a_host_that_declares_levers_and_wires_no_reader_is_refused_rather_than_keyed_without_them() -> None:
    """No reader for levers the host declares is the forgotten-reader merge, so it is refused.

    The engine resolves the candidate model, the candidate kind and every kind contract's levers
    itself, so a key can always be derived — and a key derived WITHOUT the host's own levers would
    pool runs that differ on them. The unwired profile is built here rather than taken from the
    fixture, because a host that has not wired one is a state every new host passes through.
    """
    unwired = replace(toyhost_profile(), variant_levers=None)

    with pytest.raises(LeverCoordinateError, match="chunk_tokens"):
        derive_variant_identity(run=toyhost_observation(chunk_tokens=256), profile=unwired)


def test_a_host_with_no_levers_of_its_own_needs_no_reader() -> None:
    """The engine's half of the map is the whole map when the host declares nothing beyond it."""
    bare = HostProfile(host_id="bare", host_sweepables=SHARED_CORE, measures=MeasureRegistry(()))
    observed = toyhost_observation(chunk_tokens=256)
    componentless = observed.model_copy(
        update={"subject_snapshot": observed.subject_snapshot.model_copy(update={"components": {}})}
    )

    identity = derive_variant_identity(run=componentless, profile=bare)

    assert set(identity.levers) == {CANDIDATE_MODEL_LEVER, CANDIDATE_KIND_LEVER}
    assert identity.variant_key


def test_a_subject_component_no_lever_carries_is_refused() -> None:
    """A component is what the subject IS; one the key does not carry pools two subjects that differ in it.

    The probe the refusal answers: two subjects differing only in a component (a prompt, by content) took one
    variant key. Both directions on one fixture: carried by its lever, two prompts are two variants.
    """
    bare = HostProfile(host_id="bare", host_sweepables=SHARED_CORE, measures=MeasureRegistry(()))
    observed = toyhost_observation(chunk_tokens=256)

    with pytest.raises(LeverCoordinateError, match="subject component.s. extraction_prompt that no variant lever"):
        derive_variant_identity(run=observed, profile=bare)

    toy = toyhost_profile()
    edited = observed.model_copy(
        update={
            "subject_snapshot": observed.subject_snapshot.model_copy(
                update={
                    "components": {
                        "extraction_prompt": SweepableValue.of(
                            "pull only the totals", display="extraction prompt, rev 4"
                        )
                    }
                }
            )
        }
    )
    assert (
        derive_variant_identity(run=observed, profile=toy).variant_key
        != derive_variant_identity(run=edited, profile=toy).variant_key
    )
    # A lever of the component's name resolved to something other than the component is not carrying it.
    assert toy.variant_levers is not None
    own = toy.variant_levers
    elsewhere = replace(toy, variant_levers=lambda run: {**own(run), "extraction_prompt": _A_LEVEL})
    with pytest.raises(LeverCoordinateError, match="extraction_prompt that no variant lever carries as itself"):
        derive_variant_identity(run=observed, profile=elsewhere)


@pytest.mark.parametrize("engine_lever", [CANDIDATE_MODEL_LEVER, CANDIDATE_KIND_LEVER, "extractor.page_limit"])
def test_a_reader_that_resolves_a_lever_the_engine_resolves_is_refused(engine_lever: str) -> None:
    """Two writers of one coordinate are two places to disagree; the engine's is the only one."""
    toy = toyhost_profile()
    assert toy.variant_levers is not None
    own = toy.variant_levers
    second_writer = replace(toy, variant_levers=lambda run: {**own(run), engine_lever: _A_LEVEL})

    with pytest.raises(LeverCoordinateError, match=f"resolves itself: {engine_lever}"):
        derive_variant_identity(run=toyhost_observation(chunk_tokens=256), profile=second_writer)
    assert derive_variant_identity(run=toyhost_observation(chunk_tokens=256), profile=toy).variant_key


def test_a_lever_map_naming_an_axis_the_registry_never_declared_is_refused() -> None:
    """The check that makes the registry the single authority for what a lever is.

    Without it a host could put an axis into the variant key that it never registered, and no
    reader of the registry could tell — which is the two-lists-one-truth drift the sweepables
    module exists to make unexpressible, reappearing one layer up. The refusal names the axis and
    what the host did declare, because a host debugging this needs both halves.
    """
    rogue = replace(toyhost_profile(), variant_levers=lambda _run: {"a_lever_nobody_declared": _A_LEVEL})

    with pytest.raises(LeverCoordinateError, match="a_lever_nobody_declared"):
        derive_variant_identity(run=toyhost_observation(chunk_tokens=256), profile=rogue)


def test_the_refusal_names_what_the_host_did_declare_so_a_typo_is_visible() -> None:
    """A refusal that only says "not registered" makes a misspelling look like a missing feature."""
    rogue = replace(toyhost_profile(), variant_levers=lambda _run: {"chunk_token": _A_LEVEL})

    with pytest.raises(LeverCoordinateError) as caught:
        derive_variant_identity(run=toyhost_observation(chunk_tokens=256), profile=rogue)

    assert "chunk_tokens" in str(caught.value), "the registered name it was nearly spelled as must be in reach"


def test_a_declared_lever_the_host_forgets_to_resolve_is_refused() -> None:
    """The direction that produces a wrong MERGE, which is the one nothing downstream can undo.

    A lever missing from the map contributes no coordinate and moves no `IDENTITY_VERSION`, so two
    observations differing only on it come to share a key. That is worse than a wrong split: a
    split can be spotted and merged by a reader, a merge is invisible and pools measurements that
    were never repetitions of one condition.
    """
    one_of_several = replace(toyhost_profile(), variant_levers=lambda _run: {"chunk_tokens": _A_LEVEL})

    with pytest.raises(LeverCoordinateError, match="retriever_top_k"):
        derive_variant_identity(run=toyhost_observation(chunk_tokens=256), profile=one_of_several)


def test_a_lever_that_declares_why_it_carries_no_coordinate_may_be_omitted() -> None:
    """The intended omission is DATA, so it is distinguishable from the forgotten one.

    A tool-config overlay is the motivating case: it determines identity entirely through the
    resolved configuration it produces, and a coordinate beside that one would split two runs that
    resolved alike. While that reasoning lived only in a comment, the next lever whose reader was
    simply forgotten looked exactly like it.
    """
    waived = replace(
        toyhost_profile(),
        host_sweepables=SweepableRegistry(
            [
                replace(declaration, no_own_coordinate="carried through another axis")
                if declaration.role == "lever"
                else declaration
                for declaration in toyhost_profile().host_sweepables.declarations
            ],
            roles=toyhost_profile().host_sweepables.roles,
        ),
        variant_levers=lambda run: {
            "chunk_tokens": _A_LEVEL,
            "extraction_prompt": run.subject_snapshot.components["extraction_prompt"],
        },
    )

    identity = derive_variant_identity(run=toyhost_observation(chunk_tokens=256), profile=waived)

    assert identity.variant_key
    assert "retriever_top_k" not in identity.levers, "the waived lever was omitted, not resolved"


def test_registering_a_lever_is_what_admits_it_to_the_variant_key() -> None:
    """The registry is the gate, and this is the other side of the refusal above.

    An axis the host resolves but never declared is refused; declaring it is the whole of what
    makes it admissible. Asserted as a pair so the check cannot degrade into "refuse everything",
    which would pass the refusal test on its own.
    """
    resolved = {name: _A_LEVEL for name in _TOYHOST_OWN_LEVERS} | {"a_new_axis": _A_LEVEL}
    resolves_one_extra = replace(
        toyhost_profile(),
        variant_levers=lambda run: (
            resolved | {"extraction_prompt": run.subject_snapshot.components["extraction_prompt"]}
        ),
    )

    with pytest.raises(LeverCoordinateError, match="a_new_axis"):
        derive_variant_identity(run=toyhost_observation(chunk_tokens=256), profile=resolves_one_extra)

    declared = replace(
        resolves_one_extra,
        host_sweepables=toyhost_profile().host_sweepables.extend(
            [
                Sweepable(
                    name="a_new_axis",
                    role="lever",
                    reader_name="a new axis",
                    read=lambda _run, _results: None,
                    reader_prose="a newly swept knob",
                )
            ]
        ),
    )

    assert derive_variant_identity(run=toyhost_observation(chunk_tokens=256), profile=declared).variant_key


def _with_an_open_family() -> HostProfile:
    """The toy host plus one open family that recognises its own members.

    Built by extending rather than by editing the fixture: an open lever set is a shape a host
    MAY have, not one every host has, and the toy host proving the engine cannot tell two hosts
    apart is a separate claim that must not acquire this one.
    """
    toy = toyhost_profile()
    return replace(
        toy,
        host_sweepables=toy.host_sweepables.extend(
            [
                Sweepable(
                    name="overlay_bag",
                    role="lever",
                    member_reader_name=str,
                    read=lambda _run, _results: {},
                    reader_prose="one lever per key the launch overlaid",
                    open_family="an operator may reach any key, so the member names are whatever a campaign asked for",
                    owns_member=lambda name: name.startswith("overlay."),
                )
            ]
        ),
    )


def test_controllable_refuses_a_family_container_and_admits_the_member_it_sends_you_to() -> None:
    """The authoring gate's two halves, which disagreed with each other and with its own message.

    The container was ACCEPTED — ``sweepables.get`` sees a family as an ordinary
    ``role == "lever"`` — so a campaign could declare the request rather than the thing that
    moved, and earn a coverage row no lens can resolve a level for. The MEMBER, which is a
    first-class lever, was REFUSED for having no declaration of its own. Both are decided
    here now, and the second assertion is what stops the fix degrading into "refuse both".
    """
    profile = _with_an_open_family()

    container = profile.controllable("overlay_bag")
    member = profile.controllable("overlay.max_items")

    assert container.state == "uncovered", "the container is accepted as an axis again"
    assert "overlay_bag" in container.reason
    assert member.state == "covered", "an ad-hoc member the host recognises is refused again"


def test_controllables_reason_carries_the_same_vocabulary_the_registry_would_offer() -> None:
    """Decision and advice from one source — the property that was false in both directions.

    The gate decided with ``controllable`` and advised with ``lever_names``, which omitted the
    container it accepted AND every member it refused, so an operator picking a name off the
    message could be refused by the same gate on the next call.
    """
    profile = _with_an_open_family()

    reason = profile.controllable("no_such_input_anywhere").reason

    assert profile.sweepables.axis_remedy in reason, "the refusal advises from a list the decision does not read"
    for offered in profile.sweepables.lever_names:
        assert profile.controllable(offered).state == "covered", f"the remedy offers {offered}, which the gate refuses"


def _with_a_coordinate_less_lever_and_a_family_recognising_none() -> HostProfile:
    """The toy host plus a lever with no coordinate of its own and an open family that declares no membership test.

    The two shapes ``declarable_axes`` could most easily disagree with the gate about: a lever the variant key never
    carries a coordinate for (offered, and admitted), and a family whose members the host cannot name (its container
    refused, and none of its members offered).
    """
    toy = toyhost_profile()
    return replace(
        toy,
        host_sweepables=toy.host_sweepables.extend(
            [
                Sweepable(
                    name="probe_depth",
                    role="lever",
                    reader_name="probe depth",
                    read=lambda _run, _results: 7,
                    reader_prose="probe depth",
                    no_own_coordinate="the variant map predates it; every run carries one level of it",
                ),
                Sweepable(
                    name="free_bag",
                    role="lever",
                    member_reader_name=str,
                    read=lambda _run, _results: {},
                    reader_prose="one lever per key the launch overlaid",
                    open_family="a launch may overlay any key, and this host does not say which it recognises",
                ),
            ]
        ),
    )


@pytest.mark.parametrize(
    "build",
    [toyhost_profile, _with_an_open_family, _with_a_coordinate_less_lever_and_a_family_recognising_none],
    ids=["toy host", "a family recognising its members", "a coordinate-less lever and a family recognising none"],
)
def test_every_axis_a_campaign_form_offers_is_one_the_authoring_gate_admits(build: Callable[[], HostProfile]) -> None:
    """``declarable_axes`` is what a host's form offers and ``refuse_as_axis`` is what the gate decides: one registry.

    Every lever offered is admitted; every open family offered is refused by its own name, since its members are the
    axes; and the remedy the form prints is the one the gate's refusals end in.
    """
    profile = build()
    registry = profile.sweepables

    offered = declarable_axes(profile)

    assert offered.host_id == profile.host_id
    assert offered.levers, "a host with no declarable lever offers a form with nothing on it"
    for lever in offered.levers:
        assert registry.refuse_as_axis(lever) is None, f"the form offers {lever}, which the gate refuses"
    assert offered.open_families, "every profile here declares an open family"
    for family in offered.open_families:
        refused = registry.refuse_as_axis(family.name)
        assert refused is not None and "is an open family rather than a knob" in refused, family.name
        assert refused.endswith(registry.axis_remedy)
    assert [family.name for family in offered.open_families] == [family.name for family in registry.open_families]
    assert offered.remedy == registry.axis_remedy


def test_the_form_offers_a_coordinate_less_lever_and_says_a_family_recognises_none_of_its_members() -> None:
    offered = declarable_axes(_with_a_coordinate_less_lever_and_a_family_recognising_none())

    assert "probe_depth" in offered.levers
    recognising = {family.name: family.recognises_members for family in offered.open_families}
    assert recognising["free_bag"] is False
    assert all(recognises for name, recognises in recognising.items() if name != "free_bag")


def test_a_registry_refusal_names_the_host_that_offered_it() -> None:
    """A refusal with no host attached is one you cannot act on once a second host runs.

    Free while one process serves one product — a stack trace says as much — and the reason the
    binding happens at profile construction rather than at registration is that a registry is
    built before any profile exists.
    """
    toy = toyhost_profile()

    with pytest.raises(KeyError, match=TOYHOST_ID):
        toy.measures.merit_axis("a_measure_no_host_declares")


def test_a_registry_two_profiles_carry_names_neither() -> None:
    """A refusal attributed to the wrong host is worse to act on than one attributed to none.

    Two profiles over one registry object is a legitimate construction — a bare profile borrowing
    another's sweepables is how several tests isolate one registry — and last-writer-wins would
    make the message name whichever profile happened to be built second.
    """
    shared = MeasureRegistry(
        [
            MetricDescriptor(
                name="page_index",
                reader_name="Page index",
                data_type="numeric",
                family="mechanical",
                transferability_class="mechanical",
                attribution_scope="end_to_end",
                description="Which page of the document a field came from — a coordinate, not a score.",
            )
        ]
    )
    first = HostProfile(host_id="first", host_sweepables=toyhost_profile().sweepables, measures=shared)
    second = HostProfile(host_id="second", host_sweepables=toyhost_profile().sweepables, measures=shared)

    with pytest.raises(KeyError) as excinfo:
        first.measures.merit_axis("nothing_declares_this")

    message = str(excinfo.value)
    assert "first" not in message and "second" not in message, "one registry, two hosts, and the message picked one"
    assert second.measures is shared


def _refusal_prefix(registry: MeasureRegistry) -> str:
    """The attribution a registry's runtime refusal carries, read off the refusal itself.

    A lookup of a measure the host never declared is a refusal every registry built on
    :class:`~threetears.evals.kernel.host.attribution.HostAttributed` words the same way,
    so the text before the measure's name is exactly the host prefix.
    """
    with pytest.raises(KeyError) as refused:
        registry.merit_axis("never_declared")
    message = str(refused.value.args[0])
    return message[: message.index("never_declared")]


def test_rebinding_the_same_host_keeps_the_attribution(caplog: pytest.LogCaptureFixture) -> None:
    """One profile rebuilt over one module-level registry is the ordinary case, not a conflict.

    Regression: the first draft captured `self._host_ids and ...`, which evaluates to the SET
    OBJECT when the set is empty — a live reference the next line's `.add()` then mutated, so an
    empty set turned truthy and every registry announced a dropped attribution on its FIRST bind.
    The prefix survived; the warning was pure noise and would have trained a reader to ignore it.
    """
    import logging

    registry = MeasureRegistry([])
    with caplog.at_level(logging.WARNING, logger="threetears.evals.kernel.host.attribution"):
        registry.bind_host("first-host")
        assert _refusal_prefix(registry) == "host 'first-host': "

        registry.bind_host("first-host")

    assert _refusal_prefix(registry) == "host 'first-host': ", (
        "a repeated bind of the SAME host dropped the attribution"
    )
    assert not [r for r in caplog.records if "more than one host profile" in r.message], (
        "a bind of one host, first or repeated, announced a drop that did not happen"
    )


def test_a_second_host_drops_the_attribution_and_says_so_once(caplog: pytest.LogCaptureFixture) -> None:
    """The drop is announced, because silence makes it indistinguishable from never-bound.

    Those two states want different responses — one is a construction that gave up attribution,
    the other is wiring that never ran — and only one of them is a defect.
    """
    import logging

    registry = MeasureRegistry([])
    registry.bind_host("first-host")
    with caplog.at_level(logging.WARNING, logger="threetears.evals.kernel.host.attribution"):
        registry.bind_host("toyhost")
        registry.bind_host("thirdhost")

    assert _refusal_prefix(registry) == "", "two profiles bound it and its refusals still name one of them"
    announcements = [r for r in caplog.records if "more than one host profile" in r.message]
    assert len(announcements) == 1, f"the drop was announced {len(announcements)} times, not once"


# --- a host measure may not take a core measure's name ---------------------------------------------


def _host_measure(name: str) -> MetricDescriptor:
    return MetricDescriptor(
        name=name,
        reader_name=f"Host {name}",
        data_type="numeric",
        family="mechanical",
        transferability_class="mechanical",
        attribution_scope="end_to_end",
        description=f"The host's own {name}, which means something other than the core's.",
        higher_is_better=True,
        value_range=(0.0, 100.0),
    )


@pytest.mark.parametrize("name", ["cost_usd", "score", "f1", "precision", "mean_score", "n"])
def test_a_host_measure_named_like_a_core_measure_is_refused(name: str) -> None:
    """Every resolver consults the core first, so the host's measure would read as the core's and pool with it."""
    assert name in METRIC_DESCRIPTORS
    with pytest.raises(MeasureRegistrationError, match=f"{name} is one of the engine's core measures"):
        MeasureRegistry([_host_measure(name)])
    with pytest.raises(MeasureRegistrationError, match=f"{name} is one of the engine's core measures"):
        MeasureRegistry([*TOYHOST_MEASURES, _host_measure(name)], families=(TOYHOST_EXTRACTION_FAMILY,))
    renamed = MeasureRegistry([_host_measure(f"host_{name}")])
    assert renamed.names == (f"host_{name}",), "the refusal is of the name, not of the measure"


def test_a_host_measure_declared_with_no_family_is_refused_naming_it() -> None:
    """A report would describe it as a phase timing: milliseconds, lower is better, whatever the host declared."""
    unplaced = _host_measure("host_throughput").model_copy(update={"family": None})

    with pytest.raises(MeasureRegistrationError, match="host_throughput declares no family") as refused:
        MeasureRegistry([unplaced])

    assert "mechanical" in str(refused.value), "the refusal says which family to declare"


def test_a_host_measure_declared_with_neither_family_nor_type_is_refused_too() -> None:
    """Its own words are a declaration; only the engine's answer for a name nobody describes is none."""
    unplaced = _host_measure("host_throughput").model_copy(
        update={"family": None, "data_type": None, "higher_is_better": None, "value_range": None}
    )

    with pytest.raises(MeasureRegistrationError, match="host_throughput declares no family"):
        MeasureRegistry([unplaced])


# --- observed_model_levers names levers this host declares ------------------------------------------


def test_an_observed_model_lever_naming_no_declared_lever_is_refused() -> None:
    """A misspelled key would recover nothing and leave the lever it meant reading unknown, with no error."""
    with pytest.raises(ProfileRegistrationError, match="observed_model_levers for chunk_tokenz, which name no lever"):
        replace(toyhost_profile(), observed_model_levers={"chunk_tokenz": "inner_agent"})


def test_an_observed_model_lever_naming_apparatus_is_refused() -> None:
    """Only a lever has an inherited value a role recovers; the rig is not a knob a launch inherits."""
    with pytest.raises(ProfileRegistrationError, match="ocr_engine_version"):
        replace(toyhost_profile(), observed_model_levers={"ocr_engine_version": "inner_agent"})


def test_an_observed_model_lever_naming_a_fixed_lever_or_an_owned_member_is_admitted() -> None:
    assert replace(toyhost_profile(), observed_model_levers={"chunk_tokens": "inner_agent"}).observed_model_levers
    tunable = toyhost_profile(tunable_retrieval=True)
    assert replace(tunable, observed_model_levers={"retrieval.rerank_depth": "inner_agent"}).observed_model_levers


def test_an_observed_model_lever_recovered_from_no_usage_role_is_refused() -> None:
    """The value names the usage role whose rows record the lever's model; roles are a closed set, so a
    misspelled one would recover nothing and leave the lever reading unknown exactly as a misspelled key does."""
    with pytest.raises(ProfileRegistrationError, match="chunk_tokens from role 'inner_agnt', which is no usage role"):
        replace(toyhost_profile(), observed_model_levers={"chunk_tokens": "inner_agnt"})
