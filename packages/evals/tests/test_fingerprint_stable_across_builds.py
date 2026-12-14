"""A version 2 fingerprint and the page JSON are the same across Python builds.

A bundle's fingerprint is now ``v3:``, over the evidence it was assembled from, which no computed float reaches
(``test_evidence_fingerprint.py``). What this file holds is what was stored before that and what is still served: a
``v2:`` fingerprint, asked for through ``like="v2:"``, hashes the bundle's own document with every float rounded, and
the campaign bundle's fingerprint and the page JSON round theirs the same way.

The bundle's intervals and multipliers come from C maths (``math.lgamma``, ``math.exp``, ``NormalDist().inv_cdf``)
whose last bits differ between two builds of one Python: a uv-managed CPython 3.14.6 and Debian's give
``NormalDist().inv_cdf(0.975)`` as ``...0534`` and ``...0536``. Hashed in full, one evidence fingerprinted
differently on a laptop and in a container, and a frozen case re-frozen on the other was refused as moved evidence.
Pinned here:

- **The helper**: :func:`identity_json` is canonical JSON with every float, at any depth, to twelve significant
  figures; ``-0.0`` is ``0.0``; NaN and the infinities are their one token each; nothing else moves.
- **A bundle moved by a ULP fingerprints alike** (but for a figure on a twelfth-figure rounding boundary, which the
  toy's are not): every nonzero float of the toy corpus's bundle nudged one ULP up, or down,
  leaves the ``v2:`` fingerprint as it was, the aspect's and the campaign's; and the same holds for the readings the
  page JSON serves, and for a chart's figures, which every form of the page (the kit's ``data-chart`` JSON in the
  HTML, the static page's SVG, Markdown, JSON) serves alike.
- **A build whose C maths differs fingerprints alike**: a fresh interpreter whose ``math`` and ``NormalDist`` answer
  one ULP off assembles the toy campaign to the same ``v2:`` fingerprint and serves the same page JSON, while the
  unrounded digest moves, which is the defect.
- **A real difference still moves it**: a statistic changed in its tenth figure is another fingerprint.
- **A fingerprint stored before the rounding still matches**: an unprefixed (version 1) fingerprint is compared as it
  was taken, by a bundle, a campaign's frame and an inspection.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from typing import Any

from threetears.evals.analysis.report.serialize import ReportFormat

import pytest

from threetears.evals.analysis import campaign_report, serialize_report
from threetears.evals.analysis.service import assemble_campaign_bundle
from threetears.evals.analysis.bundle.schema import BundleInspection, evidence_digest
from threetears.evals.analysis.campaign_bundle import CampaignBundle
from threetears.evals.analysis.campaign_readings import CampaignReadings
from threetears.evals.analysis.report.model import CampaignReport, ChartBlock, ReportBlock, TableBlock
from threetears.evals.schema.hashing import (
    UnhashableContentError,
    canonical_digest,
    canonical_json,
    identity_digest,
    identity_json,
    round_figures,
)
from packages.evals.tests.fixtures.toyhost.campaign import toyhost_bundle
from packages.evals.tests.report_shapes_support import s1_change
from packages.evals.tests.report_support import toy_campaign_host
from packages.evals.tests.test_package_matrix import REPO_ROOT

#: What the bundle's fingerprint leaves out, as version 1 did, and what no build of that version wrote: the lever
#: names (``lever_names``), which a page reads and a build since writes only when a lever is named.
_NOT_EVIDENCE = ("package_version", "first_result_at", "lever_names")


def _v1_aspect(document: dict[str, Any]) -> str:
    """An aspect bundle's fingerprint as version 1 took it: every float in full, no prefix, over the document as a build
    of that version wrote it, so with no census pricing (``scoreboard[].pricing``) and no lever names, which no such
    build read."""
    held = {key: value for key, value in document.items() if key not in _NOT_EVIDENCE}
    if "scoreboard" in held:
        held["scoreboard"] = [
            {key: value for key, value in row.items() if key != "pricing"} for row in held["scoreboard"]
        ]
    return canonical_digest(held)


def _v1_campaign(document: dict[str, Any]) -> str:
    """A campaign bundle's fingerprint as version 1 took it, from its stored document: as a build of that version
    wrote it, at shape 2 at the latest, so with no figures across aspects in its readings."""
    frame = {key: value for key, value in document.items() if key != "aspects"}
    if frame.get("schema_version") == 3:
        readings = {key: value for key, value in frame["readings"].items() if key != "aggregate"}
        frame = {**frame, "schema_version": 2, "readings": readings}
    frame["aspects"] = [
        {"aspect": aspect["aspect"], "fingerprint": _v1_aspect(aspect)} for aspect in document["aspects"]
    ]
    return canonical_digest(frame)


def _nudged(node: Any, toward: float) -> Any:
    """``node`` with every nonzero float, at any depth, one ULP toward ``toward``.

    Zero stays zero: one ULP of it is a subnormal, an absolute step no relative rounding absorbs, and a zero in a
    bundle is an exact result (a mean of zero costs, an empty share), never a C maths one whose last bit varies.
    """
    if isinstance(node, float):
        return math.nextafter(node, toward) if node != 0 else node
    if isinstance(node, dict):
        return {key: _nudged(value, toward) for key, value in node.items()}
    if isinstance(node, list):
        return [_nudged(value, toward) for value in node]
    return node


def _floats(node: Any) -> list[float]:
    """Every float in ``node``, at any depth."""
    if isinstance(node, float):
        return [node]
    if isinstance(node, dict):
        return [found for value in node.values() for found in _floats(value)]
    if isinstance(node, list):
        return [found for value in node for found in _floats(value)]
    return []


def _toy_campaign() -> tuple[Any, Any, CampaignBundle]:
    """The toy host holding its corpus campaign, the campaign, and the campaign bundle a writer would read."""
    host, campaign = toy_campaign_host()
    return host, campaign, assemble_campaign_bundle(host, campaign.id, campaign.scope_id)


# =============================================================================
# The helper
# =============================================================================


def test_a_float_is_rounded_to_twelve_significant_figures_and_a_typed_one_is_unchanged() -> None:
    assert round_figures(1.9599639845400536) == round_figures(1.9599639845400534) == 1.95996398454
    assert round_figures(0.030000000000000002) == 0.03
    assert round_figures(123456789.01234567) == 123456789.012
    assert round_figures(1.2345678901234e-20) == 1.23456789012e-20
    for typed in (0.7, 2.5, 0.05, 100.0, 1e-9, 0.0):
        assert round_figures(typed) == typed


def test_minus_zero_is_zero_and_nan_and_the_infinities_are_one_token_each() -> None:
    assert math.copysign(1.0, round_figures(-0.0)) == 1.0
    assert identity_json({"x": -0.0}) == identity_json({"x": 0.0}) == '{"x":0.0}'
    assert identity_json([math.nan, math.inf, -math.inf]) == "[NaN,Infinity,-Infinity]"
    assert identity_json([math.nan]) == canonical_json([math.nan]), "NaN hashes as it did"


def test_every_float_at_any_depth_is_rounded_and_nothing_else_moves() -> None:
    nested = {"b": [1, True, None, "0.10000000000000001", (0.1 + 0.2, {"c": 1 / 3})], "a": 2.5}
    assert identity_json(nested) == ('{"a":2.5,"b":[1,true,null,"0.10000000000000001",[0.3,{"c":0.333333333333}]]}'), (
        "keys sorted, ints, bools, None and strings as they were, a tuple as a list"
    )
    assert identity_json({"b": 1, "a": 2}) == identity_json({"a": 2, "b": 1}), "key order is irrelevant"
    assert identity_digest(nested) == identity_digest(
        {"a": 2.5, "b": [1, True, None, "0.10000000000000001", [0.3, {"c": 0.333333333333}]]}
    )
    assert identity_json({"n": 7}) == canonical_json({"n": 7}), "an int is not a float"


def test_a_value_json_cannot_encode_is_refused_as_canonical_json_refuses_it() -> None:
    with pytest.raises(UnhashableContentError):
        identity_json({"when": object()})


# =============================================================================
# One ULP: the same fingerprint, the same page JSON
# =============================================================================


@pytest.mark.parametrize("toward", [math.inf, -math.inf], ids=["up", "down"])
def test_every_float_of_a_bundle_moved_one_ulp_leaves_its_fingerprint(toward: float) -> None:
    bundle = toyhost_bundle()
    document = bundle.to_dict()
    nudged = _nudged(document, toward)
    assert len(_floats(document)) > 100, "the toy corpus's bundle carries its statistics"
    assert _v1_aspect(nudged) != _v1_aspect(document), "a ULP moves the unrounded digest: the defect"

    v2 = bundle.fingerprint(like="v2:")
    assert v2.startswith("v2:")
    assert evidence_digest(nudged, like="v2:") == evidence_digest(document, like="v2:") == v2
    # Version 3 reads no computed float at all.
    assert evidence_digest(nudged) == evidence_digest(document) == bundle.fingerprint()


@pytest.mark.parametrize("toward", [math.inf, -math.inf], ids=["up", "down"])
def test_every_float_of_a_campaign_bundle_moved_one_ulp_leaves_its_fingerprint(toward: float) -> None:
    _, _, bundle = _toy_campaign()
    document = bundle.to_dict()
    nudged = _nudged(document, toward)
    assert _v1_campaign(nudged) != _v1_campaign(document)

    # The campaign's fingerprint is its frame's, which names each aspect by its fingerprint: every aspect's document
    # and the frame's own floats, each moved one ULP, leave it.
    assert [evidence_digest(aspect) for aspect in nudged["aspects"]] == [
        aspect.fingerprint() for aspect in bundle.aspects
    ]
    frame = _nudged(bundle.frame(), toward)
    assert frame != bundle.frame(), "the frame's readings carry floats"
    # In version 3 of the campaign's numbering, which hashes the frame with every float rounded; `v4:` is over the
    # evidence and reads no computed float (`test_evidence_fingerprint.py`).
    nudged_bundle = CampaignBundle.from_frame(frame, bundle.aspects)
    assert nudged_bundle.fingerprint(like="v3:") == bundle.fingerprint(like="v3:")
    assert bundle.fingerprint(like="v3:").startswith("v3:")


@pytest.mark.parametrize("toward", [math.inf, -math.inf], ids=["up", "down"])
def test_readings_moved_one_ulp_serve_the_same_page_json(toward: float) -> None:
    host, campaign, _ = _toy_campaign()
    report = campaign_report(host, campaign.id, campaign.scope_id)
    assert isinstance(report, CampaignReport)
    readings = report.readings.to_dict()
    nudged = report.model_copy(update={"readings": CampaignReadings.model_validate(_nudged(readings, toward))})
    assert nudged.readings.to_dict() != readings, "the readings did move"

    assert json.dumps(nudged.json_document()) == json.dumps(report.json_document())


def _figures_nudged(blocks: list[ReportBlock], toward: float) -> list[ReportBlock]:
    """``blocks`` with every float of every chart and table among them one ULP toward ``toward`` (a table's interval
    cells are what its glyphs draw), each validated again."""
    return [
        type(block).model_validate(_nudged(block.model_dump(), toward))
        if isinstance(block, ChartBlock | TableBlock)
        else block
        for block in blocks
    ]


def _page_nudged(report: CampaignReport, toward: float) -> CampaignReport:
    """``report`` with its own and every aspect page's charts and tables nudged (:func:`_figures_nudged`)."""
    folds = [
        fold.model_copy(
            update={"report": fold.report.model_copy(update={"blocks": _figures_nudged(fold.report.blocks, toward)})}
        )
        for fold in report.aspects
    ]
    return report.model_copy(update={"blocks": _figures_nudged(report.blocks, toward), "aspects": folds})


def _glyph_cells(report: CampaignReport) -> list[Any]:
    """Every interval cell a glyph draws, on the page and in its folds."""
    blocks = [*report.blocks, *(block for fold in report.aspects for block in fold.report.blocks)]
    return [
        cell
        for block in blocks
        if isinstance(block, TableBlock)
        for row in block.rows
        for cell in row.values()
        if cell.low is not None and cell.zero_line
    ]


@pytest.mark.parametrize("toward", [math.inf, -math.inf], ids=["up", "down"])
def test_charts_and_tables_moved_one_ulp_serve_the_same_page_in_every_form(toward: float) -> None:
    """A chart's figures and a table's intervals are computed, so their last bits differ between builds: the kit's
    ``data-chart`` JSON serves them to twelve figures, as the page's JSON form does, the static page's SVG and each
    interval glyph round their coordinates there first, and every form of the page is the same bytes."""
    shape = s1_change()
    report = campaign_report(shape.host(), shape.campaign.id, shape.campaign.scope_id)
    assert isinstance(report, CampaignReport)
    charts = [block for block in report.blocks if isinstance(block, ChartBlock) and block.kit_chart() is not None]
    assert [
        value for chart in charts for value in _floats(list(chart.kit_chart() or ())) if round_figures(value) != value
    ], "the page draws a chart whose figures run past twelve"
    nudged = _page_nudged(report, toward)
    assert [block.kit_chart() for block in nudged.blocks if isinstance(block, ChartBlock)] != [
        chart.kit_chart() for chart in charts
    ], "the charts did move"
    assert _glyph_cells(report), "the page draws an interval glyph"
    assert _glyph_cells(nudged) != _glyph_cells(report), "the glyphs' intervals did move"

    reads: tuple[tuple[ReportFormat, bool], ...] = (
        ("html", False),
        ("html", True),
        ("markdown", False),
        ("json", False),
    )
    for form, static in reads:
        assert serialize_report(nudged, form, static=static) == serialize_report(report, form, static=static), form


def test_the_page_json_serves_every_figure_to_twelve_figures_and_a_declared_one_unchanged() -> None:
    host, campaign, _ = _toy_campaign()
    report = campaign_report(host, campaign.id, campaign.scope_id)
    assert isinstance(report, CampaignReport)
    served = report.json_document()["readings"]
    assert isinstance(served, dict)
    computed = report.readings.to_dict()
    assert [value for value in _floats(computed) if round_figures(value) != value], "the toy's readings run long"
    assert all(round_figures(value) == value for value in _floats(report.json_document()))
    assert served["alpha"] == computed["alpha"]
    assert [bar["bar"] for bar in served["bars"]] == [bar["bar"] for bar in computed["bars"]]
    assert [round_figures(bar["value"]) for bar in computed["bars"] if bar["value"] is not None] == [
        bar["value"] for bar in served["bars"] if bar["value"] is not None
    ]


# =============================================================================
# A build whose C maths answers one ULP off
# =============================================================================

#: Run in a fresh interpreter, since the stats module caches what it computed: ``math``'s transcendental functions
#: and ``NormalDist``'s two maths methods answer one ULP toward ``argv[1]`` (or as they do, for ``none``), then the
#: toy campaign, rated, is assembled and its page served.
_ANOTHER_BUILD = """
import json, math, sys
from statistics import NormalDist

step = sys.argv[1]
if step != "none":
    toward = math.inf if step == "up" else -math.inf

    def nudged(compute):
        def call(*args, **kwargs):
            value = compute(*args, **kwargs)
            return math.nextafter(value, toward) if math.isfinite(value) and value != 0 else value
        return call

    for name in ("lgamma", "exp", "log", "log1p", "expm1", "erf", "erfc"):
        setattr(math, name, nudged(getattr(math, name)))
    NormalDist.inv_cdf = nudged(NormalDist.inv_cdf)
    NormalDist.cdf = nudged(NormalDist.cdf)

from threetears.evals.analysis import campaign_report
from threetears.evals.analysis.service import assemble_campaign_bundle
from threetears.evals.run import rate_result
from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_JUDGED_DIMENSION
from packages.evals.tests.report_support import toy_campaign_host

host, campaign = toy_campaign_host()
# A person's rating agreeing with every judged result, so the judge's tier carries calibration bounds too.
for run_id in campaign.run_ids:
    for result in host.storage.query_eval_results_by_run(run_id, campaign.scope_id):
        score = result.judge_score(TOYHOST_JUDGED_DIMENSION)
        if score is not None:
            rate_result(
                host.storage, result_id=result.id, scope_id=campaign.scope_id, rubric_dim=TOYHOST_JUDGED_DIMENSION,
                rater="reviewer-1", rater_kind="person", score=score.score, reason="read it against the source",
            )
bundle = assemble_campaign_bundle(host, campaign.id, campaign.scope_id)
print(json.dumps({
    "fingerprint": bundle.fingerprint(like="v3:"),
    "document": bundle.to_dict(),
    "page": campaign_report(host, campaign.id, campaign.scope_id).json_document(),
}))
"""


def _on_another_build(step: str) -> dict[str, Any]:
    completed = subprocess.run(
        [sys.executable, "-c", _ANOTHER_BUILD, step],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    answer: dict[str, Any] = json.loads(completed.stdout.strip().splitlines()[-1])
    return answer


def test_a_build_whose_c_maths_answers_one_ulp_off_fingerprints_and_serves_alike() -> None:
    this = _on_another_build("none")
    for step in ("up", "down"):
        other = _on_another_build(step)
        assert _v1_campaign(other["document"]) != _v1_campaign(this["document"]), (
            f"one ULP {step} moves the unrounded digest, so this build differs as two real ones do"
        )
        assert other["fingerprint"] == this["fingerprint"]
        assert json.dumps(other["page"]) == json.dumps(this["page"])


# =============================================================================
# A real difference is still a difference
# =============================================================================


def test_a_statistic_changed_in_its_tenth_figure_is_another_version_2_fingerprint() -> None:
    """The version 2 pre-image is the bundle's document, so a statistic past the rounding moves it. A ``v3:``
    fingerprint is over the evidence, which a statistic is not: it stays (#1062)."""
    bundle = toyhost_bundle()
    document = bundle.to_dict()
    moved = False

    def change_one(node: Any) -> Any:
        nonlocal moved
        if isinstance(node, dict):
            out = {}
            for key, value in node.items():
                if not moved and key == "ci_high" and isinstance(value, float) and value != 0:
                    out[key] = value * (1 + 1e-10)
                    moved = True
                else:
                    out[key] = change_one(value)
            return out
        if isinstance(node, list):
            return [change_one(value) for value in node]
        return node

    changed = change_one(document)
    assert moved
    assert evidence_digest(changed, like="v2:") != bundle.fingerprint(like="v2:")
    assert evidence_digest(changed) == bundle.fingerprint()


# =============================================================================
# A fingerprint stored before the rounding
# =============================================================================


def test_a_fingerprint_stored_in_an_earlier_version_never_matches_and_names_no_bundle() -> None:
    """A version 1 (unprefixed) fingerprint was taken over a bundle of a shape no build reads, so none computes one
    again (no back compat, owner ruling 2026-11-11): recorded on an analysis it reads as not reproducing, and a frame
    naming its aspects by one is refused, so what holds either is regenerated."""
    bundle = toyhost_bundle()
    v1 = _v1_aspect(bundle.to_dict())

    inspected = BundleInspection.over(bundle, analysis_id="a", recorded_fingerprint=v1)
    assert (inspected.reproduces_generation, inspected.mismatch_cause) == (False, "package_shape")
    _, _, campaign = _toy_campaign()
    stored = {
        **campaign.frame(),
        "aspects": [{"aspect": a.aspect, "fingerprint": _v1_aspect(a.to_dict())} for a in campaign.aspects],
    }
    with pytest.raises(ValueError, match="names aspects"):
        CampaignBundle.from_frame(stored, campaign.aspects)


def _another(fingerprint: str) -> str:
    """``fingerprint`` with its last digit changed: a fingerprint of some other bundle, in the same version."""
    return fingerprint[:-1] + ("0" if fingerprint[-1] != "0" else "1")


def test_a_stored_fingerprint_of_another_bundle_does_not_match_in_either_version() -> None:
    bundle = toyhost_bundle()
    for recorded in (bundle.fingerprint(), _v1_aspect(bundle.to_dict())):
        inspected = BundleInspection.over(bundle, analysis_id="a", recorded_fingerprint=_another(recorded))
        assert inspected.reproduces_generation is False
