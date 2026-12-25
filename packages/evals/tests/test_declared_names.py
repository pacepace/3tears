"""Names are declared, never derived: an aspect's and an arm's short name, and a goal check's display name.

An aspect declares a ``short_name`` (``Aspect.short_name``), so may an arm (``CampaignArm.short_name``), and a
template a display name per goal check (``EvalTemplate.goal_check_names``). A page prints the declared name. Where
none is declared it prints an aspect's full label, unchanged and never shortened, a check by what it tests
(``Shop cart check``), its expression the glossary's definition of that name (the owner's ruling of 2026-11-07), and computes an arm's short name from what differs from the control. No name is part of anything a run, a cell, a pool
or a pairing keys on, nor of any fingerprint an analysis or a reporter case is checked against: naming an aspect, an
arm or a check changes no reading and stales nothing.

**Runs from before names existed stay poolable.** :data:`PINNED` holds every identity and digest of one fixed
template and campaign as the tree at ``00107a5b7`` computed them (the commit names could first be declared on), byte
for byte. The same fixture without names, and with every name declared, computes them alike today. The stored
documents of the fixture without names are pinned too (:data:`PINNED_DOCUMENTS`): a template and a campaign that
name nothing are written exactly as before.

**A reason a bundle stores is never reworded** (:class:`TestAStoredReasonIsNeverReworded`). The fixture's cost
reading stores :data:`~threetears.evals.analysis.stats.UNIFORM_MOVE_NEEDS_RANGE` as its ``not_separated_reason``, and
the fingerprints read it: the presentation build reworded that constant (05996fcd5) and moved every aspect and
campaign fingerprint here, which no capture of the hot-path oracle carries the reason to catch. A page rewords a
stored reason at render time (:func:`~threetears.evals.analysis.report.words.reason_words`).
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from typing import Any

import pytest
from pydantic import ValidationError

from threetears.evals.analysis import assemble_context_bundle, build_code_only_report
from threetears.evals.analysis.report.campaign.page import build_campaign_report
from threetears.evals.analysis.bundle.schema import AnalysisContextBundle, evidence_digest
from threetears.evals.analysis.campaign_bundle import CampaignBundle, build_campaign_bundle
from threetears.evals.analysis.campaign_readings import campaign_readings, projection_by_repeats
from threetears.evals.actions import eval_catalogue, standard_tools
from threetears.evals.analysis.campaigns import create_campaign, update_campaign
from threetears.evals.analysis.judge_profiles import judged_criteria
from threetears.evals.analysis.cells import CELL_MODEL_VERSION
from threetears.evals.analysis.report.campaign.names import AspectNames, aspect_name, legend
from threetears.evals.analysis.report.serialize_html import campaign_report_html
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.analysis.report.words import reason_words, written_reason
from threetears.evals.analysis.stats import (
    EQUIVALENCE_NEEDS_RANGE,
    GUARDRAIL_HELD_NEEDS_RANGE,
    UNIFORM_MOVE_NEEDS_RANGE,
    UNIFORM_MOVE_OUTSIDE_RANGE,
)
from threetears.evals.analysis.style import measure_name
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.declaration import Aspect, CampaignArm
from threetears.evals.kernel.errors import ValidationFailedError
from threetears.evals.kernel.identity import (
    IDENTITY_VERSION,
    case_set_fingerprint,
    compute_content_hash,
    derive_context_identity,
    derive_variant_identity,
)
from threetears.evals.kernel.metrics import goal_check_measure
from threetears.evals.run import SeedCorpus, definition_drift, seed_eval_definitions
from threetears.evals.run.authoring import update_template
from threetears.evals.run.definition_digests import measured_template_digest, template_digest
from threetears.evals.run.rejudge import judged_template
from threetears.evals.schema.hashing import identity_json
from threetears.evals.schema.models import EvalTemplate, GoalStateOutcome, RoleUsage, utc_now_iso
from threetears.evals.schema.versioning import DURABLE_SCHEMA_MINOR, DURABLE_SCHEMA_VERSION
from threetears.evals.analysis.style import measure_name_of
from packages.evals.tests.campaign_support import ASKED_AT, ASSEMBLED_AT, QUESTION
from packages.evals.tests.factories import (
    fixture_variant_key,
    make_aspect_campaign,
    make_eval_result,
    make_eval_run,
    make_template,
    memory_storage,
    minimal_aspect_design,
)
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.fixtures.toyhost.run import toyhost_template
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import CALLER, TOYHOST_SCOPE, ops_fixture

#: The fixture's two goal checks, each long enough that a page shortening one would show.
CHECKS = ("state.shop.cart.length >= 1", "state.chat.messages.length >= 2")
#: Its two aspects' labels, the second a near-collision of the first, as real campaigns' are.
LABELS = ("Queue discipline under a full queue", "Queue discipline under an empty queue")
#: The names the fixture declares when it declares any.
SHORT_NAMES = {LABELS[0]: "Full queue", LABELS[1]: "Empty queue"}
CHECK_NAMES = {CHECKS[0]: "Cart filled", CHECKS[1]: "Replied twice"}
ARMS = ("production", "candidate")
#: The short names the fixture's arms declare when it declares any names.
ARM_SHORT_NAMES = {ARMS[0]: "Prod", ARMS[1]: "Cand"}
#: What the fixture's one declared lever is called when the fixture declares names.
LEVER_NAME = "Serving model"
CASES = 6
STAMP = "2026-10-01T00:00:00+00:00"


def _template(*, named: bool) -> EvalTemplate:
    """The fixture's one template, on fixed ids and times, naming its checks where ``named``."""
    return make_template(
        id="tpl-1",
        goal_state_checks=list(CHECKS),
        created_at=STAMP,
        updated_at=STAMP,
        **({"goal_check_names": dict(CHECK_NAMES)} if named else {}),
    )


def _arm_fields(index: int, label: str, *, named: bool) -> dict[str, Any]:
    """What an arm states past its label, role and key: the control its naming time, a named arm its short name."""
    return {
        **({"named_at": ASKED_AT} if index == 0 else {}),
        **({"short_name": ARM_SHORT_NAMES[label]} if named else {}),
    }


def _fixture(*, named: bool) -> dict[str, Any]:
    """The template, the runs, every aspect's bundle and the campaign bundle over them, each built from fixed ids."""
    template = _template(named=named)
    arms = [
        CampaignArm(
            label=label,
            role="control" if index == 0 else "candidate",
            variant_key=fixture_variant_key(label),
            **_arm_fields(index, label, named=named),
        )
        for index, label in enumerate(ARMS)
    ]
    held: list[EvalCampaign] = []
    bundles: dict[str, AnalysisContextBundle] = {}
    every_run = []
    for position, label in enumerate(LABELS):
        runs = [
            make_eval_run(
                id=f"run-{position}-{arm}",
                status="completed",
                candidate_model=arm,
                test_case_ids=[f"tc-{index}" for index in range(CASES)],
                created_at=STAMP,
            )
            for arm in ARMS
        ]
        every_run += runs
        results = {
            run.id: [
                make_eval_result(
                    id=f"{run.id}-{index}",
                    eval_run_id=run.id,
                    scope_id=run.scope_id,
                    model=run.candidate_model,
                    test_case_id=f"tc-{index}",
                    scored_at=STAMP,
                    goal_state_outcomes=[
                        GoalStateOutcome(expression=CHECKS[0], passed=index < 3 + arm_index + position),
                        GoalStateOutcome(expression=CHECKS[1], passed=index != 0),
                    ],
                    cost_usd=0.002 * (arm_index + 1),
                    usage=[
                        RoleUsage(
                            role="candidate",
                            model=run.candidate_model,
                            cost_usd=0.002 * (arm_index + 1),
                            call_count=1,
                            served_model=run.candidate_model,
                        )
                    ],
                )
                for index in range(CASES)
            ]
            for arm_index, run in enumerate(runs)
        }
        one = make_aspect_campaign(
            id="campaign-names",
            label=label,
            template_id=template.id,
            run_ids=[run.id for run in runs],
            design=minimal_aspect_design(merit_axes=[]),
            question=QUESTION,
            asked_at=ASKED_AT,
            control=arms[0],
            margin=10.0,
            arms=arms,
            scope_id=runs[0].scope_id,
            name="names",
            subject_id=runs[0].subject_snapshot.subject_id,
            subject_kind="s",
            created_at=ASKED_AT,
        )
        if named:
            (aspect,) = one.aspects
            assert aspect.design is not None
            # A lever's stored reader name, as a campaign declares it: presentation, like every name here.
            design = aspect.design.model_copy(
                update={"axes": [axis.model_copy(update={"reader_name": LEVER_NAME}) for axis in aspect.design.axes]}
            )
            aspect = aspect.model_copy(update={"short_name": SHORT_NAMES[label], "design": design})
            one = one.model_copy(update={"aspects": [aspect]})
        held.append(one)
        bundles[label] = assemble_context_bundle(
            one, storage=ToyhostStorage(runs, results, templates=[template]), profile=toyhost_profile()
        )
    campaign = held[0].model_copy(update={"aspects": [aspect for one in held for aspect in one.aspects]})
    readings = campaign_readings(campaign, bundles, arms=arms)
    return {
        "template": template,
        "runs": every_run,
        "campaign": campaign,
        "bundles": bundles,
        "readings": readings,
        "arms": arms,
        "campaign_bundle": build_campaign_bundle(
            campaign, [bundles[label] for label in LABELS], arms=arms, readings=readings
        ),
    }


def _sha(document: Any) -> str:
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def identities(*, named: bool) -> dict[str, str]:
    """Everything a run, a cell, a pool, a pairing, an analysis or a reporter case keys on, for the fixture."""
    built = _fixture(named=named)
    profile = toyhost_profile()
    template: EvalTemplate = built["template"]
    found: dict[str, str] = {
        "IDENTITY_VERSION": str(IDENTITY_VERSION),
        "CELL_MODEL_VERSION": str(CELL_MODEL_VERSION),
        "bundle schema_version": str(AnalysisContextBundle.model_fields["schema_version"].default),
        "durable version": f"{DURABLE_SCHEMA_VERSION}.{DURABLE_SCHEMA_MINOR}",
        "measured_template_digest": measured_template_digest(template),
        "template_digest": template_digest(template),
        "case content hash": str(compute_content_hash({"tone": "casual"})),
    }
    for run in built["runs"]:
        found[f"{run.id} context_key"] = derive_context_identity(run, profile).context_key
        found[f"{run.id} variant_key"] = derive_variant_identity(run=run, profile=profile).variant_key
        found[f"{run.id} case_set_fingerprint"] = case_set_fingerprint(run)
    for label, bundle in built["bundles"].items():
        # In version 2, which every pin below was taken in: it hashes the bundle's own document, so it is the one
        # that would move if a name reached a computed field. (`v3:` is over the evidence, #1062.)
        found[f"{label} fingerprint"] = bundle.fingerprint(like="v2:")
        found[f"{label} evidence_digest"] = evidence_digest(bundle.to_dict(), like="v2:")
        found[f"{label} cells"] = ",".join(
            sorted(f"{cell.variant_key}@{cell.apparatus_class_id}" for cell in bundle.cells)
        )
        found[f"{label} measure_catalog"] = _sha(
            {name: d.model_dump(mode="json") for name, d in bundle.measure_catalog.items()}
        )
    campaign_bundle, bundles = built["campaign_bundle"], built["bundles"]
    # Every reading as 00107a5b7 read it; the figures across aspects came later, read off these readings and the
    # bundles pinned above, and the campaign fingerprint below leaves them out. So did one case's spread of the
    # difference, a figure beside the readings that moves none of them. An unsettled row's cases are counted since for
    # four runs in five, by the rule every size is, and are read here as the pin counted them.
    rows = [
        row.model_copy(update={"projection": row.projection and projection_by_repeats(row, bundles[row.aspect])})
        for row in built["readings"].readings
    ]
    readings = built["readings"].model_copy(update={"readings": rows}).model_dump(mode="json", exclude={"aggregate"})
    for reading in readings["readings"]:
        (reading["precision"] or {}).pop("case_spread", None)
    found["readings"] = _sha(readings)
    # Version 3, the one computed (no earlier version is: what was taken in one is regenerated), leaves the
    # campaign's name out.
    # In version 3 of the campaign's numbering, which every pin below was taken in: the digest of its frame,
    # readings and all, each aspect named by its `v2:` fingerprint. (`v4:` is over the evidence, #1062.)
    found["campaign fingerprint v3"] = campaign_bundle.fingerprint(like="v3:")
    found["campaign document fingerprint v3"] = CampaignBundle.from_dict(campaign_bundle.to_dict()).fingerprint(
        like="v3:"
    )
    return found


#: The durable minor ``00107a5b7`` stamped on what it wrote. The names are durable v16.3, since 0.78.0 shipped v16.2
#: without them, so a document this build writes carries the minor 3; every other byte of it is as before.
_MINOR_AT_00107A5B7 = 2

#: The durable major ``00107a5b7`` stamped on what it wrote: v16, before a lever's reader name was stored (v17).
_MAJOR_AT_00107A5B7 = 16


def _as_00107a5b7_stamped(document: dict[str, Any]) -> dict[str, Any]:
    """``document`` with the durable version ``00107a5b7`` stamped in place of this build's (v16 and its minor, where
    this build writes v17, whose step names a declared axis and touches nothing else): what it wrote, byte for byte,
    where nothing but the version moved."""
    assert (document["schema_version"], document["schema_minor"]) == (DURABLE_SCHEMA_VERSION, DURABLE_SCHEMA_MINOR)
    return {**document, "schema_version": _MAJOR_AT_00107A5B7, "schema_minor": _MINOR_AT_00107A5B7}


def _less_case_places(document: dict[str, Any]) -> dict[str, Any]:
    """A bundle document less each trial's ``case_place`` (#1209), the one field added inside a trial row since these
    pins: its case's place in the runs' frozen case lists, read off ``EvalRun.test_case_ids``, which names no case and
    is no name. Less it each bundle is written as before."""
    trials = [{k: v for k, v in trial.items() if k != "case_place"} for trial in document["trials"]]
    return {**document, "trials": trials}


#: What a bundle holds so a report can say how often luck alone would give a gap, and what an arm's cost is made of:
#: values the bundle's trials already decide, beside readings none of them move.
_LUCK_EVIDENCE = frozenset({"paired_values", "case_observations", "descriptive", "cost_sources"})


def _less_luck_evidence(node: Any) -> Any:
    """A bundle's document without :data:`_LUCK_EVIDENCE`, at any depth: less it each bundle is written as before."""
    if isinstance(node, dict):
        return {key: _less_luck_evidence(value) for key, value in node.items() if key not in _LUCK_EVIDENCE}
    return [_less_luck_evidence(value) for value in node] if isinstance(node, list) else node


def documents() -> dict[str, str]:
    """The stored documents of the fixture as written, named nothing: the template and the campaign byte for byte,
    and each bundle in its identity form (:func:`~threetears.evals.schema.hashing.identity_json`)."""
    built = _fixture(named=False)
    return {
        "template": _sha(_as_00107a5b7_stamped(built["template"].to_dict())),
        "campaign": _sha(_as_00107a5b7_stamped(built["campaign"].to_dict())),
        # Less the build that assembled it, which is no part of the bundle's shape, and the names its host declares
        # for its levers (`lever_names`): every host lever is named since durable v17, so a bundle names its levers
        # wherever its host does, and no fingerprint or identity reads them (the pins above hold that).
        **{
            f"{label} bundle": hashlib.sha256(
                identity_json(
                    {
                        k: v
                        for k, v in _less_luck_evidence(_less_case_places(bundle.to_dict())).items()
                        # `evidence`: the manifest a bundle carries since fingerprint version 3 (#1062), the one
                        # field added; less it each bundle is written as before.
                        # `lever_facts`, `unreported_names`: words a page says of a lever and of a measure not
                        # compared, declared by the host beside `lever_names`.
                        # `definition`: the template's own words, carried so a report's writer can say what is tested.
                        if k
                        not in (
                            "package_version",
                            "lever_names",
                            "lever_facts",
                            "unreported_names",
                            "evidence",
                            "definition",
                        )
                    }
                ).encode()
            ).hexdigest()
            for label, bundle in built["bundles"].items()
        },
    }


#: Every identity and digest of the fixture, as the tree at ``00107a5b7`` computed them (:func:`identities`), but for
#: those the bundle shape reaches: the shape itself, and each aspect's and the campaign's fingerprint and evidence
#: digest, re-pinned at shapes 65, 66 and 67 (see :data:`PINNED_DOCUMENTS`). No run, cell, pool or pairing key moved.
#: The campaign fingerprint was re-pinned at campaign bundle shape 4: this build's bundle, read as the build before it
#: fingerprinted a shape-3 frame (at shape 2, without ``readings.aggregate`` or ``arm_spellings``), computes the old
#: pin; shape 4 reads its frame as it is, so only the shape, the empty ``arm_spellings`` and the aggregate moved it.
PINNED: dict[str, str] = {
    "CELL_MODEL_VERSION": "17",
    "IDENTITY_VERSION": "25",
    "Queue discipline under a full queue cells": (
        "b5891590ed94b7c2b7425372664a24f7f2c4d80e77a9e001ece5e0a7544a0ed9@6aa21c8030ab220f21fa1422945cfff2cfa"
        "7e62ca5159aa595e5b93112d321c9,ed8b4683c764e0d9a024892092fe2127836af2584ab8aff56143c7c791cc867c@6aa21"
        "c8030ab220f21fa1422945cfff2cfa7e62ca5159aa595e5b93112d321c9"
    ),
    "Queue discipline under a full queue evidence_digest": (
        "v2:4bd8aa19ee2e4ab4325e82bbe5cddf7a1fcf1b73df5656888f212cb1206fb838"
    ),
    "Queue discipline under a full queue fingerprint": (
        "v2:4bd8aa19ee2e4ab4325e82bbe5cddf7a1fcf1b73df5656888f212cb1206fb838"
    ),
    "Queue discipline under a full queue measure_catalog": (
        "be7db1240bcd8149ba17c91f78963c8632823d88d0f99674952fa7eb408d3141"
    ),
    "Queue discipline under an empty queue cells": (
        "b5891590ed94b7c2b7425372664a24f7f2c4d80e77a9e001ece5e0a7544a0ed9@6aa21c8030ab220f21fa1422945cfff2cfa"
        "7e62ca5159aa595e5b93112d321c9,ed8b4683c764e0d9a024892092fe2127836af2584ab8aff56143c7c791cc867c@6aa21"
        "c8030ab220f21fa1422945cfff2cfa7e62ca5159aa595e5b93112d321c9"
    ),
    "Queue discipline under an empty queue evidence_digest": (
        "v2:c81f0b3c3eecd678ff9f3872f292695d48f633a83902bda38ac94c0e85df920a"
    ),
    "Queue discipline under an empty queue fingerprint": (
        "v2:c81f0b3c3eecd678ff9f3872f292695d48f633a83902bda38ac94c0e85df920a"
    ),
    "Queue discipline under an empty queue measure_catalog": (
        "be7db1240bcd8149ba17c91f78963c8632823d88d0f99674952fa7eb408d3141"
    ),
    "bundle schema_version": "67",
    "campaign fingerprint v3": "v3:9390d87e281085a43d0c59979b079c325fdba4855e5adcab77f4bb098df58a9b",
    "campaign document fingerprint v3": "v3:9390d87e281085a43d0c59979b079c325fdba4855e5adcab77f4bb098df58a9b",
    "case content hash": "2427afda4a091bccfdeffbdc0ef058b06862b1c310f68df406edf30604604ae2",
    # The one entry that moves with the durable version: ``00107a5b7`` was at 16.2, aspect and check names are 16.3 and
    # arm names 16.4, stratum names 16.5, plan reporter cases 16.6, the analyst's gap notes 16.7, a design's measure
    # order 16.8, a carried case's source 16.9, a lever's stored reader name 17.0, a rating's evidence inputs 17.1, the
    # first screen's declaration and call fields 17.2, a campaign's looks rule and an aspect's membership 17.3, the
    # blind read 17.4, a blind read's preference stored as counts the minor after it (#1236), an aspect's undo 17.6, a
    # case's reference key 17.7, the key's context tier 17.8, a template's claim criteria 17.9, the claim read 17.10, a
    # rating's confirmed draft 17.11, the schedule 17.12, its per-measure thresholds 17.13, its bars 17.14, an
    # exploratory campaign's reference arm 17.15, a campaign's arm dispositions 17.16, a design's primary readings
    # 17.17, a template's unit dimensions 17.18, a person's label of a unit 17.19, a blind read's unit 17.20, a judge
    # case of one unit 17.21, a web budget's nomination rule 17.22, a model rating's read and served model 17.23, a
    # campaign's planned arms and an aspect's pass checks 17.24.
    # It is no part of what a run, cell, pool, pairing, analysis or
    # reporter case keys on.
    "durable version": "17.24",
    "measured_template_digest": "16e80e0cbd36ae4d39ca180c5f08bcb9d165afaab0e7e014ff42464f11e4f3df",
    "readings": "0dd0958fad19dac7471bc1f51cc9de3dd74a28dcd27b539e16aeb3a427b9ca92",
    "run-0-candidate case_set_fingerprint": "89df90840e5dc430494c9d36ab9ae0dff05c199d54ddf7027f3f339c44bcfe56",
    "run-0-candidate context_key": "bdcd277ef947176d0cf5a586ccaf20fead3df0127fe4408595e4b90b8e8b49c0",
    "run-0-candidate variant_key": "8555bc22f5cbb0bf7c72b3c21f66e8876da90c33fedeb9ffd9d7b4571164c0f3",
    "run-0-production case_set_fingerprint": "89df90840e5dc430494c9d36ab9ae0dff05c199d54ddf7027f3f339c44bcfe56",
    "run-0-production context_key": "bdcd277ef947176d0cf5a586ccaf20fead3df0127fe4408595e4b90b8e8b49c0",
    "run-0-production variant_key": "948034e5bf867d07c3ba1cafab809575218262d649cf00973135e0be56068b6d",
    "run-1-candidate case_set_fingerprint": "89df90840e5dc430494c9d36ab9ae0dff05c199d54ddf7027f3f339c44bcfe56",
    "run-1-candidate context_key": "bdcd277ef947176d0cf5a586ccaf20fead3df0127fe4408595e4b90b8e8b49c0",
    "run-1-candidate variant_key": "8555bc22f5cbb0bf7c72b3c21f66e8876da90c33fedeb9ffd9d7b4571164c0f3",
    "run-1-production case_set_fingerprint": "89df90840e5dc430494c9d36ab9ae0dff05c199d54ddf7027f3f339c44bcfe56",
    "run-1-production context_key": "bdcd277ef947176d0cf5a586ccaf20fead3df0127fe4408595e4b90b8e8b49c0",
    "run-1-production variant_key": "948034e5bf867d07c3ba1cafab809575218262d649cf00973135e0be56068b6d",
    "template_digest": "2508d494320bd907e2d0bfeab1a6b53b37ccbcf645462cd754d319b9852f4553",
}

#: The fixture's stored documents naming nothing, as the tree at ``00107a5b7`` wrote them (:func:`documents`).
#:
#: A bundle is pinned in its identity form, every float to twelve figures, as its fingerprint reads it: it stores the
#: statistics it computed with every bit, and the last bits of those come from C maths that two Python builds compute
#: differently, so its raw bytes differ between hosts while its identity does not. Its two values were computed by
#: building this fixture on a checkout of ``00107a5b7``. The template and the campaign hold no computed figure and
#: are pinned byte for byte.
#: The two bundles were re-pinned in W4 (ENGINE) for the census's pricing alone: less ``scoreboard[].pricing`` each
#: digests to the value ``00107a5b7`` wrote, so the names still move nothing.
#: The two bundles, and in :data:`PINNED` each aspect's fingerprint and the campaign's, were re-pinned at bundle shape 65
#: by building this fixture on this tree: the shape-64 bundles, moved to 65 by
#: ``fixtures/report_inputs/migrate_bundle_shape_65.py`` (the shape, each rate contrast's interval and each corrected
#: comparison's interval basis, and nothing else), are these bundles leaf for leaf, so the names still move nothing.
#: They were re-pinned at shape 66 the same way: the shape-65 bundles, moved by
#: ``fixtures/report_inputs/migrate_bundle_shape_66.py`` (the shape, the factor-pair scan's completeness and each
#: trial's failed check held as its measure key, and nothing else), are these bundles leaf for leaf, less
#: ``lever_names``.
#: The two bundles were re-pinned at cell model 15 (#1187): each bundle carries the model's version
#: (``cell_model_version``), and stamped 14 this build writes them byte for byte as pinned before; nothing else moved.
#: They were re-pinned at cell model 16 (#1439) the same way: stamped 15, this build writes them byte for byte as
#: pinned at 15. And at cell model 17 (claim definitions pool apart, owner 2026-12-11): stamped 16, this build writes
#: them byte for byte as pinned at 16; the fixture holds no claim criterion, so no cell moved.
#: The bundles and every fingerprint over them were pinned anew at shape 67, off this tree: a campaign's comparisons are
#: called together (owner ruling, 2026-12-24), so what each contrast states is a new figure, and no migration of a
#: shape-66 bundle writes it. That names move nothing is held as before, the named fixture and the unnamed one reading
#: one pin. They were pinned anew at that shape once more, since a drop is read against its margin at the level its look
#: may spend: beside the bundles pinned first, these differ in ``bounded_level`` and ``bounded_interval`` alone, and the
#: readings in the interval, the level, the reason and the sizes read from them.
PINNED_DOCUMENTS: dict[str, str] = {
    "Queue discipline under a full queue bundle": "bf1422967fc32e651d224c2a6a84506b0d7b54800037729c4b48d0338a123fa4",
    "Queue discipline under an empty queue bundle": "050a8981d914e2904fd445909dc0e11993b0391b96970e19e4fcd422d24181b2",
    "campaign": "6c2b383b36fc2664a2457021aac7d61d330ed17119760d15694105bb2a99c215",
    "template": "ebdd07699d7ce094a952d8f66505439368260a790589e08f69ae10ad3c10c755",
}


# --- runs from before names existed stay poolable -----------------------------------------------------------------


class TestEveryIdentityIsAsBeforeNamesExisted:
    """No identity, key, digest or fingerprint moves, whether the fixture names nothing or names everything."""

    def test_a_template_and_campaign_naming_nothing_key_as_before(self) -> None:
        assert identities(named=False) == PINNED

    def test_naming_every_aspect_and_check_moves_no_identity(self) -> None:
        assert identities(named=True) == PINNED

    def test_a_template_campaign_and_bundle_naming_nothing_are_written_as_before(self) -> None:
        assert documents() == PINNED_DOCUMENTS

    def test_the_names_are_carried_though_no_digest_reads_them(self) -> None:
        built = _fixture(named=True)
        assert built["template"].to_dict()["goal_check_names"] == CHECK_NAMES
        assert [aspect.short_name for aspect in built["campaign"].aspects] == [SHORT_NAMES[label] for label in LABELS]
        for label, bundle in built["bundles"].items():
            assert bundle.to_dict()["short_name"] == SHORT_NAMES[label]
            assert bundle.goal_check_names == CHECK_NAMES
            assert bundle.to_dict()["declared"]["control"]["short_name"] == ARM_SHORT_NAMES[ARMS[0]]
        frame = built["campaign_bundle"].to_dict()
        assert [arm["short_name"] for arm in frame["arms"]] == [ARM_SHORT_NAMES[arm] for arm in ARMS]
        assert [arm["short_name"] for arm in frame["declaration"]["arms"]] == [ARM_SHORT_NAMES[arm] for arm in ARMS]
        for label, bundle in built["bundles"].items():
            # The stored lever name is carried on the declared axis and in the names every page reads, by the lever.
            assert [axis["reader_name"] for axis in bundle.to_dict()["declared"]["design"]["axes"]] == [LEVER_NAME]
            assert bundle.lever_names["model"] == LEVER_NAME


# --- a reason a bundle stores is never reworded -------------------------------------------------------------------

#: What a failure below means, and the fix.
STORED_REASON_MOVED = (
    "a reason text is stored in the bundle and fingerprinted: rewording it moves every stored campaign's fingerprint "
    "and evidence digest, and hosts regenerate their reports for a wording change (05996fcd5 did, to "
    "UNIFORM_MOVE_NEEDS_RANGE). Restore the stored text and reword at render time, in "
    "threetears.evals.analysis.report.words.reason_words"
)

#: The sha256 of each reason the statistics write into a bundle, as ``501dac039`` wrote it.
STORED_REASONS = {
    "UNIFORM_MOVE_NEEDS_RANGE": (
        UNIFORM_MOVE_NEEDS_RANGE,
        "a146ff23aeba58dd968170eca2fee5ab3d0b25a8f0eedafd482295b7d430cdc2",
    ),
    "UNIFORM_MOVE_OUTSIDE_RANGE": (
        UNIFORM_MOVE_OUTSIDE_RANGE,
        "ef88c46f55ec926bfb522d0bd45b29d669a982dc33ab6db9477872e81f0a504d",
    ),
    "EQUIVALENCE_NEEDS_RANGE": (
        EQUIVALENCE_NEEDS_RANGE,
        "0bcca759256ea9ca222ed142409272bf5fb2ae0e9e3c1ab7f9cf3dae6081024b",
    ),
    "GUARDRAIL_HELD_NEEDS_RANGE": (
        GUARDRAIL_HELD_NEEDS_RANGE,
        "92c353b375b83254020d8b402485fc652ab8feac060eaf0cec82a5246a184763",
    ),
}


class TestAStoredReasonIsNeverReworded:
    """A reason the bundle stores keeps its words; the page says it in the reader's."""

    @pytest.mark.parametrize("name", sorted(STORED_REASONS))
    def test_each_stored_reason_is_written_as_it_always_was(self, name: str) -> None:
        text, digest = STORED_REASONS[name]
        assert hashlib.sha256(text.encode()).hexdigest() == digest, f"{name}: {STORED_REASON_MOVED}"

    def test_the_fixture_stores_the_reason_and_its_fingerprints_are_pinned(self) -> None:
        built = _fixture(named=False)
        assert UNIFORM_MOVE_NEEDS_RANGE in json.dumps(built["campaign_bundle"].to_dict()), (
            "the pinned fixture no longer carries the reason it guards"
        )
        campaign = built["campaign_bundle"]
        # In the versions that hash the bundle's own document, so a reworded reason would move them; a `v3:` bundle
        # fingerprint reads no reason at all.
        assert campaign.fingerprint(like="v3:") == PINNED["campaign fingerprint v3"], STORED_REASON_MOVED
        for label, bundle in built["bundles"].items():
            assert bundle.fingerprint(like="v2:") == PINNED[f"{label} fingerprint"], STORED_REASON_MOVED

    def test_the_page_says_the_stored_reason_in_the_readers_words(self) -> None:
        said = reason_words(UNIFORM_MOVE_NEEDS_RANGE)
        assert said is not None and "can tell that from no move" in said and "not separated" not in said
        _, page = _page(named=False)
        markdown = campaign_report_markdown(page)
        # Beside a luck figure, why the stricter test made no call is that test's, and says nothing is undecided.
        beside_luck = written_reason(UNIFORM_MOVE_NEEDS_RANGE)
        assert beside_luck is not None and beside_luck in markdown
        assert UNIFORM_MOVE_NEEDS_RANGE not in markdown

    def test_a_reading_s_stored_unseparated_sentence_says_the_evidence_cannot_tell_its_arms_apart(self) -> None:
        """A campaign reading stores ``its interval reaches zero, so v2 and production are not separated`` with an
        analysis's readings (test_campaign_readings holds the stored words); a page says it in the glossary's
        sentence (owner ruling), the arms as stored."""
        stored = "its interval reaches zero, so v2 and production are not separated"
        assert reason_words(stored) == "its interval reaches zero, so the evidence leaves v2 and production undecided"
        assert reason_words(f"{stored}; more") == (
            "its interval reaches zero, so the evidence leaves v2 and production undecided; more"
        )

    def test_any_other_reason_reads_as_stored(self) -> None:
        assert reason_words(EQUIVALENCE_NEEDS_RANGE) == EQUIVALENCE_NEEDS_RANGE
        assert reason_words(None) is None


# --- an aspect's short name ---------------------------------------------------------------------------------------


class TestAnAspectsShortName:
    def test_one_of_at_most_the_cap_in_characters_is_kept_in_any_script(self) -> None:
        arabic = "ا" * 32
        assert Aspect(label="x", short_name=arabic).short_name == arabic
        assert Aspect(label="x", short_name="b" * 32).short_name == "b" * 32

    @pytest.mark.parametrize("name", ["b" * 33, "  ", ""], ids=["over the cap", "blank", "empty"])
    def test_an_over_long_or_blank_one_is_refused(self, name: str) -> None:
        with pytest.raises(ValidationError, match="aspect 'x'"):
            Aspect(label="x", short_name=name)

    def test_none_is_written_as_no_key_at_all(self) -> None:
        assert "short_name" not in Aspect(label="x").model_dump()

    @pytest.mark.parametrize(
        "names",
        [
            pytest.param(("Queue", "Queue"), id="two alike"),
            pytest.param(("Empty", None), id="one printing the other's label"),
            pytest.param(("Q", "Full"), id="another named aspect's label"),
        ],
    )
    def test_two_aspects_printed_alike_are_refused(self, names: tuple[str | None, str | None]) -> None:
        campaign = _fixture(named=False)["campaign"]
        aspects = [
            aspect.model_copy(update={"label": label, "short_name": name})
            for aspect, label, name in zip(campaign.aspects, ("Full", "Empty"), names, strict=True)
        ]
        with pytest.raises(ValidationError, match="would name more than one aspect"):
            EvalCampaign.model_validate({**campaign.model_dump(), "aspects": [a.model_dump() for a in aspects]})


class TestAShortNameAtDeclareAndAdopt:
    """Declared on create, edited on a campaign whose declaration is frozen, carried by adoption, refused when bad."""

    def test_it_is_edited_on_a_frozen_campaign_and_stales_no_analysis(self) -> None:
        fixture = ops_fixture()
        host = fixture.host.eval_host
        assert fixture.campaign.run_ids, "the corpus campaign holds its runs, so its declaration is frozen"
        before = assemble_context_bundle(fixture.campaign, storage=host.storage, profile=host.profile)
        (aspect,) = fixture.campaign.aspects

        named = update_campaign(
            host.storage,
            fixture.campaign.id,
            TOYHOST_SCOPE,
            {"short_names": {aspect.label: "Invoices"}},
            updated_by="op",
            profile=host.profile,
        )

        assert [each.short_name for each in named.aspects] == ["Invoices"]
        assert named.declared_at == fixture.campaign.declared_at, "naming is no declaration: nothing is re-dated"
        after = assemble_context_bundle(named, storage=host.storage, profile=host.profile)
        assert aspect_name(after) == "Invoices"
        assert after.fingerprint() == before.fingerprint()
        cleared = update_campaign(
            host.storage,
            fixture.campaign.id,
            TOYHOST_SCOPE,
            {"short_names": {aspect.label: None}},
            updated_by="op",
            profile=host.profile,
        )
        assert cleared.aspects[0].short_name is None
        assert cleared.to_dict()["aspects"] == fixture.campaign.to_dict()["aspects"], "cleared, it is stored as before"

    @pytest.mark.parametrize(
        ("short_names", "refusal"),
        [
            pytest.param({"no such aspect": "x"}, "which the campaign has no aspect for", id="unknown label"),
            pytest.param({"extract_invoice_fields": "b" * 33}, "at most 32", id="over the cap"),
            pytest.param(["extract_invoice_fields"], "maps an aspect's label", id="not a map"),
        ],
    )
    def test_a_bad_one_is_refused_on_update(self, short_names: object, refusal: str) -> None:
        fixture = ops_fixture()
        host = fixture.host.eval_host
        with pytest.raises(ValidationFailedError, match=refusal):
            update_campaign(
                host.storage,
                fixture.campaign.id,
                TOYHOST_SCOPE,
                {"short_names": short_names},
                updated_by="op",
                profile=host.profile,
            )

    def test_adoption_carries_it(self) -> None:
        fixture = ops_fixture()
        host = fixture.host.eval_host
        (aspect,) = fixture.campaign.aspects
        update_campaign(
            host.storage,
            fixture.campaign.id,
            TOYHOST_SCOPE,
            {"short_names": {aspect.label: "Invoices"}},
            updated_by="op",
            profile=host.profile,
        )

        adopted = create_campaign(
            host.storage,
            {"name": "adopted", "subject_id": fixture.campaign.subject_id, "behavior": fixture.campaign.behavior},
            scope_id=TOYHOST_SCOPE,
            created_by="op",
            profile=host.profile,
            aspects_from=[fixture.campaign.id],
        )

        assert [each.short_name for each in adopted.aspects] == ["Invoices"]

    def test_a_create_declares_it_and_refuses_an_over_long_one(self) -> None:
        fixture = ops_fixture()
        host = fixture.host.eval_host
        definition = {
            "name": "named",
            "subject_id": fixture.campaign.subject_id,
            "behavior": fixture.campaign.behavior,
            "aspects": [{"label": "one", "short_name": "First"}, {"label": "two", "short_name": "b" * 33}],
        }
        with pytest.raises(ValidationFailedError, match="at most 32"):
            create_campaign(
                host.storage,
                definition,
                scope_id=TOYHOST_SCOPE,
                created_by="op",
                profile=host.profile,
                exploratory=True,
            )
        definition["aspects"] = [{"label": "one", "short_name": "First"}, {"label": "two"}]
        created = create_campaign(
            host.storage, definition, scope_id=TOYHOST_SCOPE, created_by="op", profile=host.profile, exploratory=True
        )
        assert [each.short_name for each in created.aspects] == ["First", None]


# --- a goal check's display name ----------------------------------------------------------------------------------


class TestAGoalChecksDisplayName:
    def test_it_is_kept_for_a_check_the_template_declares(self) -> None:
        assert _template(named=True).goal_check_names == CHECK_NAMES

    @pytest.mark.parametrize(
        ("names", "refusal"),
        [
            pytest.param({"state.other >= 1": "Other"}, "is not a goal check", id="not its check"),
            pytest.param({CHECKS[0]: "Same", CHECKS[1]: "Same"}, "to more than one check", id="one name twice"),
            pytest.param({CHECKS[0]: "b" * 33}, "at most 32", id="over the cap"),
            pytest.param({CHECKS[0]: " "}, "is blank", id="blank"),
        ],
    )
    def test_a_bad_one_is_refused(self, names: dict[str, str], refusal: str) -> None:
        with pytest.raises(ValidationError, match=refusal):
            make_template(goal_state_checks=list(CHECKS), goal_check_names=names)

    def test_naming_a_check_changes_neither_template_digest(self) -> None:
        unnamed, named = _template(named=False), _template(named=True)
        assert measured_template_digest(named) == measured_template_digest(unnamed)
        assert template_digest(named) == template_digest(unnamed)


# --- what the page prints -----------------------------------------------------------------------------------------


def _page(*, named: bool) -> Any:
    built = _fixture(named=named)
    reports = {
        label: build_code_only_report(
            bundle, assembled_at=ASSEMBLED_AT, campaign_name="names", arm_labels=built["readings"].arm_labels()
        )
        for label, bundle in built["bundles"].items()
    }
    return built, build_campaign_report(built["campaign"], built["readings"], reports)


def _cells(page: Any) -> list[str]:
    """Every table cell's value on the campaign's own page, its aspect folds left out."""
    return [
        str(cell.value) for block in page.blocks if block.kind == "table" for row in block.rows for cell in row.values()
    ]


class TestThePagePrintsDeclaredNames:
    def test_every_table_cell_names_an_aspect_by_its_short_name(self) -> None:
        _, page = _page(named=True)
        cells = _cells(page)
        assert any(cell in SHORT_NAMES.values() for cell in cells), "the page names its aspects in its tables"
        assert not [cell for cell in cells if any(label in cell for label in LABELS)]

    def test_the_full_label_stays_in_each_fold_header(self) -> None:
        _, page = _page(named=True)
        assert [fold.aspect for fold in page.aspects] == list(LABELS)
        markdown = campaign_report_markdown(page)
        assert all(label in markdown for label in LABELS)

    def test_with_no_name_every_cell_prints_the_full_label_unchanged(self) -> None:
        _, page = _page(named=False)
        cells = _cells(page)
        assert any(cell in LABELS for cell in cells)
        assert not [cell for cell in cells if any(name in cell for name in SHORT_NAMES.values())]

    def test_the_nav_names_each_aspect_by_its_short_name_and_its_fold_keeps_the_full_label(self) -> None:
        # Discodon's 0.94.0 pass: the nav printed an aspect's fold heading, its full label, so a declared short name
        # never reached it. Its link names the aspect by its short name; the fold it lands on keeps the full label as
        # its heading. A label is a host's text, which no attribute carries (test_report_html_no_script).
        _, page = _page(named=True)
        served = campaign_report_html(page)
        nav = served[served.index("<nav>") : served.index("</nav>")]
        for label in LABELS:
            assert f">{html.escape(SHORT_NAMES[label])}</a>" in nav, nav
            assert html.escape(label) not in nav
            assert f"<summary><h2>{html.escape(label)}</h2>" in served, "the fold's heading keeps the full label"

    def test_with_no_name_the_nav_prints_the_full_label(self) -> None:
        _, page = _page(named=False)
        served = campaign_report_html(page)
        nav = served[served.index("<nav>") : served.index("</nav>")]
        for label in LABELS:
            assert f">{html.escape(label)}</a>" in nav, nav

    def test_the_legend_pairs_each_short_name_with_its_label(self) -> None:
        named, _ = _page(named=True)
        unnamed, _ = _page(named=False)
        names = AspectNames.of(named["bundles"][label] for label in LABELS)
        assert legend(names) == [(SHORT_NAMES[label], label) for label in LABELS]
        assert legend(AspectNames.of(unnamed["bundles"][label] for label in LABELS)) == []


class TestAnUndeclaredNameFallsBackWhole:
    def test_an_aspect_with_no_short_name_is_its_label_never_shortened(self) -> None:
        unnamed = _fixture(named=False)["bundles"][LABELS[0]]
        long = unnamed.model_copy(update={"aspect": "An aspect label far longer than any short name could be"})
        assert aspect_name(long) == "An aspect label far longer than any short name could be"
        assert AspectNames.of([long])("an aspect no evidence was given for") == "an aspect no evidence was given for"

    def test_a_check_with_no_display_name_is_named_by_what_it_tests(self) -> None:
        unnamed = _fixture(named=False)["bundles"][LABELS[0]]
        named = _fixture(named=True)["bundles"][LABELS[0]]
        # The owner ruled it (2026-11-07): never the expression, which the glossary defines the name by.
        assert measure_name_of(unnamed, goal_check_measure(CHECKS[0])) == "Shop cart check"
        assert measure_name_of(unnamed, goal_check_measure(CHECKS[1])) == "Chat messages check"
        assert measure_name_of(named, goal_check_measure(CHECKS[0])) == CHECK_NAMES[CHECKS[0]]

    def test_measure_name_prints_a_declared_name_and_never_the_rate_name(self) -> None:
        measure = goal_check_measure(CHECKS[0])
        assert measure_name(measure, declared="Cart filled") == "Cart filled"
        assert measure_name(measure, "Cart filled") == "Shop cart check", "a reader name is never read for a check"
        assert measure_name(measure, f"Pass rate of {CHECKS[0]}") == "Shop cart check"
        assert measure_name(measure) == "Shop cart check"


# --- a names-only edit moves no run's reading of its template -----------------------------------------------------


class TestNamingAStoredTemplateCutsNoRunOff:
    """``updated_at`` decides which runs still read a template's criteria and intent, and which may be rejudged or
    taken up again; an edit of its names alone leaves it, and every reading of every earlier run, where it was."""

    @staticmethod
    def _stored() -> tuple[Any, EvalTemplate, list[Any]]:
        """The toy campaign's judged runs, each pointed at the toy template, stored as of the runs' launch."""
        fixture = ops_fixture()
        host = fixture.host.eval_host
        (aspect,) = fixture.campaign.aspects
        runs = [run for run_id in aspect.run_ids if (run := host.storage.load_eval_run(run_id, TOYHOST_SCOPE))]
        template = toyhost_template().model_copy(update={"scope_id": TOYHOST_SCOPE})
        assert template.goal_state_checks, "the toy template declares a goal check"
        host.storage.save_template(template)
        runs = [run.model_copy(update={"template_id": template.id}) for run in runs]
        for run in runs:
            host.storage.save_eval_run(run)
        assert runs and all(template.updated_at <= run.created_at for run in runs), "every run reads its template"
        return fixture, template, runs

    @staticmethod
    def _readings(fixture: Any, template_id: str, runs: list[Any]) -> dict[str, Any]:
        host = fixture.host.eval_host
        template = host.storage.load_template(template_id, TOYHOST_SCOPE)
        assert template is not None
        results = {run.id: host.storage.query_eval_results_by_run(run.id, TOYHOST_SCOPE) for run in runs}
        rejudgeable = []
        for run in runs:
            try:
                judged_template(host.storage, run, TOYHOST_SCOPE)
            except ValidationFailedError:
                rejudgeable.append(False)
            else:
                rejudgeable.append(True)
        campaign = host.storage.load_campaign(fixture.campaign.id, TOYHOST_SCOPE)
        assert campaign is not None
        return {
            "updated_at": template.updated_at,
            "criteria": judged_criteria(runs, results, {template.id: template}),
            "rejudgeable": rejudgeable,
            "taken up as read": [template.updated_at <= run.created_at for run in runs],
            "fingerprint": assemble_context_bundle(campaign, storage=host.storage, profile=host.profile).fingerprint(),
        }

    @pytest.mark.parametrize("field", ["goal_check_names", "stratum_names"])
    def test_naming_leaves_criteria_rejudging_take_up_and_fingerprint_as_they_were(self, field: str) -> None:
        fixture, template, runs = self._stored()
        before = self._readings(fixture, template.id, runs)
        names = {
            "goal_check_names": {template.goal_state_checks[0]: "Every field"},
            "stratum_names": {"off_lane": "Off-lane asks"},
        }[field]

        named = update_template(fixture.host.eval_host, template.id, TOYHOST_SCOPE, {field: names})

        assert getattr(named, field) == names
        after = self._readings(fixture, template.id, runs)
        assert after == before
        assert all(before["rejudgeable"]), "a run launched after its template's last edit may be rejudged"

    def test_a_measured_edit_still_cuts_every_earlier_run_off(self) -> None:
        fixture, template, runs = self._stored()
        before = self._readings(fixture, template.id, runs)

        # Straight to the store, as a build that edited a run template in place left one: `update_template` refuses it.
        fixture.host.eval_host.storage.save_template(
            template.model_copy(update={"intent": f"{template.intent} Twice.", "updated_at": utc_now_iso()})
        )

        after = self._readings(fixture, template.id, runs)
        assert after["updated_at"] > before["updated_at"]
        assert not any(after["rejudgeable"]) and not any(after["taken up as read"])

    @pytest.mark.parametrize("field", ["goal_check_names", "stratum_names"])
    def test_names_beside_a_measured_edit_still_stamp_it(self, field: str) -> None:
        fixture, template, _ = self._stored()
        names = {
            "goal_check_names": {template.goal_state_checks[0]: "Every field"},
            "stratum_names": {"off_lane": "Off-lane asks"},
        }[field]
        edited = update_template(
            fixture.host.eval_host, template.id, TOYHOST_SCOPE, {field: names, "description": "renamed"}
        )
        assert edited.updated_at > template.updated_at


# --- names reach the page --------------------------------------------------------------------------------------------


class TestANamedCheckPrintsByNameOnThePage:
    def test_every_check_the_template_names_prints_by_its_name(self) -> None:
        _, page = _page(named=True)
        markdown = campaign_report_markdown(page)
        for check, name in CHECK_NAMES.items():
            assert name in markdown, name
            # Only the glossary states the expression, defining the name; no row is headed by it.
            anchor = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")
            entry = (
                f'- <a id="g-check-{anchor}"></a>**{name}**: The goal check `{check}`, which code runs on every trial.'
            )
            assert markdown.count(entry) == 1, f"{check} has no glossary entry"
            assert f"\n| `{check}` |" not in markdown, f"{check} still heads a row by its expression"

    def test_with_no_name_each_check_prints_by_what_it_tests_its_expression_in_the_glossary(self) -> None:
        _, page = _page(named=False)
        markdown = campaign_report_markdown(page)
        for check, name in {CHECKS[1]: "Chat messages check", CHECKS[0]: "Shop cart check"}.items():
            anchor = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")
            entry = (
                f'- <a id="g-check-{anchor}"></a>**{name}**: The goal check `{check}`, which code runs on every trial.'
            )
            assert markdown.count(entry) == 1, f"{check} has no glossary entry"
            assert f"\n| `{check}` |" not in markdown, f"{check} still heads a row by its expression"
        assert not any(name in markdown for name in CHECK_NAMES.values())


# --- names on a campaign, through every write ----------------------------------------------------------------------


def _two_aspect_campaign() -> tuple[Any, EvalCampaign]:
    fixture = ops_fixture()
    host = fixture.host.eval_host
    created = create_campaign(
        host.storage,
        {
            "name": "two",
            "subject_id": fixture.campaign.subject_id,
            "behavior": fixture.campaign.behavior,
            "aspects": [{"label": "one"}, {"label": "two"}],
        },
        scope_id=TOYHOST_SCOPE,
        created_by="op",
        profile=host.profile,
        exploratory=True,
    )
    return fixture, created


def _update(fixture: Any, campaign_id: str, updates: dict[str, Any]) -> EvalCampaign:
    host = fixture.host.eval_host
    return update_campaign(host.storage, campaign_id, TOYHOST_SCOPE, updates, updated_by="op", profile=host.profile)


class TestShortNamesThroughEveryWrite:
    def test_short_names_beside_aspects_is_refused(self) -> None:
        fixture, created = _two_aspect_campaign()
        with pytest.raises(ValidationFailedError, match="both declares the aspects and names them"):
            _update(
                fixture, created.id, {"aspects": [{"label": "one"}, {"label": "two"}], "short_names": {"one": "One"}}
            )

    @pytest.mark.parametrize(
        "short_names",
        [
            pytest.param({"one": "two"}, id="another aspect's label"),
            pytest.param({"one": "Same", "two": "Same"}, id="another aspect's short name"),
        ],
    )
    def test_a_name_another_aspect_has_is_refused_on_update(self, short_names: dict[str, str]) -> None:
        fixture, created = _two_aspect_campaign()
        with pytest.raises(ValidationFailedError, match="would name more than one aspect"):
            _update(fixture, created.id, {"short_names": short_names})

    def test_a_short_name_equal_to_another_named_aspects_label_is_refused(self) -> None:
        fixture, created = _two_aspect_campaign()
        _update(fixture, created.id, {"short_names": {"two": "Second"}})
        with pytest.raises(ValidationFailedError, match="would name more than one aspect"):
            _update(fixture, created.id, {"short_names": {"one": "two"}})

    async def test_the_update_action_sets_a_name_and_clears_it_with_null(self) -> None:
        fixture, created = off_loop(_two_aspect_campaign)
        tool = eval_catalogue().mount_all(standard_tools())[0]

        named = await tool.call(
            {"action": "campaign_update", "campaign_id": created.id, "short_names": {"one": "First"}},
            host=fixture.host,
            caller=CALLER,
        )
        assert not named.is_error, named.text
        stored = off_loop(fixture.host.eval_host.storage.load_campaign, created.id, TOYHOST_SCOPE)
        assert stored is not None and [aspect.short_name for aspect in stored.aspects] == ["First", None]

        cleared = await tool.call(
            {"action": "campaign_update", "campaign_id": created.id, "short_names": {"one": None}},
            host=fixture.host,
            caller=CALLER,
        )
        assert not cleared.is_error, cleared.text
        stored = off_loop(fixture.host.eval_host.storage.load_campaign, created.id, TOYHOST_SCOPE)
        assert stored is not None and [aspect.short_name for aspect in stored.aspects] == [None, None]
        assert stored.to_dict()["aspects"] == created.to_dict()["aspects"], "cleared, it is stored as before"


# --- check names across templates, a seed, and an older build's write-back ------------------------------------------


class TestCheckNamesAcrossTemplatesAndBuilds:
    @staticmethod
    def _assembled(templates: list[EvalTemplate]) -> AnalysisContextBundle:
        runs = [
            make_eval_run(id=f"run-{index}", status="completed", template_id=f"tpl-{index}", created_at=STAMP)
            for index in range(2)
        ]
        campaign = make_aspect_campaign(
            label="mixed",
            run_ids=[run.id for run in runs],
            design=None,
            scope_id=runs[0].scope_id,
            subject_id=runs[0].subject_snapshot.subject_id,
        )
        return assemble_context_bundle(
            campaign,
            storage=ToyhostStorage(runs, {run.id: [] for run in runs}, templates=templates),
            profile=toyhost_profile(),
        )

    @staticmethod
    def _templates(*names: str) -> list[EvalTemplate]:
        return [
            make_template(
                id=f"tpl-{index}",
                name=f"template {index}",
                goal_state_checks=[CHECKS[0]],
                goal_check_names={CHECKS[0]: name},
            )
            for index, name in enumerate(names)
        ]

    def test_two_templates_naming_a_check_alike_name_it(self) -> None:
        assert self._assembled(self._templates("Cart filled", "Cart filled")).goal_check_names == {
            CHECKS[0]: "Cart filled"
        }

    def test_two_templates_naming_a_check_apart_print_it_whole_and_say_so(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING"):
            bundle = self._assembled(self._templates("Cart filled", "Basket filled"))
        assert bundle.goal_check_names == {}
        assert any(
            "check_names_differ" in record.getMessage() and "'Basket filled'" in record.getMessage()
            for record in caplog.records
        )

    def test_a_template_that_no_longer_resolves_names_nothing(self) -> None:
        assert self._assembled([]).goal_check_names == {}

    def test_a_seed_adding_names_alone_reads_as_no_change(self) -> None:
        storage, _ = memory_storage()
        template = toyhost_template()
        seed_eval_definitions(toyhost_host(storage=storage), SeedCorpus(scope_id=TOYHOST_SCOPE, templates=(template,)))
        named = template.model_copy(update={"goal_check_names": {template.goal_state_checks[0]: "Every field"}})
        drift = definition_drift(toyhost_host(storage=storage), SeedCorpus(scope_id=TOYHOST_SCOPE, templates=(named,)))
        states = {reading.key: reading.state for reading in drift.readings}
        assert states[f"eval_template/{template.name}"] == "current"

    def test_a_name_whose_check_an_older_build_dropped_is_dropped_on_read(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        stored = _template(named=True).to_dict()
        # What a build before the names writes back after dropping the second check: the names kept, opaquely.
        stored["goal_state_checks"] = [CHECKS[0]]
        with caplog.at_level("WARNING"):
            read = EvalTemplate.from_dict(stored)
        assert read.goal_check_names == {CHECKS[0]: CHECK_NAMES[CHECKS[0]]}
        assert "goal_check_names" in read.to_dict() and CHECKS[1] not in read.to_dict()["goal_check_names"]
        assert any("dropped goal_check_names" in record.getMessage() for record in caplog.records)
        with pytest.raises(ValidationError, match="is not a goal check"):
            EvalTemplate.model_validate(stored)
