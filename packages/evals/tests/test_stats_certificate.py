"""The statistics certificate is current and every claim in it clears its target (``stats_certificate.py``).

The evals reading's large error-rate claims under the null (a comparison continued to five reads separates at most α,
an interval covers what it states, an engine comparison drained by its operator does not lean) are certified rather
than simulated on every build: the certification command counts each claim and writes the certificate with the digest
of every repository file the certification imports, derived from the code. Here, in seconds,
the certificate is held to the files that decide its claims: when any has changed since it was certified its claims are stale, and this
fails naming the files, the claims and the command that certifies again. Those are the files that compute a reading or state a claim
(``COUNTED``), here and at a tag alike (``tests/enforcement/test_a_tag_carries_a_current_statistics_certificate.py``); the
rest of what the certification imports may change without a re-certification. Every claim's count is
read again against its target, so a certificate written with a claim that fails cannot pass either.
"""

from __future__ import annotations

import ast
import hashlib
import os
import subprocess
import sys
from collections.abc import Mapping

import pytest

from packages.evals.tests.stats_certificate import (
    CERTIFICATE,
    CLAIMS,
    COMMAND,
    COUNTED,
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
    assert sorted(set(COUNTED) - set(closure())) == []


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
    assert sorted(support - set(COUNTED)) == []


_SRC = "packages/evals/src/threetears/evals/"

#: The package modules a deciding file imports whose change makes no certificate stale, here or at a tag, under why.
#: A module that computes, draws or selects what a claim counts belongs in ``DECIDES`` instead, or in ``FOR_A_READER`` where no decision reads it.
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
    "which measures and bars a declaration may name, no part of which measures a family holds": (
        "kernel/carried_measures.py",
        "kernel/host/bars.py",
    ),
    "what a candidate runs through, before any result": (
        "kernel/cassettes.py",
        "kernel/world_session.py",
        "schema/call_ledger.py",
        "schema/subject.py",
    ),
    "how a claim is graded, its calls and its failures: the certified claim draws are given their grades": (
        "kernel/claims/call_sink.py",
        "kernel/claims/cuts.py",
        "kernel/claims/failures.py",
        "kernel/claims/verification.py",
        "kernel/claims/web.py",
        "kernel/host/apparatus.py",
        "schema/completion.py",
        "schema/reference.py",
        "schema/web_search.py",
    ),
    "mostly shapes; the members that decide a certified count are pinned by test_the_members_that_decide_are_the_ones_pinned": (
        "analysis/bundle/schema.py",  # whether an aspect asks a question, and on time, which the bet's lean follows
        "schema/models.py",  # the evidence a claim read's draw is seeded by a digest of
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
        "schema/versioning.py",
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
        "schema/goal_grammar.py",  # by which name a declared check no trial was read on is listed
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
    imported = imported_files(COUNTED)
    package = {path for path in imported if path.startswith(_SRC)}
    listed = [_SRC + path for paths in NOT_RECERTIFIED.values() for path in paths]
    assert len(listed) == len(set(listed)), "a module is listed for two reasons"
    unplaced = sorted(package - set(COUNTED) - set(listed))
    assert unplaced == [], f"imported by a file that decides, in neither counted list nor NOT_RECERTIFIED: {unplaced}"
    no_longer = sorted(set(listed) - package)
    assert no_longer == [], f"in NOT_RECERTIFIED but imported by no file that decides: {no_longer}"
    assert sorted(set(listed) & set(COUNTED)) == [], "a module that decides is listed as one that does not"


#: The members a certified count reads of modules too large to certify again whenever they change, each by its source's
#: digest. ``Class.*`` is the names the class declares, so a field added to what the evidence digest hashes is seen too.
#: A pin moves only in a change that certifies again: moved alone, it hides the change it is there to show.
PINNED: Mapping[str, Mapping[str, str]] = {
    "analysis/bundle/schema.py": {
        "asks_a_question": "a3021d6950e22544ba874ca067739a5ba64160f213f9c1e77262ece50f67e95a",
        "late_criteria": "aac3f6554ce0bf6cd9e5e2f6d622b324d1c7eb24aa75b16534e106cfb347950e",
        "_ordered": "369dfd5088a415557c1147a9a148160196d3d6de3b37493a832ce8170a508ecc",
        "_instant": "f78f244d169a286c32d52c878b9e7912d2acdd8e7ad8215ba5f7f829d88e2e50",
    },
    "schema/models.py": {
        "ClaimEvidence.provenance_free": "58f6df209b3f3f4520bef80754d25c353bcc854393d73b747a3a99a1d98fadc7",
        "ClaimEvidence._outside_the_digest": "71352740d997d880c07137efa86eabffe1a862bb413be6e783fcb971ed5b9dff",
        "ClaimEvidence.DOCUMENT_PROVENANCE": "e22bf8a6a339e7bf26370f3d550aee98df5c58caf39928adf1c5ba6207a4c485",
        "ClaimEvidence.*": "d6934c717c1cfda6cd50e9d5fb593c757edc2180428b914b950fbf8e08c051c9",
        "ClaimEvidence.segmentation": "a91c148c6e98cc94737f176509f1ed86b3bdd1ab5857f71d66eaff2731457313",
        "ClaimEvidence.segments": "524ed04acd723ea62a52f3f97a3d607156ae7d7b689a6df40889a76ec90d891f",
        "ClaimEvidence.documents": "5383ad7694d97453bcc31c0db9df391a1e28a9999ef8764bf85c5508bacc1897",
        "ClaimEvidence.session": "05e04d8f8b682ad9b311412b2eb27d60ec70ac4eba2ed5eca54ec6daff44aced",
        "EvidenceDocument.*": "9b942f456f68f5c98fd0eea8fb9d7d6a7d8739c49aeb8f13debf6a29d51e1389",
        "EvidenceDocument.id": "50fb52f121d825580ba633cece56d98a27fdd47026c878e591838ba6dc3db14b",
        "EvidenceDocument.provenance": "30b99c8c89d8ce6745589de27b61a235cdfa873a73157a8b5b1b7adc6378f5c1",
        "EvidenceDocument.title": "f2696d478827b4854ef05bca6757331a76e333ac00ea34c61a1f1cdbbfe3ce3a",
        "EvidenceDocument.url": "a5ba7457098b92258ed9883c1a34fecaae54f6b005bcb261bb05d99bd079b773",
        "EvidenceDocument.text": "7c4e5fed4fc480e4a5148a6b130d25426ca84469f4fa19edaca171fbc7ae2e00",
        "EvidenceDocument.overrides": "894c8bf9bde5a09bd918c00719e0cf02a2c6f533da5fa86c2e509432cf5f0ee5",
    },
    "schema/claims.py": {
        "Segment.*": "853e6748752d71e1bdbfa70462a28bcf6cc0910ca50bcaa1bd3e24c5406b339c",
        "Segment.text": "6324ed791a40d2c67cc829c8a07cd929d0788a9596f3a39403f6e3e261f1b6f4",
        "Segment.unit": "a406b3a65c750312f321a09bfe47652a8a33edab39ff531d8bec5b160af2b5ee",
        "Segment.tags": "c407c68f4623955b3f7ac912a7aa5160c63545906b75ee530072c89750bba33d",
    },
}


def _declared(body: list[ast.stmt]) -> dict[str, ast.stmt]:
    """What a module's or a class's body declares, by name: its functions, classes and assignments."""
    found: dict[str, ast.stmt] = {}
    for statement in body:
        if isinstance(statement, ast.FunctionDef | ast.ClassDef):
            found[statement.name] = statement
        elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
            found[statement.target.id] = statement
        elif isinstance(statement, ast.Assign):
            found.update({target.id: statement for target in statement.targets if isinstance(target, ast.Name)})
    return found


def _moved_members(source: str, pinned: Mapping[str, str]) -> dict[str, str]:
    """The members of ``pinned`` whose source in ``source`` is not the one pinned, each with its digest now, trailing
    whitespace aside; ``gone`` for one it no longer declares."""
    lines = source.splitlines()
    module = _declared(ast.parse(source).body)
    moved: dict[str, str] = {}
    for member, digest in pinned.items():
        owner, _, name = member.rpartition(".")
        within = module.get(owner)
        names = _declared(within.body) if isinstance(within, ast.ClassDef) else {} if owner else module
        if name == "*" and names:
            text = "\n".join(sorted(key for key, node in names.items() if isinstance(node, ast.AnnAssign)))
        elif name in names:
            node = names[name]
            text = "\n".join(line.rstrip() for line in lines[node.lineno - 1 : node.end_lineno])
        else:
            moved[member] = "gone"
            continue
        if (now := hashlib.sha256(text.encode()).hexdigest()) != digest:
            moved[member] = now
    return moved


@pytest.mark.parametrize("path", PINNED)
def test_the_members_that_decide_are_the_ones_pinned(path: str) -> None:
    moved = _moved_members((ROOT / _SRC / path).read_text(), PINNED[path])
    assert not moved, (
        f"{path}: members a certified count reads are not the ones pinned:\n  "
        + "\n  ".join(f"{member}: {digest}" for member, digest in moved.items())
        + f"\nCertify again from the repository's root ({COMMAND}), then move each pin in PINNED to the digest above."
    )


def test_a_pin_sees_its_member_change_and_nothing_else() -> None:
    source = """
LIMIT = 1

def decides(x):
    return x > LIMIT

class Evidence:
    text: str = "a"

    def dump(self):
        return self.text

    def other(self):
        return 1
"""
    unset = dict.fromkeys(("decides", "Evidence.dump", "Evidence.text", "Evidence.*"), "")
    pins = _moved_members(source, unset)
    assert list(pins) == list(unset) and "gone" not in pins.values()
    assert _moved_members(source, pins) == {}

    def moved_by(old: str, new: str) -> list[str]:
        assert source.count(old) == 1
        return list(_moved_members(source.replace(old, new), pins))

    assert moved_by("LIMIT = 1\n", "LIMIT = 1\n\n\ndef added():\n    return 2\n") == []
    assert moved_by("return 1\n", "return 2\n") == []
    assert moved_by("return x > LIMIT\n", "return x > LIMIT  \n") == []
    assert moved_by("x > LIMIT", "x >= LIMIT") == ["decides"]
    assert moved_by("return self.text", "return self.text * 2") == ["Evidence.dump"]
    assert moved_by('= "a"', '= "b"') == ["Evidence.text"]
    assert moved_by('= "a"\n', '= "a"\n    more: int = 0\n') == ["Evidence.*"]
    assert moved_by("def decides", "def renamed") == ["decides"]


@pytest.mark.parametrize("path", COUNTED)
def test_a_file_that_decides_makes_every_claim_stale(path: str) -> None:
    document = read()
    files = {**document["files"], path: "0" * 64}
    moved = {**document, "files": files, "digest": sources_digest(files)}
    assert path in moved_statistics(moved)
    assert len(stale(moved)) == len(document["claims"])


def test_a_file_the_engine_merely_imports_makes_none_stale() -> None:
    document = read()
    files = {**document["files"], "packages/evals/src/threetears/evals/actions/engine.py": "0" * 64}
    current = {**files, **{path: file_digest(path) for path in COUNTED}}
    assert stale({**document, "files": current, "digest": sources_digest(current)}) == []


def test_a_record_of_files_not_the_one_it_was_written_with_is_stale() -> None:
    document = read()
    current = {**document["files"], **{path: file_digest(path) for path in COUNTED}}
    assert len(stale({**document, "files": current, "digest": "0" * 64})) == len(document["claims"])
