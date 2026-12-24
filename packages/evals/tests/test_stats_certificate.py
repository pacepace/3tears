"""The claims the certification states, and how it judges one, held on every build in milliseconds.

``stats_certificate.py`` states the evals reading's large error-rate claims under the null and the shards that count
them. No build runs those simulations (``docs/testing.md``, "Statistical simulations", says when to), so what a run
would only find late is held here: a claim no shard counts, one held to no real target, and a judge that would pass a
count past its target or one never made.
"""

from __future__ import annotations

from collections import Counter

import pytest

from packages.evals.tests import stats_certificate as cert
from packages.evals.tests.stats_certificate import CLAIMS, SHARDS, Claim, judge, tally


def test_every_claim_is_counted_by_shards_and_every_shard_counts_toward_a_claim() -> None:
    assert {claim.group for claim in CLAIMS} == {shard.group for shard in SHARDS}


def test_every_claim_and_every_shard_is_named_once() -> None:
    """A name used twice would let one count stand for another."""
    for names in ([claim.id for claim in CLAIMS], [shard.id for shard in SHARDS]):
        assert [name for name, times in Counter(names).items() if times > 1] == []


def test_every_claim_is_held_to_a_target_it_could_miss() -> None:
    """A rate held at most 1, or above 0, holds whatever is counted; one every newcomer must hold is held at 1."""
    for claim in CLAIMS:
        assert claim.target == 1.0 if claim.test == "every" else 0.0 < claim.target < 1.0, claim.id


def _claim(test: cert.Test, target: float) -> Claim:
    return Claim("one", "One claim.", "group", "hits", test, target, "seeds")


@pytest.mark.parametrize(
    ("test", "target", "holds", "fails"),
    [
        # Clopper-Pearson 95% of 1,000: 36 tops out at 4.95% and 37 at 5.06%; 65 starts at 5.05% and 64 at 4.96%.
        pytest.param("at_most", 0.05, 36, 37, id="the-upper-bound-not-the-share-is-at-most-the-target"),
        pytest.param("above", 0.05, 65, 64, id="the-lower-bound-not-the-share-is-above-the-target"),
        pytest.param("share_below", 0.05, 49, 50, id="the-share-itself-is-below-the-target"),
        pytest.param("every", 1.0, 1000, 999, id="every-one-held"),
    ],
)
def test_a_count_is_judged_as_its_test_says(test: cert.Test, target: float, holds: int, fails: int) -> None:
    claim = _claim(test, target)
    assert judge(claim, holds, 1000).holds
    assert not judge(claim, fails, 1000).holds


@pytest.mark.parametrize("test", ["at_most", "above", "share_below", "every"])
def test_a_claim_nothing_was_counted_for_never_holds(test: cert.Test) -> None:
    assert not judge(_claim(test, 0.05), 0, 0).holds


def test_a_shard_with_no_result_is_refused_by_name() -> None:
    claim = CLAIMS[0]
    shards = [shard for shard in SHARDS if shard.group == claim.group]
    results = {shard.id: {claim.field: 0, "n": 1} for shard in shards[1:]}
    with pytest.raises(KeyError, match=shards[0].id):
        tally(results, [claim])
