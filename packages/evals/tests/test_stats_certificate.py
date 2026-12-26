"""The claims the certification states, and how it judges one, held on every build in milliseconds.

``stats_certificate.py`` states what the pages and guides promise about error rates and the shards that count it. No build
runs those simulations (``docs/testing.md``, "Statistical simulations", says when to), so what a run would only find late
is held here: a claim whose sentence is gone or gives another figure, one no shard counts, one held to no real target, and
a judge that would pass a count past its target or one never made.
"""

from __future__ import annotations

import re
from collections import Counter
from functools import cache
from pathlib import Path

import pytest

from packages.evals.tests import stats_certificate as cert
from packages.evals.tests.stats_certificate import CLAIMS, SHARDS, Claim, judge, printing_as, tally

_PACKAGE = Path(__file__).resolve().parents[1]


@cache
def _text(where: str) -> str:
    """A file of the package on one line, whatever its own lines are."""
    return " ".join((_PACKAGE / where).read_text().split())


def test_every_claim_is_there_for_a_sentence_that_still_stands() -> None:
    """A claim nobody reads is a ceremony (owner's question, 2026-12-25). Where a sentence was reworded, name its new words
    beside the claim; where it is gone, drop the claim."""
    assert [claim.id for claim in CLAIMS if not claim.said] == []
    gone = [(claim.id, *said) for claim in CLAIMS for said in claim.said if said.words not in _text(said.where)]
    assert gone == []


def test_a_figure_a_claim_states_is_the_one_its_sentences_print() -> None:
    """So a figure moved in the text alone, or in the claim alone, turns this red."""
    for claim in CLAIMS:
        assert (claim.test == "states") is bool(claim.prints), claim.id
        if claim.prints:
            figure = re.compile(rf"(?<![\d.]){re.escape(claim.prints)}")
            assert any(figure.search(said.words) for said in claim.said), claim.id


@pytest.mark.parametrize(
    ("printed", "least", "most"), [("7.1%", 0.0705, 0.0715), ("44%", 0.435, 0.445), ("10.5%", 0.1045, 0.1055)]
)
def test_a_figure_stands_for_every_rate_that_prints_as_it_does(printed: str, least: float, most: float) -> None:
    assert printing_as(printed) == pytest.approx((least, most))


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
    return Claim("one", "One claim.", "group", "hits", test, target, "seeds", (), f"{100 * target:g}%")


@pytest.mark.parametrize(
    ("test", "target", "holds", "fails"),
    [
        # Clopper-Pearson 95% of 1,000: 36 tops out at 4.95% and 37 at 5.06%; 33 at 4.60% and 32 at 4.49%, short of what
        # prints as 5%; 70 starts at 5.49% and 71 at 5.58%, past it.
        pytest.param("at_most", 0.05, 36, 37, id="the-upper-bound-not-the-share-is-at-most-the-target"),
        pytest.param("states", 0.05, 33, 32, id="a-count-too-low-for-the-figure-printed"),
        pytest.param("states", 0.05, 70, 71, id="a-count-too-high-for-the-figure-printed"),
        pytest.param("every", 1.0, 1000, 999, id="every-one-held"),
    ],
)
def test_a_count_is_judged_as_its_test_says(test: cert.Test, target: float, holds: int, fails: int) -> None:
    claim = _claim(test, target)
    assert judge(claim, holds, 1000).holds
    assert not judge(claim, fails, 1000).holds


@pytest.mark.parametrize("test", ["at_most", "states", "every"])
def test_a_claim_nothing_was_counted_for_never_holds(test: cert.Test) -> None:
    assert not judge(_claim(test, 0.05), 0, 0).holds


def test_a_shard_with_no_result_is_refused_by_name() -> None:
    claim = CLAIMS[0]
    shards = [shard for shard in SHARDS if shard.group == claim.group]
    results = {shard.id: {claim.field: 0, "n": 1} for shard in shards[1:]}
    with pytest.raises(KeyError, match=shards[0].id):
        tally(results, [claim])
