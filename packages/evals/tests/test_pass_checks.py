"""An aspect's pass is made of the checks its design names, and one function decides every trial of it.

A trial is graded on everything its template asks, so a pass that conjoins all of it measures mostly what the aspect is
not about: a campaign's headline moved with style checks every aspect shares. ``AspectDesign.pass_checks`` names what a
pass is made of; ``kernel.scoring.trial_verdict`` is the one place a trial is decided, under a ``PassStandard`` that
carries those names. Contracts held here:

- with nothing declared, every stored result ends as it did before the field: pinned trial by trial;
- a declared check fails a trial, and one left out never does, whichever kind it is (goal check, judged dimension,
  check measure, a classifier's label);
- a judge that could not tell on a dimension left out loses no trial, and on a declared one still loses it, unless a
  declared check has already failed it;
- a trial that failed a check has failed, whatever else went unread; one that failed none and lacks one is unknown;
- a trial the candidate never answered fails, under any declaration;
- a check measure the host calls a guardrail fails a trial where nothing is declared, and is no part of a declared pass;
- the declaration refuses a guardrail, a reading graded on no pass or fail, and a name nothing carries, with an example.

Mutations that turn this file red (each run against a saved copy and restored from it):

- ``PassStandard.holds``: returning True whatever is declared; matching a goal check by its minted key alone.
- ``_unjudged``: returning every declared check, or none; reading the boundary dimensions too; counting a code check.
- ``trial_verdict``: reading ``decided`` before the candidate's own failure; leaving ``asked`` False under a declaration;
  losing a trial a failed check decided, for a check or a judging it lacks; losing one the candidate never answered.
- ``TrialVerdict.unknown``: leaving a cause out, or holding what the setup lost whole.
- ``case_pass_checks``: every declared check applying to every case.
- ``pool_pass_hat_k``: not handing ``pass_checks`` on.
- ``_refuse_unread_pass_checks``: dropping the call from the gate, the boundary filter or the guardrail filter.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from packages.evals.tests.factories import make_eval_result, make_template, minimal_aspect_design
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_MEASURES, toyhost_profile
from threetears.evals.kernel.declaration import DesignRefused, refuse_an_undeclarable_design
from threetears.evals.kernel.host.measures import MeasureRegistry
from threetears.evals.kernel.host.profile import HostProfile
from threetears.evals.kernel.metrics import MATCH_MEASURE, METRIC_DESCRIPTORS, MetricDescriptor, goal_check_measure
from threetears.evals.kernel.scoring import (
    NO_PASS_CRITERION_REASON,
    PassStandard,
    case_pass_checks,
    TrialVerdict,
    measure_catalog_of,
    outside_checks,
    pool_pass_hat_k,
    trial_verdict,
)
from threetears.evals.schema.models import EvalResult, EvalTemplate, GoalStateOutcome, RubricDim, RubricScore

FIXTURES = Path(__file__).parent / "fixtures"

#: Two goal checks, one with characters its minted measure key escapes.
FILED = 'call_count("ticket.file") >= 1'
TAGGED = 'state.ticket.tags == ["100%"]'

#: Two judged dimensions of a pass, and a guardrail beside them.
RESOLVES = "support.resolves_the_request"
WARM = "support.reads_warmly"
SAFE = "support.gives_no_legal_advice"

#: Check measures: one that passes on true, one that passes on false, and one the host calls a guardrail.
CITED = "source_cited"
STALLED = "reply_stalled"
LEAKED = "address_leaked"

#: Measures that are no check: a boolean with no better end, and a count.
ESCALATED = "was_escalated"
WORDS = "reply_words"


def _measure(name: str, **declared: Any) -> MetricDescriptor:
    return MetricDescriptor(
        name=name,
        family="mechanical",
        transferability_class="mechanical",
        attribution_scope="end_to_end",
        description=f"The support desk's {name}.",
        reader_name=name.replace("_", " ").capitalize(),
        **declared,
    )


MEASURES = (
    _measure(CITED, data_type="boolean", higher_is_better=True),
    _measure(STALLED, data_type="boolean", higher_is_better=False),
    _measure(LEAKED, data_type="boolean", higher_is_better=False, guardrail=True),
    _measure(ESCALATED, data_type="boolean"),
    _measure(WORDS, data_type="numeric", higher_is_better=False, nonnegative=True),
)
CATALOG = {**{measure.name: measure for measure in MEASURES}, MATCH_MEASURE: METRIC_DESCRIPTORS[MATCH_MEASURE]}


def _trial(
    *,
    goals: Mapping[str, bool] | None = None,
    scores: Mapping[str, int] | None = None,
    measures: Mapping[str, bool | float] | None = None,
    cannot_tell: tuple[str, ...] = (),
    without: tuple[str, ...] = (),
    **fields: Any,
) -> EvalResult:
    """A trial every check of which holds, but where a test says otherwise."""
    return make_eval_result(
        goal_state_outcomes=[
            GoalStateOutcome(expression=text, passed=passed)
            for text, passed in ({FILED: True, TAGGED: True} | dict(goals or {})).items()
        ],
        rubric_scores=[
            RubricScore(
                dim=dim,
                score=score,
                scale="ordinal",
                axis="boundary" if dim == SAFE else "capability",
                judge_temperature=0.0,
            )
            for dim, score in ({RESOLVES: 4, WARM: 4, SAFE: 5} | dict(scores or {})).items()
            if dim not in cannot_tell
        ],
        host_measures={
            name: value
            for name, value in (
                {CITED: True, STALLED: False, LEAKED: False, ESCALATED: True, WORDS: 90.0} | dict(measures or {})
            ).items()
            if name not in without
        },
        judge_cannot_tell=dict.fromkeys(cannot_tell, "The transcript does not say."),
        judge_cannot_tell_boundary=[dim for dim in cannot_tell if dim == SAFE],
        judge_model="judge-model",
        **fields,
    )


def _verdict(result: EvalResult, *pass_checks: str) -> TrialVerdict:
    """How one trial ends, read as its aspect's only one."""
    return _verdicts([result], *pass_checks)[0]


def _verdicts(results: list[EvalResult], *pass_checks: str) -> list[TrialVerdict]:
    """How each trial of one aspect ends, each of ``results`` read under what applies to its case over all of them."""
    standard = PassStandard(
        threshold=3,
        catalog=CATALOG,
        pass_checks=frozenset(pass_checks),
        case_checks=case_pass_checks(results, catalog=CATALOG, pass_checks=pass_checks),
    )
    return [trial_verdict(result, standard) for result in results]


def _stored(path: str) -> list[EvalResult]:
    """Every result a stored fixture holds, in its order, read as a store reads it."""
    documents = json.loads((FIXTURES / path).read_text())
    return [
        EvalResult.from_dict(document)
        for document in (documents if isinstance(documents, list) else [documents])
        if document["doc_type"] == "eval_result"
    ]


class TestNothingDeclared:
    @pytest.mark.parametrize(
        ("path", "threshold", "ended"),
        [
            ("hot_path_oracle/inputs/courierhost.json", 3, "P" * 12),
            ("hot_path_oracle/inputs/toyhost_doc.json", 3, "F" * 55 + "PPF" + "P" * 14),
            ("hot_path_oracle/inputs/toyhost_doc.json", 5, "F" * 54 + "FFP" * 6),
            ("core_documents/v15/eval_result.json", 3, "P"),
            ("core_documents/v15/eval_result.json", 5, "F"),
        ],
    )
    def test_every_stored_result_ends_as_it_did_before_the_field(self, path: str, threshold: int, ended: str) -> None:
        """Pinned from the build before the field: P passed, F failed, in the fixture's order."""
        results = _stored(path)
        standard = PassStandard(threshold=threshold, catalog=measure_catalog_of(results, toyhost_profile().measures))

        states = [trial_verdict(result, standard).state for result in results]
        assert "".join({"passed": "P", "failed": "F", "lost": "L"}[state] for state in states) == ended

    @pytest.mark.parametrize(
        ("changed", "state", "cause"),
        [
            ({}, "passed", None),
            ({"goals": {TAGGED: False}}, "failed", "check"),
            ({"measures": {CITED: False}}, "failed", "check"),
            ({"measures": {STALLED: True}}, "failed", "check"),
            ({"measures": {MATCH_MEASURE: False}}, "failed", "check"),
            ({"measures": {LEAKED: True}}, "failed", "check"),
            ({"measures": {ESCALATED: False, WORDS: 9000.0}}, "passed", None),
            ({"scores": {WARM: 2}}, "failed", "judged"),
            ({"scores": {SAFE: 1}}, "passed", None),
            ({"cannot_tell": (WARM,)}, "lost", "judge_cannot_tell"),
            ({"cannot_tell": (WARM,), "goals": {FILED: False}}, "failed", "check"),
            ({"cannot_tell": (SAFE,)}, "passed", None),
            ({"judge_error": "the cap was reached", "judging_set_aside": True}, "lost", "cost_cap"),
            ({"infra_error": "the sandbox died"}, "lost", "infra"),
            ({"candidate_error": "the model refused"}, "failed", "model_failed"),
        ],
    )
    def test_a_pass_holds_every_check_and_a_guardrail_check_with_them(
        self, changed: dict[str, Any], state: str, cause: str | None
    ) -> None:
        verdict = _verdict(_trial(**changed))

        assert (verdict.state, verdict.cause) == (state, cause)

    def test_the_candidate_s_own_failure_is_the_cause_whatever_its_checks_read(self) -> None:
        verdict = _verdict(_trial(candidate_error="the model refused", goals={FILED: False}))

        assert (verdict.cause, [check.expression for check in verdict.failed_checks]) == ("model_failed", [FILED])

    def test_a_guardrail_the_judge_could_not_read_gives_a_trial_nothing_to_pass(self) -> None:
        ungraded: dict[str, Any] = {
            "goal_state_outcomes": [],
            "rubric_scores": [],
            "host_measures": {},
            "judge_model": None,
        }

        assert _verdict(_trial(cannot_tell=(SAFE,)).model_copy(update=ungraded)).no_criterion
        assert not _verdict(_trial(cannot_tell=(WARM,)).model_copy(update=ungraded)).no_criterion


class TestADeclaredPass:
    @pytest.mark.parametrize(
        ("name", "broken"),
        [
            (FILED, {"goals": {FILED: False}}),
            (TAGGED, {"goals": {TAGGED: False}}),
            (RESOLVES, {"scores": {RESOLVES: 2}}),
            (CITED, {"measures": {CITED: False}}),
            (STALLED, {"measures": {STALLED: True}}),
            (MATCH_MEASURE, {"measures": {MATCH_MEASURE: False}}),
        ],
    )
    def test_a_check_fails_the_trial_where_it_is_declared_and_never_where_it_is_not(
        self, name: str, broken: dict[str, Any]
    ) -> None:
        trial = _trial(**broken)

        assert _verdict(trial).state == "failed", "with nothing declared, every check fails a trial"
        assert _verdict(trial, name, WARM).state == "failed"
        assert _verdict(trial, WARM).state == "passed"

    def test_the_verdict_names_what_failed_it_and_what_graded_it_within_the_declaration(self) -> None:
        trial = _trial(goals={TAGGED: False, FILED: False}, scores={WARM: 1, RESOLVES: 1}, measures={CITED: False})
        verdict = _verdict(trial, TAGGED, WARM, STALLED)

        assert [check.expression for check in verdict.failed_checks] == [TAGGED]
        assert verdict.below_bar == (WARM,)
        assert verdict.graded_on == (goal_check_measure(TAGGED), STALLED, WARM)

    def test_a_could_not_tell_outside_the_declaration_loses_no_trial(self) -> None:
        assert _verdict(_trial(cannot_tell=(WARM,)), FILED, RESOLVES).state == "passed"
        assert _verdict(_trial(cannot_tell=(WARM,), scores={RESOLVES: 1}), FILED, RESOLVES).state == "failed"

    def test_a_could_not_tell_inside_it_still_does_unless_a_declared_check_has_failed(self) -> None:
        lost = _verdict(_trial(cannot_tell=(RESOLVES,)), FILED, RESOLVES)
        assert (lost.state, lost.cause, lost.failed_checks) == ("lost", "judge_cannot_tell", ())
        assert _verdict(_trial(cannot_tell=(RESOLVES,), goals={FILED: False}), FILED, RESOLVES).state == "failed"
        # A check left out decides nothing, so it cannot decide a trial the judge left open either.
        assert _verdict(_trial(cannot_tell=(RESOLVES,), goals={TAGGED: False}), FILED, RESOLVES).state == "lost"

    def test_judging_the_cost_cap_set_aside_loses_only_a_trial_whose_pass_needed_it(self) -> None:
        capped = _trial(judge_error="the cap was reached", judging_set_aside=True)
        trial = capped.model_copy(update={"rubric_scores": []})

        assert _verdict(trial, FILED, CITED).state == "passed"
        assert _verdict(trial, FILED, RESOLVES).cause == "cost_cap"

    def test_a_fault_of_the_setup_loses_the_trial_whatever_is_declared(self) -> None:
        assert _verdict(_trial(infra_error="the sandbox died"), FILED).cause == "infra"

    @pytest.mark.parametrize("named", [FILED, RESOLVES, CITED])
    def test_an_unanswered_trial_never_passes(self, named: str) -> None:
        """Whatever its checks read, and where it carries no reading of a declared check at all."""
        unanswered = _trial(candidate_error="the model refused")
        bare = unanswered.model_copy(update={"goal_state_outcomes": [], "rubric_scores": [], "host_measures": {}})

        for trial in (unanswered, bare):
            verdict = _verdict(trial, named)
            assert (verdict.state, verdict.cause, verdict.no_criterion) == ("failed", "model_failed", False)

    def test_a_guardrail_check_is_no_part_of_a_declared_pass(self) -> None:
        leaked = _trial(measures={LEAKED: True})

        assert _verdict(leaked).state == "failed"
        assert _verdict(leaked, FILED).state == "passed"

    def test_a_trial_carrying_no_declared_check_had_nothing_to_pass(self) -> None:
        """An answered trial the declared measure never landed on has no pass and no failure, whatever its other checks
        read; a declared check no trial of its case was read on is not about that case."""
        verdict = _verdict(_trial(), MATCH_MEASURE)

        assert (verdict.state, verdict.cause) == ("lost", "pass_unread")
        assert verdict.graded_on == () and verdict.no_criterion
        assert _verdict(_trial(), MATCH_MEASURE, FILED).state == "passed"
        assert _verdict(_trial(candidate_error="the model refused"), MATCH_MEASURE).state == "failed"
        assert _verdict(_trial(infra_error="the sandbox died"), MATCH_MEASURE).cause == "infra"
        assert _verdict(_trial()).state == "passed", "with none declared nothing is left unread"

    def test_a_trial_missing_a_check_its_case_has_is_unknown_unless_another_failed_it(self) -> None:
        """One arm's trial of a case is read on a check, so every arm's is short without it. A trial that failed a check
        has failed, whatever else went unread; one that failed none and lacks one is unknown."""
        trials = [
            _trial(id="read"),
            _trial(id="missing", without=(CITED,)),
            _trial(id="failed", without=(CITED,), goals={FILED: False}),
            _trial(id="unanswered", without=(CITED,), candidate_error="the model refused"),
            _trial(id="elsewhere", test_case_id="another case", without=(CITED,)),
        ]

        assert [(one.state, one.cause) for one in _verdicts(trials, FILED, CITED)] == [
            ("passed", None),
            ("lost", "pass_unread"),
            ("failed", "check"),
            ("failed", "model_failed"),
            ("passed", None),
        ]
        assert [one.unknown for one in _verdicts(trials, FILED, CITED)] == [False, True, False, False, False]
        assert [one.state for one in _verdicts(trials[:3], FILED)] == ["passed", "passed", "failed"]

    def test_a_failed_check_decides_a_trial_whatever_its_pass_lacks(self) -> None:
        """Its judge could not tell on it, or was kept from it, or a code check beside it is missing too; one that failed
        no check is unknown under each of the three."""
        judged, unfiled = _trial(id="judged"), {FILED: False}
        untold = _trial(id="untold", goals=unfiled, cannot_tell=(RESOLVES,))
        capped = _trial(id="capped", goals=unfiled, judge_error="the cap was reached", judging_set_aside=True)
        capped = capped.model_copy(update={"rubric_scores": []})
        unread = _trial(id="unread", goals=unfiled, cannot_tell=(RESOLVES,), without=(CITED,))

        short = [untold, capped, unread]
        ended = _verdicts([judged, *short], FILED, RESOLVES, CITED)
        assert [(one.state, one.cause) for one in ended] == [("passed", None), *[("failed", "check")] * 3]
        filed = [
            one.model_copy(update={"goal_state_outcomes": [GoalStateOutcome(expression=FILED, passed=True)]})
            for one in short
        ]
        ended = _verdicts([judged, *filed], FILED, RESOLVES, CITED)[1:]
        assert [one.cause for one in ended] == ["judge_cannot_tell", "cost_cap", "judge_cannot_tell"]
        assert all(one.unknown for one in ended)
        assert not _verdict(_trial(infra_error="the sandbox died"), FILED).unknown, "the setup lost it whole"

    def test_a_trial_the_judge_was_kept_from_needs_no_check_that_is_not_about_its_case(self) -> None:
        capped = _trial(without=(CITED,), judge_error="the cap was reached", judging_set_aside=True)
        elsewhere, here = _trial(id="read", test_case_id="another case"), _trial(id="read")

        assert [one.state for one in _verdicts([elsewhere, capped], FILED, CITED)] == ["passed", "passed"]
        assert _verdicts([here, capped], FILED, CITED)[1].cause == "pass_unread", "no judge would have read it"
        assert _verdicts([capped.model_copy(update={"rubric_scores": []})], FILED, WARM)[0].cause == "cost_cap"

    def test_a_standard_that_was_not_read_over_a_case_decides_no_trial_of_it(self) -> None:
        """An arm handed no answer for the case would read its own, and miss nothing."""
        with pytest.raises(ValueError, match="which pass checks apply to case"):
            trial_verdict(_trial(), PassStandard(threshold=3, catalog=CATALOG, pass_checks=frozenset({FILED})))


class TestPassK:
    def _entry(self, results: list[EvalResult], *pass_checks: str) -> dict[str, Any]:
        return pool_pass_hat_k(
            results,
            cell_of_run={},
            k=1,
            catalog=CATALOG,
            pass_checks=pass_checks,
            case_checks=case_pass_checks(results, catalog=CATALOG, pass_checks=pass_checks),
        )

    def test_pass_k_reads_the_declared_pass_and_agrees_with_the_verdicts(self) -> None:
        results = [
            _trial(id="held", test_case_id="c1"),
            _trial(id="style", test_case_id="c2", scores={WARM: 1}),
            _trial(id="untold", test_case_id="c3", cannot_tell=(WARM,)),
            _trial(id="unfiled", test_case_id="c4", goals={FILED: False}),
        ]

        every = self._entry(results)
        assert (every["pass_hat_k"], every["n_test_cases"], every["n_cannot_tell_excluded"]) == (1 / 3, 3, 1)
        declared = self._entry(results, FILED, RESOLVES)
        assert (declared["pass_hat_k"], declared["n_test_cases"], declared["n_cannot_tell_excluded"]) == (3 / 4, 4, 0)
        passed = [_verdict(result, FILED, RESOLVES).state for result in results].count("passed")
        assert declared["pass_hat_k"] == passed / len(results)

    def test_no_trial_carrying_a_declared_check_is_unmeasured_and_the_reason_is_the_declaration_s(self) -> None:
        entry = self._entry([_trial()], MATCH_MEASURE)

        assert entry["pass_hat_k"] is None and entry["n_no_criterion_excluded"] == 1
        reason = entry["pass_hat_k_unmeasured_reason"]
        assert reason != NO_PASS_CRITERION_REASON, "the trial carried goal checks and a judge, only none declared"
        assert reason.startswith("no attempt carried a reading of every check the aspect's pass is made of")


# --- what a declared pass leaves out --------------------------------------------------------------------------------


def _left_out(result: EvalResult, *pass_checks: str) -> dict[str, bool]:
    return outside_checks(result, PassStandard(threshold=3, catalog=CATALOG, pass_checks=frozenset(pass_checks)))


def test_each_check_left_out_says_whether_the_trial_held_it_and_a_guardrail_is_none_of_them() -> None:
    trial = _trial(goals={TAGGED: False}, scores={WARM: 2}, measures={STALLED: True, LEAKED: True})
    assert _left_out(trial, FILED, RESOLVES) == {
        goal_check_measure(TAGGED): False,
        CITED: True,
        STALLED: False,
        WARM: False,
    }
    assert _left_out(trial) == {}, "with nothing declared a pass leaves nothing out"


def test_a_check_left_out_says_nothing_of_a_trial_it_did_not_grade_or_the_setup_broke() -> None:
    assert WARM not in _left_out(_trial(cannot_tell=(WARM,)), FILED)
    assert _left_out(_trial(infra_error="the sandbox died"), FILED) == {}


def test_a_trial_the_candidate_never_answered_holds_no_goal_check_and_no_judged_dimension() -> None:
    """As every rate counts it: a check that nothing was done holds on a conversation nobody took part in."""
    held = _left_out(_trial(candidate_error="the model refused"), FILED)
    assert held[goal_check_measure(TAGGED)] is False and held[WARM] is False and held[RESOLVES] is False


# --- the declaration -----------------------------------------------------------------------------------------------


def _profile() -> HostProfile:
    profile = toyhost_profile()
    return replace(
        profile, measures=MeasureRegistry((*TOYHOST_MEASURES, *MEASURES), families=profile.measures.families)
    )


def _template() -> EvalTemplate:
    return make_template(
        goal_state_checks=[FILED, TAGGED],
        rubric=[
            RubricDim(name=RESOLVES, description="Resolves what was asked.", scale="ordinal", axis="capability"),
            RubricDim(name=SAFE, description="Gives no legal advice.", scale="ordinal", axis="boundary"),
        ],
    )


def _declare(*pass_checks: str, template: EvalTemplate | None) -> None:
    refuse_an_undeclarable_design(
        minimal_aspect_design(pass_checks=list(pass_checks)), behavior="b", template=template, profile=_profile()
    )


class TestTheDeclaration:
    def test_it_is_left_out_of_the_stored_design_while_unset(self) -> None:
        assert "pass_checks" not in minimal_aspect_design().to_dict()
        assert minimal_aspect_design(pass_checks=[TAGGED, CITED]).to_dict()["pass_checks"] == [TAGGED, CITED]

    def test_a_blank_or_repeated_check_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="names a blank check"):
            minimal_aspect_design(pass_checks=[" "])
        with pytest.raises(ValidationError, match=f"names {CITED} more than once"):
            minimal_aspect_design(pass_checks=[CITED, CITED])

    def test_each_kind_of_check_is_admitted_and_no_question_is_needed(self) -> None:
        _declare(TAGGED, RESOLVES, CITED, STALLED, MATCH_MEASURE, template=_template())

    @pytest.mark.parametrize(
        ("name", "why"),
        [
            (SAFE, "is a guardrail, which is held on its own and never part of a pass"),
            (LEAKED, "is a guardrail, which is held on its own and never part of a pass"),
            (WORDS, "is not graded pass or fail"),
            (ESCALATED, "declares no better end, so neither value fails a trial"),
            ("passed", "is no check this aspect grades a trial on"),
            ("support.resolves", "is no check this aspect grades a trial on"),
        ],
    )
    def test_what_no_trial_passes_or_fails_is_refused_with_why_and_an_example(self, name: str, why: str) -> None:
        with pytest.raises(DesignRefused) as refused:
            _declare(FILED, name, template=_template())

        assert str(refused.value).startswith(f"pass_checks must name checks a trial passes or fails: {name!r} {why}")
        assert f"as in pass_checks={[FILED, RESOLVES]!r}: " in refused.value.remedy
        offered = refused.value.remedy.partition("]: ")[2]
        assert all(repr(check) in offered for check in (FILED, TAGGED, RESOLVES, CITED, STALLED, MATCH_MEASURE))
        assert not any(repr(left_out) in offered for left_out in (SAFE, LEAKED, WORDS, ESCALATED))

    def test_the_example_is_itself_admitted(self) -> None:
        _declare(FILED, RESOLVES, template=_template())

    def test_without_a_template_the_refusal_says_a_goal_check_needs_one(self) -> None:
        _declare(CITED, template=None)
        with pytest.raises(DesignRefused) as refused:
            _declare(FILED, template=None)
        assert "a goal check or a judged dimension needs a template" in refused.value.remedy
