"""A small comparison gets a fair read (owner ruling, 2026-11-17; the case for it, ``.prawduct/smalln-report.md``).

A quick-path comparison whose question is asked is decided on the question's own reading, its first grader's, alone:

- a yes/no reading is read by the bet on which way each case falls, both ways evenly whatever the question asks (owner
  ruling, 2026-12-24: better or worse is said only when it is more than luck), and a score by the mixture bet, staked
  nine tenths toward the better side the question asks about;
- the primary is tested at α, with no correction across readings, and every other reading is secondary: shown with its
  estimate, interval and evidence, and decided on nothing;
- the overall pass rate of an eval whose one check is its pass rate is that check, so it is not tested twice.

Every bet-read contrast carries graded evidence: the e-value its bets hold now on each side, said weak, moderate or
strong. The printed lead says where the arm stands, its estimate, the interval and that evidence, never "cannot tell
apart".

Held here, through ``Eval.run``: the three first lines at eight cases (all wins, an effect near 0.3, none) and the
family behind them; the interval that is not drawn where every case moved alike, and comes back with the first that
does not; a yes/no question with no lean, a gate's among them; a question whose reading the bet cannot read, untested; a
question set after the results, which says so; a decision that says when it was made; and a smoke check that a few
newcomers under the null read, through the product, as the restatement over the bet alone reads them
(``null_newcomers.py``).

The claims under the null are the statistics certification's (``stats_certificate.py``), each on its Clopper-Pearson 95%
bound: under two nulls (pass/fail once a case; the on-ramp's shape, apps as cases with three trials and an arm-by-app
spread), a single read at twelve cases and a comparison continued to five reads, each add sized from the reading,
separate at most α; under those continuations the evidence on either side ever reaches 10 at most one time in ten
(Ville); a gate, and a question set after each read and pointed at the leader, continued the same way, separate at most
α. Versions that differ case by case and whose mean difference is zero (:data:`~packages.evals.tests.null_newcomers.Null`'s
"skewed") are no null of the yes/no bet's: it bets on which way each case falls, and they do not behave alike. ``test_stats_guards.py`` holds the fast guards that
fail for a wrong formula, and ``docs/testing.md`` says when to run the simulations.
"""

from __future__ import annotations

import random
import threading
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pytest

from threetears.evals import Eval, Result, grader
from threetears.evals.analysis import AnalysisContextBundle, ComparisonFamily, assemble_context_bundle
from threetears.evals.analysis.campaigns import get_campaign
from threetears.evals.analysis.stats import (
    DECLARED_DIRECTION_SHARE,
    EVIDENCE_STEPS,
    SIGNIFICANCE_ALPHA,
    bet_evidence,
    bounded_separation_p,
    exact_rate_interval,
)
from threetears.evals.analysis.bundle.comparisons import LATE_QUESTION_SENTENCE, LATE_YES_NO_QUESTION_SENTENCE
from threetears.evals.analysis.style import evidence_grade
from threetears.evals.storage import InMemoryDocumentStore

from packages.evals.tests.null_newcomers import (
    Asks,
    Null,
    came_to,
    same_reads,
    small_continued,
    small_continued_product,
    small_covers,
    small_covers_product,
    small_once,
    small_once_product,
)
from packages.evals.tests.off_loop import off_loop

#: The pass rate's range, which the per-case shares and their differences are read on.
_RATE = (0.0, 1.0)

#: A plain runner may be called from several threads at once, one per repeat in flight: each call takes its number
#: under this lock, so no two repeats of a case read the same call and every seeded draw is the one its count names.
_COUNTING = threading.Lock()

#: The question every comparison here asks, so its first grader is the primary.
_QUESTION = "Does v2 pass more often than v1?"


# --- the bet ---------------------------------------------------------------------------------------------------------


def test_all_wins_decide_from_six_cases_and_the_tilt_costs_a_tenth_of_the_capital() -> None:
    """The bet a score is read by. Every case a win: the even hedge reads p 0.0271 at eight cases and the declared direction's 0.0150, which is
    1/0.9 of the one-sided bet's 0.0135; the declared direction decides from six cases (0.0471), where the even, evenly
    weighted hedge needed ten. The upward evidence at eight is the one-sided capital, 74."""
    for n, even, tilted in ((6, 0.0847, 0.0471), (8, 0.0271, 0.0150), (10, 0.0084, 0.0047)):
        control, arm = [0.0] * n, [1.0] * n
        assert bounded_separation_p(control, arm, paired=True, value_range=_RATE, mixture=True) == pytest.approx(
            even, abs=5e-5
        )
        assert bounded_separation_p(
            control, arm, paired=True, value_range=_RATE, mixture=True, toward=DECLARED_DIRECTION_SHARE
        ) == pytest.approx(tilted, abs=5e-5)
    evidence = bet_evidence([0.0] * 8, [1.0] * 8, value_range=_RATE)
    assert evidence is not None
    assert evidence[0] == pytest.approx(73.83, abs=0.01) and evidence[1] < 0.05
    assert DECLARED_DIRECTION_SHARE * evidence[0] >= 1 / SIGNIFICANCE_ALPHA


def test_a_declared_direction_is_a_share_of_the_mixture_s_capital() -> None:
    with pytest.raises(ValueError, match="strictly between 0 and 1"):
        bounded_separation_p([0.0, 1.0], [1.0, 1.0], paired=True, value_range=_RATE, mixture=True, toward=1.0)
    with pytest.raises(ValueError, match="with mixture"):
        bounded_separation_p([0.0, 1.0], [1.0, 1.0], paired=True, value_range=_RATE, toward=0.9)


def test_the_evidence_is_graded_in_one_owner_s_words_at_three_and_ten() -> None:
    assert EVIDENCE_STEPS == (3.0, 10.0)
    assert [evidence_grade(e) for e in (0.2, 2.99, 3.0, 9.99, 10.0, 1e6)] == [
        "weak",
        "weak",
        "moderate",
        "moderate",
        "strong",
        "strong",
    ]


def _tilted_newcomer(rng: random.Random, null: Null) -> bool:
    """The bet alone, staked toward the asked side, over a newcomer's differences appended and kept: read at eight
    pairs and, while it does not separate, after each add of four pairs plus up to sixteen more the nearer its p came
    to zero, at most five reads. Pass/fail once a case at a share drawn from 0.1 to 0.5 on both arms, or the skewed
    null's differences (+1/3 three cases in four, -1 the fourth)."""
    diffs: list[float] = []
    n = 8
    for _ in range(5):
        while len(diffs) < n:
            if null == "skewed":
                diffs.append(-1.0 if rng.random() < 0.25 else 1 / 3)
            else:
                share = rng.uniform(0.1, 0.5)
                diffs.append(float(rng.random() < share) - float(rng.random() < share))
        control, arm = [max(0.0, -d) for d in diffs], [max(0.0, d) for d in diffs]
        p = bounded_separation_p(
            control, arm, paired=True, value_range=_RATE, mixture=True, toward=DECLARED_DIRECTION_SHARE
        )
        assert p is not None
        if p < SIGNIFICANCE_ALPHA:
            return True
        n += 4 + int(16 * (1.0 - min(1.0, p)))
    return False


@pytest.mark.parametrize(("null", "seeded_at"), [("binary", 136), ("skewed", 149)])
def test_the_tilted_bet_alone_read_up_to_five_times_separates_under_the_null_at_most_alpha(
    null: Null, seeded_at: int
) -> None:
    """The bet itself, over many newcomers (the product's own reads are simulated below, through ``Eval.run``): 5,000
    seeded newcomers a null, each reading up to five times with adds sized from the data, separate no more often than
    α on the Clopper-Pearson 95% upper bound. As seeded: 136 of 5,000 pass/fail (2.7%, upper 3.2%) and 149 under the
    skewed null (3.0%, upper 3.5%), pinned to two either side so a change to the bet that moves them is seen."""
    rng = random.Random(f"tilted-alone-{null}")
    replicates = 5000
    separated = sum(_tilted_newcomer(rng, null) for _ in range(replicates))
    bounds = exact_rate_interval(separated, replicates)
    assert bounds is not None and bounds[1] < SIGNIFICANCE_ALPHA
    assert abs(separated - seeded_at) <= 2


# --- the first screen at eight cases ---------------------------------------------------------------------------------


def _tallied(name: str, passes: Sequence[int], calls: Counter[tuple[str, int]]) -> Callable[[Mapping[str, Any]], Any]:
    """A runner that passes case ``n``'s first ``passes[n]`` calls and fails the rest."""

    def run(case: Mapping[str, Any]) -> bool:
        index = int(case["n"])
        with _COUNTING:
            calls[(name, index)] += 1
            call = calls[(name, index)]
        return call <= passes[index]

    run.__name__ = name
    return run


def _passed(case: Mapping[str, Any], answer: Any) -> bool:
    return bool(answer)


def _cases(n: int) -> list[dict[str, Any]]:
    return [{"id": f"c{index:03d}", "n": index} for index in range(n)]


async def _tallied_result(k: int, v1: Sequence[int], v2: Sequence[int], *, question: str | None = _QUESTION) -> Result:
    calls: Counter[tuple[str, int]] = Counter()
    arms = {"v1": _tallied("v1", v1, calls), "v2": _tallied("v2", v2, calls)}
    return await Eval(_cases(len(v1)), arms, [_passed], k=k, name="smalln", question=question).run(store=":memory:")


def _never(case: Mapping[str, Any], output: Any) -> bool:
    return False


def _family(result: Result) -> ComparisonFamily:
    (family,) = result.report.bundle.multiple_comparisons.families
    return family


def _primary(result: Result) -> Any:
    family = _family(result)
    return next(comparison for comparison in family.comparisons if comparison.name == family.primary)


@pytest.mark.parametrize(
    ("k", "v1", "v2", "advice", "line"),
    [
        (
            1,
            [0] * 8,
            [1] * 8,
            "smalln: Advice: switch to v2. At worst it is 13 points ahead of v1.",
            "smalln: Passed score: v2 shown better than v1, decided at 6 cases when the evidence reached 21. Over 8 paired "
            "cases, v2 is 100 points ahead of v1. The likely range puts v2 between 13 and 100 points better. Of 8 trials each, "
            "Passed score was met on 0 for v1 and 8 for v2.",
        ),
        (
            3,
            [1, 0, 1, 2, 0, 1, 2, 1],
            [3, 1, 2, 2, 1, 3, 1, 2],
            "smalln: Advice: keep v1. v2 is ahead, but a switch needs evidence of 3 and this is weak (1.8).",
            "smalln: Passed score: v2 ahead of v1, but that could be chance; proof pending. Over 8 paired cases, "
            "v2 is 29 points ahead of v1. "
            "The likely range allows v2 to be as much as 31 points worse or 68 better. The evidence that v2 is better is "
            "weak (1.8); proving it needs evidence of 20. Of 24 trials each, Passed score was met on 8 for v1 and 15 for v2.",
        ),
        (
            3,
            [1, 2, 1, 0, 2, 1, 1, 0],
            [2, 1, 1, 1, 2, 0, 2, 0],
            "smalln: Advice: keep v1. v2 is ahead, but a switch needs evidence of 3 and this is weak (0.29).",
            "smalln: Passed score: v2 ahead of v1, but that could be chance; proof pending. Over 8 paired cases, "
            "v2 is 4 points ahead of v1. The "
            "likely range allows v2 to be as much as 45 points worse or 49 better. The evidence that v2 is better is weak "
            "(0.29); proving it needs evidence of 20. Of 24 trials each, Passed score was met on 8 for v1 and 9 for v2.",
        ),
    ],
    ids=["all-wins", "about-0.3", "none"],
)
async def test_eight_cases_lead_on_where_v2_stands_its_estimate_its_interval_and_its_evidence(
    k: int, v1: list[int], v2: list[int], advice: str, line: str
) -> None:
    """At eight cases the first line is the advice, and the proof under it leads on where v2 stands, the estimate, the
    interval and, until it is decided, the graded evidence, and never says the evidence leaves the arms undecided; all
    wins decide. Behind it, one family decided on the question's first grader alone, at α, its interval at 95%, and no
    second reading of the same check."""
    result = await _tallied_result(k, v1, v2)
    said, printed = str(result).splitlines()[:2]
    assert said == advice
    assert printed == line
    assert "cannot tell" not in printed
    family = _family(result)
    assert family.primary == "_passed" and family.family_size == 1
    assert family.interval_level == pytest.approx(0.95)
    assert [(comparison.reading, comparison.name) for comparison in family.comparisons] == [("measure", "_passed")]


async def test_an_interval_is_drawn_whether_or_not_every_case_moved_alike() -> None:
    """Eight cases that all move one way still leave a range of changes that would give them, so the interval is drawn; one
    more that ties moves neither the decision, the evidence, the advice nor the least change the reads allow."""
    alike = await _tallied_result(1, [0] * 8, [1] * 8)
    differs = await _tallied_result(1, [0] * 9, [1] * 8 + [0])
    one, other = _primary(alike), _primary(differs)
    assert one.interval is not None and one.interval == pytest.approx(other.interval) and one.interval[0] > 0
    assert (one.verdict, one.decided_at_cases, one.advice) == (other.verdict, other.decided_at_cases, other.advice)
    assert one.evidence_better == pytest.approx(other.evidence_better)
    for result in (alike, differs):
        first, proof = str(result).splitlines()[:2]
        assert first == "smalln: Advice: switch to v2. At worst it is 13 points ahead of v1."
        assert "The likely range puts v2 between 13 and 100 points better." in proof


async def test_with_no_question_the_read_stays_two_sided_and_still_leads_on_the_estimate() -> None:
    """With no question asked nothing is declared: each reading decided at α over the family, its interval at 95%, and
    the same lead."""
    result = await _tallied_result(3, [1, 0, 1, 2, 0, 1, 2, 1], [3, 1, 2, 2, 1, 3, 1, 2], question=None)
    printed = str(result).splitlines()[1]
    assert printed.startswith(
        "smalln: Exploratory: Passed score: v2 ahead of v1, but that could be chance. Over 8 paired cases"
    )
    family = _family(result)
    assert family.primary is None and family.interval_level == pytest.approx(0.95)


def _guarded(case: Mapping[str, Any], answer: Any) -> bool:
    """A second check, which the first case of every three fails on v1 alone."""
    return bool(answer) or int(case["n"]) % 3 != 0


async def test_a_second_check_is_a_secondary_reading_shown_and_never_decided() -> None:
    """Two checks: the first is the primary and is decided; the second, which v2 holds on every case and v1 misses on a
    third of them, is shown with its estimate, interval and evidence and decided on nothing, whatever its evidence. The
    pass rate, the two checks together, is a secondary reading too."""
    calls: Counter[tuple[str, int]] = Counter()
    n = 24
    arms = {"v1": _tallied("v1", [0] * n, calls), "v2": _tallied("v2", [1] * n, calls)}
    result = await Eval(_cases(n), arms, [_passed, _guarded], k=1, name="two", question=_QUESTION).run(store=":memory:")
    family = _family(result)
    assert family.primary == "_passed"
    by_name = {(comparison.reading, comparison.name): comparison for comparison in family.comparisons}
    primary = by_name[("measure", "_passed")]
    assert primary.verdict == "improved" and primary.p_adjusted is not None
    secondaries = [comparison for key, comparison in by_name.items() if key != ("measure", "_passed")]
    assert secondaries
    for comparison in secondaries:
        assert comparison.verdict == "not_separated" and comparison.p_adjusted is None
        assert comparison.evidence_better is not None
    # v2 wins every case on the pass rate, and the second check on a third of them: each draws its interval, zero left out.
    assert all(one.interval is not None and one.interval[0] > 0 for one in secondaries)
    assert by_name[("measure", "_guarded")].evidence_better is not None
    assert by_name[("measure", "_guarded")].evidence_better >= 1 / SIGNIFICANCE_ALPHA


# --- under the null, through the product ---------------------------------------------------------------------------


@pytest.mark.parametrize("null", ["binary", "onramp", "skewed"])
async def test_a_few_newcomers_under_each_null_read_through_the_product_as_restated(null: Null) -> None:
    """A few newcomers under each null, read once at twelve cases and continued to five reads, through the product: each
    reads, read for read, as the restatement over the bet alone reads the same answers (``null_newcomers.same_reads``),
    and where the versions behave alike at most one of them separates, which at a rate of α happens with probability above
    0.9. The skewed newcomers' versions differ case by case, so only their agreement is held. The counts the claims are
    held on are the certification's (``stats_certificate.py``), read on the restatement this holds to the product."""
    separated = 0
    for index in range(4):
        tag = f"smoke-once-{null}-{index}"
        product = await small_once_product(null, tag)
        assert same_reads(product, small_once(null, tag)) is None, same_reads(product, small_once(null, tag))
        separated += product[0].decided
    for index in range(2):
        tag = f"smoke-continued-{null}-{index}"
        product = await small_continued_product(null, tag)
        assert same_reads(product, small_continued(null, tag)) is None, same_reads(product, small_continued(null, tag))
        separated += came_to(product).separated
    assert null == "skewed" or separated <= 1


@pytest.mark.parametrize("asks", ["gate", "late"])
async def test_a_few_gate_and_late_question_newcomers_read_through_the_product_as_restated(asks: Asks) -> None:
    """A few pass/fail newcomers under the null asking a gate (its equivalence test beside the bet), or setting a
    question after each read pointed at the leader: each reads, read for read, as the
    restatement reads the same answers. The claims that they separate at most α are the certification's."""
    for index in range(3):
        tag = f"smoke-{asks}-{index}"
        product = await small_continued_product("binary", tag, asks)
        restated = small_continued("binary", tag, asks)
        assert same_reads(product, restated) is None, same_reads(product, restated)


async def test_a_few_newcomers_read_the_primary_s_interval_as_restated() -> None:
    """At a true difference of 0.3 over sixteen cases, the primary's interval as the product reads it is the restated
    one (the direction bet turned round at 95%), newcomer for newcomer."""
    for index in range(4):
        tag = f"smoke-cover-{index}"
        product = await small_covers_product(tag)
        assert same_reads(product, small_covers(tag)) is None, same_reads(product, small_covers(tag))


# --- a gate, a question asked after the results, a range-less question, a decision that fades -------------------------


def _planned(name: str, plan: Mapping[int, int]) -> Callable[[Mapping[str, Any]], Any]:
    def run(case: Mapping[str, Any]) -> bool:
        return bool(plan[int(case["n"])])

    run.__name__ = name
    return run


@pytest.mark.parametrize(
    ("question", "margin"),
    [
        pytest.param("Is v2 no worse than v1?", 0.05, id="a-gate"),
        pytest.param(_QUESTION, None, id="is-it-better"),
    ],
)
async def test_a_regression_is_decided_as_soon_whichever_way_the_question_asks(
    question: str, margin: float | None
) -> None:
    """A yes/no question's bet leans neither way, so asking whether v2 is better hides no regression that asking whether
    it is worse would show (owner ruling, 2026-12-24). v2 failing three cases in ten that v1 passes, over thirty, reads
    worse, decided at thirteen, and the gate exits 4."""
    n = 30
    arms = {
        "v1": _planned("v1", {i: 1 for i in range(n)}),
        "v2": _planned("v2", {i: int(i % 10 >= 3) for i in range(n)}),
    }
    result = await Eval(_cases(n), arms, [_passed], k=1, name="gate", question=question, margin=margin).run(
        store=":memory:"
    )
    assert _primary(result).verdict == "regressed" and _primary(result).basis == "direction"
    assert str(result).splitlines()[0].startswith("gate: Advice: keep v1.")
    assert (
        str(result)
        .splitlines()[1]
        .startswith(
            "gate: Passed score: v2 shown worse than v1, decided at 13 cases when the evidence reached 21. Over 30 paired "
            "cases, v2 is 30 points behind v1."
        )
    )
    assert result.exit_code() == 4


def _wordy(case: Mapping[str, Any], answer: Any) -> float:
    """A float score with no declared range."""
    return 3.0 * float(answer)


async def test_a_question_whose_reading_the_bet_cannot_read_is_untested_and_nothing_else_is_decided() -> None:
    """With a question asked the family is always decided on its first grader: one with no declared range reads
    untested, with its reason and its state, and a second check, which v2 holds on every case, is still a secondary
    reading decided on nothing; no Holm family stands in for the question."""
    n = 30
    arms = {"v1": _planned("v1", {i: 0 for i in range(n)}), "v2": _planned("v2", {i: 1 for i in range(n)})}
    result = await Eval(_cases(n), arms, [_wordy, _passed], k=1, name="free", question=_QUESTION).run(store=":memory:")
    family = _family(result)
    by_name = {comparison.name: comparison for comparison in family.comparisons}
    assert family.primary == "_wordy" and by_name["_wordy"].verdict == "untested"
    assert by_name["_wordy"].state is not None and by_name["_wordy"].state.reason == "not_recorded"
    assert by_name["_passed"].verdict == "not_separated" and by_name["_passed"].p_adjusted is None
    printed = str(result).splitlines()[0]
    assert printed.startswith("free: Wordy score: untested (") and "also" not in printed and "better" not in printed


async def test_a_yes_no_question_asked_after_the_results_is_read_as_before_and_says_so() -> None:
    """A question set after the results (``against`` with a question) moves no yes/no reading, whose bet leans neither
    way: v1 ahead by the decision v2 was behind by. The print and the family's disclosure say the question came after the
    results, and that the promise does not cover a choice made then."""
    m = 12
    arms = {"v1": _planned("v1", {i: 1 for i in range(m)}), "v2": _planned("v2", {i: int(i >= 6) for i in range(m)})}
    first = await Eval(_cases(m), arms, [_passed], k=1, name="late", question=_QUESTION).run(store=":memory:")
    asked = await first.against("v2", question="Does v1 pass more often than v2?")
    before, after, family = _primary(first), _primary(asked), _family(asked)
    assert (before.verdict, after.verdict) == ("regressed", "improved")
    assert after.p_raw == pytest.approx(before.p_raw) and after.decided_at_cases == before.decided_at_cases
    assert family.lean is None
    assert LATE_YES_NO_QUESTION_SENTENCE in str(asked).splitlines()
    assert LATE_YES_NO_QUESTION_SENTENCE in family.disclosure
    assert LATE_QUESTION_SENTENCE not in str(asked) and LATE_QUESTION_SENTENCE not in family.disclosure


def _scored(case: Mapping[str, Any], answer: Any) -> float:
    return float(answer)


async def test_a_score_question_asked_after_the_results_reads_the_even_hedge_and_says_so() -> None:
    """A score's bet leans the way the question asks, so one set after the results leans no way: v1 at the top on twelve
    of twelve and v2 on six reads v1 ahead, undecided, where a lean picked after the readings would have decided it. Its
    interval is at the level that bet's call is made at, and the family's own sentence names that level."""
    m = 12
    arms = {"v1": _planned("v1", {i: 1 for i in range(m)}), "v2": _planned("v2", {i: int(i >= 6) for i in range(m)})}
    graders = [grader(_scored, range=_RATE)]
    first = await Eval(_cases(m), arms, graders, k=1, name="late", question=_QUESTION).run(store=":memory:")
    assert _family(first).lean == "better" and _primary(first).basis == "bounded"
    asked = await first.against("v2", question="Does v1 pass more often than v2?")
    family = _family(asked)
    assert family.lean is None and _primary(asked).verdict == "not_separated"
    assert LATE_QUESTION_SENTENCE in str(asked).splitlines() and LATE_QUESTION_SENTENCE in family.disclosure
    for result, level, end in ((first, 90, "95"), (asked, 95, "97.5")):
        (row,) = result.contrasts("_scored")
        assert row["interval"].endswith(f"at {level}%")
        said = _family(result).disclosure
        assert f"the even hedge's at {level}%" in said and f"each end a {end}% bound" in said


async def test_a_margin_on_a_score_leans_its_bet_toward_worse_and_decides_a_drop_the_even_hedge_would_not() -> None:
    """A question with a margin asks whether v2 is worse, so a score's bet leans that way: v2 at the bottom on six of twelve
    cases v1 has at the top reads worse, where the same scores with no question, read by the even hedge, are undecided."""
    m = 12
    arms = {"v1": _planned("v1", {i: 1 for i in range(m)}), "v2": _planned("v2", {i: int(i >= 6) for i in range(m)})}
    graders = [grader(_scored, range=_RATE)]
    asked = await Eval(
        _cases(m), arms, graders, k=1, name="margin", question="Is v2 no worse than v1?", margin=0.05
    ).run(store=":memory:")
    assert _family(asked).lean == "worse" and _primary(asked).basis == "bounded"
    assert _primary(asked).verdict == "regressed" and asked.exit_code() == 4
    plain = await Eval(_cases(m), arms, graders, k=1, name="plain").run(store=":memory:")
    assert _family(plain).lean is None
    assert all(comparison.verdict == "not_separated" for comparison in _family(plain).comparisons)


def _under_a_pass_of(checks: Sequence[str], result: Result, *, set_at: str | None = None) -> AnalysisContextBundle:
    """A comparison read again with its pass declared to be ``checks``: with its question, or at ``set_at``."""
    campaign = off_loop(get_campaign, result.host.storage, result.campaign_id, result.scope_id)
    (aspect,) = campaign.aspects
    assert aspect.design is not None
    design = aspect.design.model_copy(update={"pass_checks": list(checks)})
    ruled = aspect.model_copy(update={"design": design, "pass_checks_declared_at": set_at})
    return off_loop(
        assemble_context_bundle,
        campaign.model_copy(update={"aspects": [ruled]}),
        storage=result.host.storage,
        profile=result.host.profile,
    )


async def test_what_a_pass_is_set_after_the_results_leans_the_question_no_way() -> None:
    """What a pass is made of, chosen with the readings in view, could be the choice that favours the arm asked about,
    so the question's lean is withheld, as it is for a margin or a control set then."""
    n = 12
    arms = {"v1": _planned("v1", {i: 1 for i in range(n)}), "v2": _planned("v2", {i: int(i >= 6) for i in range(n)})}
    asked = await Eval(_cases(n), arms, [_passed], k=1, name="late pass", question=_QUESTION).run(store=":memory:")
    (family,) = _under_a_pass_of(["_passed"], asked, set_at="2999-01-01T00:00:00+00:00").multiple_comparisons.families
    assert (_family(asked).lean, family.primary, family.lean) == ("better", "_passed", None)


async def test_the_advice_under_a_declared_pass_reads_the_trials_the_pass_count_does() -> None:
    """A second grader every answer fails takes every pass away until the pass is declared to be the first alone; the
    advice, on that first grader, then reads the very trials the page counts as passed."""
    n = 30
    arms = {"v1": _planned("v1", {i: 0 for i in range(n)}), "v2": _planned("v2", {i: int(i < 25) for i in range(n)})}
    result = await Eval(_cases(n), arms, [_passed, _never], k=1, name="ruled", question=_QUESTION).run(store=":memory:")
    assert {board.passed for board in result.report.bundle.scoreboard} == {0}
    bundle = _under_a_pass_of(["_passed"], result)
    (family,) = bundle.multiple_comparisons.families
    (advised,) = [one for one in family.comparisons if one.name == family.primary]
    passed = {board.variant_key: board.passed for board in bundle.scoreboard}
    assert advised.advice == "switch"
    assert [side.mean for side in (advised.control, advised.contrast)] == [0, 25 / n]
    assert [passed[side.variant_key] for side in (advised.control, advised.contrast)] == [0, 25]


async def test_a_decision_says_when_it_was_made_beside_one_interval() -> None:
    """Eight straight wins decide; sixty cases near level after them leave it decided, by a change every read allowed. The
    first line names the decision and when it was made, then the change over all the cases and the one interval, which
    holds that change and leaves zero out: never the evidence as it has faded since, which would contradict both."""
    first = 8
    tail = [(1, 0)] * 13 + [(0, 1)] * 15 + [(1, 1)] * 16 + [(0, 0)] * 16
    v1 = {**{i: 0 for i in range(first)}, **{first + i: c for i, (c, _) in enumerate(tail)}}
    v2 = {**{i: 1 for i in range(first)}, **{first + i: a for i, (_, a) in enumerate(tail)}}
    store = InMemoryDocumentStore()
    arms = {"v1": _planned("v1", v1), "v2": _planned("v2", v2)}
    for upto in (first, first + len(tail)):
        result = await Eval(_cases(upto), arms, [_passed], k=1, name="fade", question=_QUESTION).run(
            store=store, scope="s"
        )
    primary = _primary(result)
    assert primary.verdict == "improved" and primary.decided_at_cases == 6
    assert primary.interval is not None and primary.delta is not None
    assert 0 < primary.interval[0] <= primary.delta <= primary.interval[1]
    assert (primary.evidence_better or 0.0) < 3
    printed = str(result).splitlines()[1]
    assert printed.startswith(
        "fade: Passed score: v2 shown better than v1, decided at 6 cases when the evidence reached 21. Over 68 paired cases"
    )
    assert "The likely range puts v2 between 13 and 43 points better." in printed
    assert "enough to decide" not in printed and "is weak" not in printed
