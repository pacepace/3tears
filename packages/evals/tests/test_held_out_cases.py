"""The held-out writer cases (``tests/fixtures/writer_cases/held_out/``) read, stay apart from rung 5's, and all sit
on the held-out side.

An acceptance run reads one directory holding rung 5's eleven cases and these twenty-one, at a held-out share of 0.99
(the directory's ``README.md``). These tests hold what that run relies on: every file reads as a writer case, no name
is two cases, no two files freeze one source (the mint would count them as one case), every group lands held-out at
0.99, and the cases the export rebuilds from the package's fixtures are the ones committed: every figure the same to
twelve places and without the build's ``package_version``, and every snapshot id the same but where :data:`PLATFORM_BOUND` says.
"""

from __future__ import annotations

import json
import platform

import pytest
from packages.evals.tests.fixtures.writer_cases.export_held_out_cases import (
    DOW_RUNGS,
    HELD_OUT_DIR,
    MINTED_CASES,
    DowRung,
    held_out_path,
    reproducible_cases,
)
from packages.evals.tests.fixtures.writer_cases.export_writer_cases import CASES_DIR
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from threetears.evals.harness.writer_cases import WriterCaseFile
from threetears.evals.harness.writer_cases import read_writer_cases
from threetears.evals.ops.report_writer.writer_bank import writer_group_side
from threetears.evals.schema.hashing import identity_json
from packages.evals.tests.json_support import json_at

#: The held-out share the acceptance run is launched at.
ACCEPTANCE_FRACTION = 0.99

#: How many held-out cases the acceptance run needs, rung 5's and these together.
ACCEPTANCE_CASES = 32

#: Where the reproducible cases were minted: the machine and its C library.
MINTED_ON = "aarch64-glibc-2.39"

#: This platform, as :data:`MINTED_ON` names one.
PLATFORM_KEY = f"{platform.machine()}-{'-'.join(platform.libc_ver())}"

#: The cases whose snapshot id may move off the platform that minted them. A snapshot's id hashes its report input with
#: every float in full (``report_input_document_digest``), and these two inputs hold statistics whose last digits the
#: platform's maths library decides (the hot-path oracle's platform note); every other figure agrees to twelve. Another
#: platform's library may agree with the minting one's, so they may move there, and no other case may.
PLATFORM_BOUND = frozenset({"s1", "hot-path-scaled"})


def _held_out() -> tuple[WriterCaseFile, ...]:
    return read_writer_cases(HELD_OUT_DIR)


def _union() -> tuple[WriterCaseFile, ...]:
    return (*read_writer_cases(CASES_DIR), *_held_out())


def test_every_held_out_file_reads_as_a_writer_case_under_its_own_name() -> None:
    cases = _held_out()
    assert len(cases) == 21
    assert {case.format for case in cases} == {"writer-case/1"}
    assert sorted(path.name for path in HELD_OUT_DIR.glob("*.json.gz")) == sorted(
        held_out_path(case.name).name for case in cases
    )


def test_no_name_is_two_cases_across_rung_five_and_the_held_out_cases() -> None:
    names = [case.name for case in _union()]
    assert len(names) == len(set(names)), sorted(name for name in names if names.count(name) > 1)


def test_no_two_cases_freeze_one_source() -> None:
    # A mint keys a case by the campaign its snapshot froze, or a bare input's digest: two files of one source would
    # be minted as one case, and the run would read fewer cases than the directory holds.
    sources = [case.snapshot.campaign_id or case.snapshot.report_input_digest for case in _union()]
    assert len(sources) == len(set(sources))


def test_cases_of_one_campaign_are_one_group_withholding_one_note() -> None:
    # The mint's key misses a bare input copied from a campaign (it keys one by campaign id, the other by digest), so
    # the campaign each report input names is read too. Cases naming one campaign are a reference and its reshapings:
    # they sit in one group, so one side, and withhold the same notes, so none reads the note reasoned on its campaign.
    seen: dict[str, WriterCaseFile] = {}
    clashes = []
    for case in _union():
        campaign = str(json_at(case.snapshot.report_input, "meta", "campaign"))
        first = seen.setdefault(campaign, case)
        if (first.group or first.name, sorted(first.withhold)) != (case.group or case.name, sorted(case.withhold)):
            clashes.append(f"{first.name!r} and {case.name!r} both report on {campaign!r}")
    assert clashes == []


def test_every_held_out_group_lands_held_out_and_the_union_holds_enough() -> None:
    dev = sorted(
        {
            case.group or case.name
            for case in _held_out()
            if writer_group_side(case.group or case.name, ACCEPTANCE_FRACTION) != "held_out"
        }
    )
    assert dev == []
    held_out = [
        case for case in _union() if writer_group_side(case.group or case.name, ACCEPTANCE_FRACTION) == "held_out"
    ]
    assert len(held_out) >= ACCEPTANCE_CASES


def test_no_row_a_case_froze_gives_a_reason_its_own_figures_deny() -> None:
    """A writer is measured on these rows, so what one says of why it reads as it does is what it holds."""
    denied = []
    for case in _union():
        for aspect in ReportInput.model_validate(case.snapshot.report_input).aspects:
            for row in aspect.readings:
                why, figure, held = row.why or "", row.p_holm, row.interval
                if (
                    ("more than luck read on its own" in why and (figure is None or figure <= SIGNIFICANCE_ALPHA))
                    or ("is a lead" in why and figure is not None)
                    or ("reaches zero" in why and held is not None and not held[0] <= 0 <= held[1])
                    or ("is shown to stay within" in why and not row.within_margin)
                    or (" is shown: " in why and row.reading not in ("better", "worse"))
                    or (" is shown: " not in why and why and row.reading in ("better", "worse"))
                ):
                    denied.append((case.name, aspect.id, row.arm, figure, held, why))
    assert denied == []


def _figures(case: WriterCaseFile) -> str:
    """The case as the house rule compares it, every float to twelve figures, without the snapshot's id and its
    report input's digest, which hash the input's floats in full."""
    document = json.loads(case.to_json())
    for derived in ("id", "report_input_digest"):
        del document["snapshot"][derived]
    return identity_json(_without_build_identity(document))


def _without_build_identity(value: object) -> object:
    """``value`` with every ``package_version`` dropped: a bundle names the build that assembled it, which moves at
    every version bump and says nothing about the case (the hot-path oracle leaves it out the same way)."""
    if isinstance(value, dict):
        return {key: _without_build_identity(item) for key, item in value.items() if key != "package_version"}
    if isinstance(value, list):
        return [_without_build_identity(item) for item in value]
    return value


async def test_the_reproducible_cases_are_the_committed_ones() -> None:
    cases = await reproducible_cases()
    assert len(cases) == len(_held_out()) - len(DOW_RUNGS) - len(MINTED_CASES)
    moved, ids_moved = [], []
    for case in cases:
        committed = WriterCaseFile.read(held_out_path(case.name))
        if _figures(case) != _figures(committed):
            moved.append(case.name)
        if case.snapshot.id != committed.snapshot.id:
            ids_moved.append(case.name)
    assert moved == [], "rebuilt differently: run export_held_out_cases.py and review the diff"
    may_move = frozenset() if PLATFORM_KEY == MINTED_ON else PLATFORM_BOUND
    assert set(ids_moved) <= may_move


@pytest.mark.parametrize("rung", DOW_RUNGS, ids=[rung.name for rung in DOW_RUNGS])
def test_each_dungeons_of_wagons_case_is_its_rungs_campaign(rung: DowRung) -> None:
    case = WriterCaseFile.read(held_out_path(rung.name))
    assert (case.group, case.stratum, case.withhold, case.snapshot.source) == (rung.group, "dow", [], "campaign")


def test_the_production_minted_case_is_the_first_real_one() -> None:
    case = WriterCaseFile.read(held_out_path("discodon-dj-character-01a1b3d4"))
    assert (case.group, case.stratum, case.withhold, case.snapshot.id) == (
        "discodon-dj-character",
        "host",
        [],
        "report-snapshot:e3499f196fcb9ba36fff142cc27f1e3d",
    )
    assert case.minted is not None
    assert len(case.minted.unmatched) == 2
    assert case.minted.withheld == []


def test_the_second_production_minted_case_is_the_judge_shortlist() -> None:
    case = WriterCaseFile.read(held_out_path("discodon-judge-shortlist-01a14544"))
    assert (case.group, case.stratum, case.withhold, case.snapshot.id) == (
        "discodon-judge-shortlist",
        "host",
        [],
        "report-snapshot:a4fa8dd4bdd6875e3967940bfc1ef548",
    )
    assert case.minted is not None
    assert len(case.minted.unmatched) == 2
    assert case.minted.withheld == []


def test_the_third_production_minted_case_is_kairo_models_pilot() -> None:
    case = WriterCaseFile.read(held_out_path("discodon-kairo-models-pilot-01a18f50"))
    assert (case.group, case.stratum, case.withhold, case.snapshot.id) == (
        "kairo",
        "host",
        [],
        "report-snapshot:b5459d4e33ffee95eef5287d635665d9",
    )
    assert case.minted is not None
    assert len(case.minted.unmatched) == 13
    assert case.minted.withheld == []


def test_the_fourth_production_minted_case_is_1017_reasoning_effort() -> None:
    case = WriterCaseFile.read(held_out_path("discodon-1017-reasoning-effort-01a18d4d"))
    assert (case.group, case.stratum, case.withhold, case.snapshot.id) == (
        "kairo",
        "host",
        [],
        "report-snapshot:92ecab984af207fbebfe1438965f38a1",
    )
    assert case.minted is not None
    assert len(case.minted.unmatched) == 11
    assert case.minted.withheld == []


def test_the_fifth_production_minted_case_is_planted_effect() -> None:
    case = WriterCaseFile.read(held_out_path("discodon-planted-effect-01a18b10"))
    assert (case.group, case.stratum, case.withhold, case.snapshot.id) == (
        "kairo",
        "host",
        [],
        "report-snapshot:227bb28e66c11b76f3c30b5ba77709d2",
    )
    assert case.minted is not None
    assert len(case.minted.unmatched) == 11
    assert case.minted.withheld == []


def test_the_sixth_production_minted_case_is_kairo_directives_ab() -> None:
    case = WriterCaseFile.read(held_out_path("discodon-kairo-directives-ab-01a16f8a"))
    assert (case.group, case.stratum, case.withhold, case.snapshot.id) == (
        "kairo",
        "host",
        [],
        "report-snapshot:06a8b98113d6cfa5383760ae0208b0f4",
    )
    assert case.minted is not None
    assert len(case.minted.unmatched) == 10
    assert case.minted.withheld == []


def test_the_seventh_production_minted_case_is_kairo_persona_r1() -> None:
    case = WriterCaseFile.read(held_out_path("discodon-kairo-persona-r1-01a16bd4"))
    assert (case.group, case.stratum, case.withhold, case.snapshot.id) == (
        "kairo",
        "host",
        [],
        "report-snapshot:b6562b153a7d046c381d25ba42b07b4d",
    )
    assert case.minted is not None
    assert len(case.minted.unmatched) == 12
    assert case.minted.withheld == []
