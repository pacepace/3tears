"""The statistics certificate is current and every claim in it clears its target (``stats_certificate.py``).

The evals reading's large error-rate claims under the null (a comparison continued to five reads separates at most α,
an interval covers what it states, an engine comparison drained by its operator does not lean) are certified rather
than simulated on every build: the certification command counts each claim and writes the certificate with the digest
of every repository file the certification imports, derived from the code. Here, in seconds,
the certificate is held to the files that decide its claims: when any has changed since it was certified its claims are stale, and this
fails naming the files, the claims and the command that certifies again. Those are the files that compute a reading or state a claim
(``DECIDES``), here and at a tag alike (``tests/enforcement/test_a_tag_carries_a_current_statistics_certificate.py``); the
rest of what the certification imports may change without a re-certification. Every claim's count is
read again against its target, so a certificate written with a claim that fails cannot pass either.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from packages.evals.tests.stats_certificate import (
    CERTIFICATE,
    CLAIMS,
    COMMAND,
    DECIDES,
    ENTRY_POINTS,
    ROOT,
    closure,
    file_digest,
    imported_files,
    judge,
    moved_statistics,
    read,
    sources_digest,
    stale,
)


def test_the_digest_is_the_whole_import_closure_of_the_certification() -> None:
    """The digest is no list anyone keeps: it is every repository file the certification imports, from its entry
    points, so it holds the reading's files whatever they come to be. It reaches the files a reading is decided by,
    beyond the bet itself: the per-case values, the question's lean, the family, the runner, the engine's operator path.
    """
    files = set(closure())
    assert set(ENTRY_POINTS) <= files
    src = "packages/evals/src/threetears/evals/"
    for decides in (
        "analysis/stats.py",
        "analysis/bundle/comparisons.py",
        "analysis/bundle/measures.py",
        "analysis/bundle/schema.py",
        "analysis/bundle/design.py",
        "analysis/bundle/cell_reads.py",
        "analysis/bundle/trials.py",
        "kernel/scoring.py",
        "kernel/offload.py",
        "run/runner.py",
        "quick/one_call.py",
        "storage/memory.py",
        "actions/engine.py",
        "ops/analysis.py",
        "ops/jobs.py",
    ):
        assert src + decides in files, decides


#: What one product newcomer and one engine comparison load when run alone: printed by a fresh interpreter, so no other
#: test's imports are counted.
_RUN_ALONE = """
import asyncio, sys
from pathlib import Path
from packages.evals.tests import engine_take_up, null_newcomers
asyncio.run(null_newcomers.small_continued_product("binary", "closure-0", "gate"))
asyncio.run(null_newcomers.rereadable_product("closure-1", continued=True))
asyncio.run(engine_take_up.one_comparison("closure-2", "looks", "b-slower-20x", "check", "second"))
root = Path.cwd().resolve()
for module in list(sys.modules.values()):
    found = getattr(module, "__file__", None)
    if found and Path(found).resolve().is_relative_to(root) and ".venv" not in Path(found).parts:
        print(Path(found).resolve().relative_to(root))
"""


def test_every_repository_module_the_simulations_load_is_in_the_digest() -> None:
    """Run a gate newcomer, a continued no-question newcomer and an interrupted engine comparison in a fresh
    interpreter: every repository file it loads, imported at module level, inside a function or by name on first use,
    is in the closure the digest covers."""
    loaded = subprocess.run(
        [sys.executable, "-c", _RUN_ALONE],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        check=True,
        timeout=300,
    ).stdout.split()
    missing = sorted(set(loaded) - set(closure()))
    assert loaded and not missing, f"loaded by the simulations, outside the digest: {missing}"


def test_the_certificate_holds_every_claim_the_certification_states() -> None:
    document = read()
    held = [entry["id"] for entry in document["claims"]]
    stated = [claim.id for claim in CLAIMS]
    assert held == stated, (
        f"the certificate holds {sorted(set(held) ^ set(stated))} differently from the claims stated; "
        f"re-certify: {COMMAND}"
    )


def test_the_certificate_is_current() -> None:
    """No file that computes a reading or states a claim has changed since the certificate was written."""
    document = read()
    out_of_date = stale(document)
    assert not out_of_date, (
        f"{len(out_of_date)} certified claims are stale: files that decide them changed since "
        f"{CERTIFICATE.name} was written:\n  "
        + "\n  ".join(moved_statistics(document))
        + "\nstale claims:\n  "
        + "\n  ".join(out_of_date)
        + f"\nRe-certify from the repository's root (docs/testing.md): {COMMAND}"
    )


def test_every_certified_claim_clears_its_target() -> None:
    """Each claim's count, read again here on its Clopper-Pearson 95% bounds, clears its target as its test says."""
    by_id = {claim.id: claim for claim in CLAIMS}
    failing = []
    for entry in read()["claims"]:
        claim = by_id[entry["id"]]
        verdict = judge(claim, entry["count"], entry["replicates"])
        if not verdict.holds or not entry["holds"]:
            failing.append(
                f"{claim.id}: {entry['count']}/{entry['replicates']}, 95% {verdict.bounds}, "
                f"{claim.test} {claim.target:.5g}: {claim.says}"
            )
    assert not failing, "certified claims that do not clear their target:\n  " + "\n  ".join(failing)


def test_every_file_that_decides_a_claim_is_imported_by_the_certification() -> None:
    """A path mistyped, moved or no longer imported would hold nothing while reading as a guard."""
    assert sorted(set(DECIDES) - set(closure())) == []


def test_every_simulation_module_is_one_that_decides() -> None:
    """A test module the certification imports to draw or count a claim decides it, beyond the hosts and runners the
    shards run on, whose change asks for no re-certification."""
    runs_the_shards = {
        "packages/evals/tests/test_certified_simulations.py",  # runs the shards
        "packages/evals/tests/factories.py",  # builds stored documents, of no figure of its own
        "packages/evals/tests/v15_shapes.py",  # the old shapes factories writes
        "packages/evals/tests/off_loop.py",  # makes a store call on a worker thread
    }
    support = {
        path
        for path in closure()
        if path.startswith("packages/evals/tests/") and "/fixtures/" not in path and path not in runs_the_shards
    }
    assert sorted(support - set(DECIDES)) == []


_SRC = "packages/evals/src/threetears/evals/"

#: The package modules a deciding file imports whose change makes no certificate stale, here or at a tag, under why.
#: A module that computes, draws or selects what a claim counts belongs in ``DECIDES`` instead.
NOT_RECERTIFIED = {
    "a package's front door: names re-exported, no figure computed": (
        "__init__.py",
        "actions/__init__.py",
        "analysis/__init__.py",
        "analysis/bundle/__init__.py",
        "kernel/__init__.py",
        "kernel/claims/__init__.py",
        "kernel/host/__init__.py",
        "ops/__init__.py",
        "quick/__init__.py",
        "run/__init__.py",
        "schema/__init__.py",
        "storage/__init__.py",
    ),
    # Owner ruling, 2026-12-23: a fault here, such as a cell dropped, could move a product claim's count.
    "what the product claims run through, which could move their counts; by ruling, not certified again on a change": (
        "actions/catalogue.py",
        "analysis/campaigns.py",
        "ops/jobs.py",
        "quick/one_call.py",
    ),
    # Named one by one, so none passes for a shape or a wording: DECIDES is where each belongs.
    "a value or rule here reaches a certified count, and no certification is asked for when it changes": (
        "analysis/bundle/schema.py",  # whether an aspect asks a question, and on time, which the bet's lean follows
        "kernel/candidate_kind.py",  # the kinds read by the bet over the committed order
        "kernel/claims/grading.py",  # the evidence digest that seeds a claim read's draw
        "kernel/declaration.py",  # which measures a question's family holds
        "schema/claim_read.py",  # the most claims a draw takes from one cell, and the strata
        "schema/models.py",  # the evidence dump that digest is taken over
    ),
    "what a claim's tags count as, read only in tallying a grade, which no certified claim does": (
        "kernel/claims/extraction.py",
    ),
    "a stored or reported shape, its validation and its values": (
        "kernel/campaign.py",
        "kernel/result_reading.py",
        "kernel/surface.py",
        "schema/base.py",
        "schema/campaign_upgrade.py",
        "schema/reading_states.py",
        "schema/values.py",
    ),
    "what a host declares, and how it is resolved": (
        "kernel/analysis_measures.py",
        "kernel/host/measures.py",
        "kernel/host/profile.py",
        "kernel/host/sweepables.py",
    ),
    "what identifies a cell, a judge or an arm: a name or digest, no figure": (
        "analysis/agreement.py",
        "analysis/arms.py",
        "analysis/bundle/config.py",
        "analysis/bundle/observations.py",
        "kernel/identity.py",
    ),
    "whether a grade's web results were replayed from a recording, which no certified grade's were": (
        "kernel/claims/repeat.py",
    ),
    "a disclosure, a limit on what is shown, or a wording beside a figure": (
        "analysis/aspects.py",
        "analysis/bundle/caps.py",
        "analysis/bundle/mechanisms.py",
        "analysis/checks.py",
        "analysis/completeness.py",
        "analysis/depth.py",
        "analysis/style.py",
        "kernel/claims/derived.py",
        "kernel/covariates.py",
        "kernel/errors.py",
        "kernel/evidence_tiers.py",
        "kernel/numbers.py",
        "kernel/run_pages.py",
        "schema/logs.py",
    ),
    "a time, a token or a price, which no certified claim counts": (
        "analysis/contention.py",
        "analysis/latency_partition.py",
        "kernel/provider.py",
        "kernel/usage_capture.py",
    ),
}


def test_every_package_module_a_deciding_file_imports_is_placed() -> None:
    """Each decides, or is listed under why its change asks for no re-certification; a module newly imported, or no
    longer, fails here."""
    imported = imported_files(DECIDES)
    package = {path for path in imported if path.startswith(_SRC)}
    listed = [_SRC + path for paths in NOT_RECERTIFIED.values() for path in paths]
    assert len(listed) == len(set(listed)), "a module is listed for two reasons"
    unplaced = sorted(package - set(DECIDES) - set(listed))
    assert unplaced == [], f"imported by a file that decides, neither in DECIDES nor NOT_RECERTIFIED: {unplaced}"
    no_longer = sorted(set(listed) - package)
    assert no_longer == [], f"in NOT_RECERTIFIED but imported by no file that decides: {no_longer}"
    assert sorted(set(listed) & set(DECIDES)) == [], "a module that decides is listed as one that does not"


@pytest.mark.parametrize("path", DECIDES)
def test_a_file_that_decides_makes_every_claim_stale(path: str) -> None:
    document = read()
    files = {**document["files"], path: "0" * 64}
    moved = {**document, "files": files, "digest": sources_digest(files)}
    assert path in moved_statistics(moved)
    assert len(stale(moved)) == len(document["claims"])


def test_a_file_the_engine_merely_imports_makes_none_stale() -> None:
    document = read()
    files = {**document["files"], "packages/evals/src/threetears/evals/actions/engine.py": "0" * 64}
    current = {**files, **{path: file_digest(path) for path in DECIDES}}
    assert stale({**document, "files": current, "digest": sources_digest(current)}) == []


def test_a_record_of_files_not_the_one_it_was_written_with_is_stale() -> None:
    document = read()
    current = {**document["files"], **{path: file_digest(path) for path in DECIDES}}
    assert len(stale({**document, "files": current, "digest": "0" * 64})) == len(document["claims"])
