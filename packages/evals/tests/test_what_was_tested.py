"""A report says what each arm was, and whether what the campaign was run to learn can be read at all.

- **Not set is not empty.** A setting a run left alone reads ``not changed``, with what stayed in place where the host says;
  only one set to nothing reads as an absence. No surface shows either placeholder.
- **A long text is said by what it changes.** The bundle holds each cut level whole, the arms' texts are read against the
  reference's, else against the one closest to them all, and two texts cut alike are never one setting.
- **What was asked comes first.** The measures recorded and not compared sit beside the campaign's aim, each with a key; the
  editor is told where page one cites none of them.
- **The page repeats nothing**: a resolved setting and the one written into it are one caveat, the small print is three
  lines, and what would settle it rests on an aspect somebody can read.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, Field

from packages.evals.tests.campaign_support import ASKED_AT
from packages.evals.tests.factories import make_aspect_campaign, make_eval_run
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.run_facts_support import ASPECT, RAN_AT, result_of
from threetears.evals.analysis import assemble_context_bundle
from threetears.evals.analysis.analyst.facts import SetOutToLearn, campaign_overview
from threetears.evals.analysis.analyst.snapshot import analyst_input, frozen_input, report_snapshot
from threetears.evals.analysis.arms import ELISION, elide_level
from threetears.evals.analysis.campaign_bundle import CampaignBundle, build_campaign_bundle
from threetears.evals.analysis.campaign_readings import campaign_readings
from threetears.evals.analysis.report.block_spec import block_look
from threetears.evals.analysis.report.call import caveat_touches, every_caveat
from threetears.evals.analysis.report.doc_page.caveats import caveat_label, page_order
from threetears.evals.analysis.report.doc_page.checks import check_report_doc
from threetears.evals.analysis.report.doc_page.compare import compare_table
from threetears.evals.analysis.report.doc_page.facts import editor_facts
from threetears.evals.analysis.report.doc_page.model import DocCompare
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.figure_keys import arm_settings, lever_of, resolve
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.parts.full_results import arms_laid
from threetears.evals.analysis.report.parts.tables import arms_key
from threetears.evals.analysis.report.readable_arms import readable_arms
from threetears.evals.analysis.report.setting_words import setting_changes
from threetears.evals.analysis.report_input import NotCompared, ReportInput
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.kernel.declaration import CampaignArm
from threetears.evals.kernel.host import KindContract, KindContractError, UnsetMeans
from threetears.evals.kernel.identity import resolve_variant_identity
from threetears.evals.kernel.report_doc import PageCompare, ReportDoc
from threetears.evals.schema.hashing import canonical_digest

_KIND = "speaker"
_OWN = "the speaker's own rules"
#: One opening every set shares, longer than a level's display, so every set is displayed alike.
_OPENING = "Stay in character, and answer what a careful listener would want to know about the record."
_PLAIN = [_OPENING, "Mark a doubt. One is enough."]
_LONGER = [_OPENING, "Mark a doubt. Say where it came from. One is enough."]
_SHORTER = [_OPENING, "Mark a doubt."]


class _Speaker(BaseModel):
    rules: Annotated[list[str] | None, UnsetMeans(_OWN)] = Field(None, title="rules", description="its standing rules")
    tone: str | None = Field(None, title="tone", description="how it speaks")
    names: dict[str, str] = Field(default_factory=dict, title="names", description="what it calls each room")


_CONTRACT = KindContract(_KIND, overlays=_Speaker)
_PROFILE = dataclasses.replace(toyhost_profile(), kinds=(_CONTRACT,))

#: Each arm's overlays; the first is the reference, which sets nothing.
_ARMS: dict[str, dict[str, Any]] = {
    "own": {},
    "plain": {"rules": _PLAIN},
    "longer": {"rules": _LONGER},
    "shorter": {"rules": _SHORTER, "tone": "dry"},
}


def _bundle(arms: dict[str, dict[str, Any]] | None = None) -> CampaignBundle:
    """An exploratory campaign of the arms, each its overlays on one model, the first the reference."""
    runs, listed, results = [], [], {}
    for place, (label, set_to) in enumerate((arms or _ARMS).items()):
        run = make_eval_run(
            id=f"run-{label}",
            status="completed",
            candidate_model="m",
            candidate_kind=_KIND,
            overlays=_CONTRACT.validate_overlays(set_to).model_dump(mode="json"),  # type: ignore[union-attr]
            test_case_ids=[f"tc-{index}" for index in range(9)],
            created_at=RAN_AT,
        )
        key = resolve_variant_identity(run=run, profile=_PROFILE).variant_key
        runs.append(run)
        listed.append(
            CampaignArm(
                identity_version=IDENTITY_VERSION, label=label, role="candidate", variant_key=key, reference=place == 0
            )
        )
        results[run.id] = [result_of(run, index, candidate_kind=_KIND, variant_key=key) for index in range(9)]
    campaign = make_aspect_campaign(
        id="campaign-settings",
        label=ASPECT,
        run_ids=[run.id for run in runs],
        design=None,
        arms=listed,
        scope_id=runs[0].scope_id,
        name="settings",
        subject_id=runs[0].subject_snapshot.subject_id,
        subject_kind="s",
        created_at=ASKED_AT,
    )
    bundle = assemble_context_bundle(campaign, storage=ToyhostStorage(runs, results), profile=_PROFILE)
    readings = campaign_readings(campaign, {ASPECT: bundle}, arms=listed)
    return build_campaign_bundle(campaign, [bundle], arms=listed, readings=readings)


@pytest.fixture(scope="module")
def bundle() -> CampaignBundle:
    return _bundle()


@pytest.fixture(scope="module")
def held(bundle: CampaignBundle) -> ReportInput:
    return analyst_input(bundle)


# --- the declaration ------------------------------------------------------------------------------------------------


def test_a_kind_says_what_an_unset_knob_leaves_in_place_and_a_marker_that_cannot_apply_is_refused() -> None:
    assert _PROFILE.sweepables.unset_means_of("speaker.rules") == _OWN
    assert _PROFILE.sweepables.unset_means_of("speaker.tone") is None

    class Blank(BaseModel):
        rules: Annotated[str | None, UnsetMeans(" ")] = Field(None, title="rules", description="rules")

    class Never(BaseModel):
        rules: Annotated[str, UnsetMeans("its own")] = Field("a", title="rules", description="rules")

    for model, why in ((Blank, "no words"), (Never, "cannot be None")):
        with pytest.raises(KindContractError, match=why):
            KindContract("probe", overlays=model)


def test_a_kind_gives_the_whole_text_of_a_level_its_display_cuts_and_of_no_other() -> None:
    long = "a room with a name nobody could ever fit inside one table's cell"
    run = make_eval_run(
        candidate_kind=_KIND, overlays={"rules": None, "tone": "dry", "names": {"den": long, "hall": "hall"}}
    )
    texts = _CONTRACT.level_texts(run)
    assert set(texts) == {"speaker.names", "speaker.names.den"}
    assert texts["speaker.names.den"] == (canonical_digest(long), long)
    assert _CONTRACT.level_texts(make_eval_run()) == {}


# --- what an arm is -------------------------------------------------------------------------------------------------


def test_the_bundle_holds_the_texts_the_arms_differ_on_outside_its_fingerprint(bundle: CampaignBundle) -> None:
    facts = bundle.lever_facts["speaker.rules"]
    assert facts.unset_means == _OWN and len(facts.texts) == 3
    (aspect,) = bundle.aspects
    bare = aspect.model_copy(update={"lever_facts": {}, "unreported_names": {}})
    assert "lever_facts" not in bare.to_dict() and bare.fingerprint() == aspect.fingerprint()


def test_an_arm_that_set_nothing_is_never_said_to_run_without_it(held: ReportInput) -> None:
    own, *_ = campaign_overview(held, "s").arms
    assert own.what_it_is == f"the reference: nothing changed for this run ({_OWN} and its own tone)"
    assert resolve("settings.own.speaker.rules", held).value == f"not changed ({_OWN})"
    assert "(none)" not in campaign_overview(held, "s").model_dump_json()


def test_each_text_is_read_against_the_one_closest_to_them_all_and_what_is_not_known_is_said(held: ReportInput) -> None:
    changes = {arm: {one.name: one for one in said} for arm, said in setting_changes(held).items()}
    assert changes["plain"]["rules"].base is None and changes["longer"]["rules"].base == "plain"
    assert changes["longer"]["rules"].adds == ("Say where it came from.",)
    assert changes["shorter"]["rules"].leaves_out == ("One is enough.",)
    # The entry the sets differ in is read first.
    assert changes["plain"]["rules"].text.startswith("2. Mark a doubt.")
    rows = {row.arm.reads: row.texts for row in campaign_overview(held, "s").arms}
    (longer,) = rows["longer"]
    assert longer.read_against.startswith("plain's text, with the changes listed here")
    assert "own left this setting as it was" in longer.read_against
    assert rows["plain"][0].text is not None


def test_two_texts_cut_alike_are_two_settings(held: ReportInput) -> None:
    settings = arm_settings(held)
    assert held.arms[1].settings == held.arms[2].settings
    assert lever_of(settings, "plain", "longer") == "speaker.rules"
    assert lever_of(settings, "plain", "shorter") is None
    unheld = held.model_copy(update={"arms": [arm.model_copy(update={"setting_texts": {}}) for arm in held.arms]})
    assert lever_of(arm_settings(unheld), "plain", "longer") == "speaker.rules"


def test_the_arms_fold_says_a_text_by_what_it_changes_and_holds_it_whole(held: ReportInput) -> None:
    key = arms_key(held, block_look(held, fact_arms(held)), forms=PageForms.of(held))
    cells = {row["arm"].text: row["setting:speaker.rules"].text for row in key.table.rows}
    assert list(cells.values()) == [
        f"not changed ({_OWN})",
        f"set to a text of 2 entries, {sum(map(len, _PLAIN))} characters",
        "plain's text, 1 sentence added",
        "plain's text, 1 sentence left out",
    ]
    longer = next(part for part in arms_laid(key).parts if part.heading.startswith("longer"))
    assert longer.lead[0] == "Added to plain's: Say where it came from."
    assert f"1. {_OPENING}" in longer.lead


def test_an_older_bundle_says_a_cut_text_is_not_held(bundle: CampaignBundle) -> None:
    (aspect,) = bundle.aspects
    older = bundle.model_copy(update={"aspects": [aspect.model_copy(update={"lever_facts": {}})]})
    said = resolve("settings.plain.speaker.rules", analyst_input(older)).value
    assert isinstance(said, str) and said.startswith("set to a list whose text is not held whole")


# --- what the campaign was run to learn -----------------------------------------------------------------------------


def _aimed(held: ReportInput) -> ReportInput:
    dropped = NotCompared(measure="doubts_true", name="Doubts that held up", aspects=[ASPECT], why="scored elsewhere")
    return held.model_copy(update={"caveats": held.caveats.model_copy(update={"not_compared": [dropped]})})


#: One claim, which a document cannot do without.
_CLAIM = {
    "id": "one",
    "weight": "lead",
    "text": "The arms ran the same cases.",
    "evidence": [
        {
            "block": "dot_interval",
            "query": {"source": "measures", "aspect": ASPECT, "measures": ["cost_usd"], "arms": [], "strata": [],
                      "limit": 0, "transform": "none", "small_multiples_by": "none"},
            "reference": None,
            "emphasis": "",
            "caption": "What each reply cost.",
        }
    ],
    "caveats": [],
    "durable": True,
}  # fmt: skip


def _doc(**fields: Any) -> ReportDoc:
    return ReportDoc.model_validate(
        {
            "schema": "report-doc/1",
            "story": "decision",
            "headline": "Nothing here settles the choice",
            "compare": {"arms": ["plain"], "measures": ["passed"]},
            "recommends": [],
            "decision": [{"slot": "next", "text": "Run it again."}],
            "confidence": {"form": "low", "caveats": []},
            "claims": [_CLAIM],
            "explore": [],
            "omitted": [],
            "next": [],
            "method": [{"term": "Cases", "text": "Each arm ran the same cases.", "caveats": []}],
            **fields,
        }
    )


def test_what_was_recorded_and_not_compared_sits_beside_what_the_campaign_was_run_to_learn(held: ReportInput) -> None:
    aim = campaign_overview(_aimed(held), "s").set_out_to_learn
    assert aim.asked is not None and aim.asked.key in ("meta.question", "meta.behavior")
    assert aim.not_compared[0].names == {"not_compared.doubts_true": "Doubts that held up"}
    # What the arms are compared on comes first, since one of those may be the question's own measure.
    assert list(SetOutToLearn.model_fields) == ["asked", "compared", "not_compared"]
    assert aim.compared["passed"] == "pass rate"
    assert set(aim.compared) == {one.measure for one in (*held.contrasts, *held.exploratory)}
    assert not campaign_overview(held, "s").set_out_to_learn.compared


def test_the_editor_is_told_where_page_one_names_none_of_them_by_key(held: ReportInput) -> None:
    aimed = _aimed(held)

    def said(**fields: Any) -> list[str]:
        return [fact.fact for fact in editor_facts(_doc(**fields), aimed) if fact.kind == "aim_not_compared"]

    assert "Doubts that held up" in said()[0]
    assert "Its table compares pass rate" in said()[0]
    # A key is what names one: the same words typed are not read.
    assert said(lede="Doubts that held up were not compared.")
    assert not said(lede="{not_compared.doubts_true} was not compared.")
    assert not [fact for fact in editor_facts(_doc(), held) if fact.kind == "aim_not_compared"]


# --- the page repeats nothing ---------------------------------------------------------------------------------------


def test_a_resolved_setting_and_the_one_written_into_it_are_one_caveat(held: ReportInput) -> None:
    folded = "unverified_fold:rules_as_sent"
    caveats = held.caveats.model_copy(
        update={"confounds": {folded: "folded", "speaker.rules": "moved"}, "knobs": {folded: "speaker.rules"}}
    )
    read = held.model_copy(update={"caveats": caveats, "caveat_list": None})
    landed = [{"id": f"confound:{one}", "material_if": "it matters"} for one in ("speaker.rules", folded)]
    leads, rest = page_order(_doc(confidence={"form": "low", "caveats": landed}), read)
    assert [caveat.ids for caveat in (*leads, *rest)] == [("confound:speaker.rules", f"confound:{folded}")]


def test_a_reference_nothing_changed_for_gets_no_line_and_a_described_one_is_said_once(held: ReportInput) -> None:
    compare = PageCompare.model_validate({"arms": ["plain"], "measures": ["passed"]})

    def tables(read: ReportInput) -> list[DocCompare]:
        look, forms = block_look(read, fact_arms(read)), PageForms.of(read)
        found = [compare_table(read, compare, look, forms=forms, also=also) for also in (False, True)]
        return [table for table in found if table is not None]

    untouched, _ = tables(held)
    assert "own is" not in " ".join([*untouched.notes, untouched.aside]), "that nothing changed says nothing"
    described = [arm.model_copy(update={"description": "Today's."}) if arm.id == "own" else arm for arm in held.arms]
    alone, beside = tables(held.model_copy(update={"arms": described}))
    # Three lines, and what "shown" promises, which no other line crowds out.
    assert len(alone.notes) == 4 and not alone.aside
    assert len(beside.notes) == 3 and beside.aside == alone.notes[3]
    assert sum("own is the reference: Today's." in note for note in beside.notes) == 1


def test_what_would_settle_it_rests_on_no_aspect_too_small_to_read(held: ReportInput) -> None:
    document = held.model_dump(mode="json", by_alias=True)
    document["aspects"].append(dict(document["aspects"][0], id="small", name="small"))
    document["exploratory"] += [
        {**one, "aspect": "small", "n_cases": 5, "baseline_n_cases": 5}
        for one in document["exploratory"]
        if one["arm"] == "plain"
    ]
    read = ReportInput.model_validate(document)

    def faults(aspect: str) -> list[str]:
        doc = _doc(decision=[{"slot": "what_settles_it", "text": f"Run {{aspects.{aspect}.cases}} more."}])
        return [v.path for v in check_report_doc(doc, read) if "too few cases" in v.fault]

    assert faults("small") == ["decision[0].text"]
    assert faults(ASPECT) == []


def _confounded(held: ReportInput, *settings: str) -> ReportInput:
    caveats = held.caveats.model_copy(update={"confounds": dict.fromkeys(settings, "moved")})
    return held.model_copy(update={"caveats": caveats, "caveat_list": None})


def test_the_one_setting_an_arm_moved_is_the_change_under_test_and_never_its_confound() -> None:
    rules = {arm: {"rules": set_to["rules"]} if set_to else {} for arm, set_to in _ARMS.items()}
    read = _confounded(analyst_input(_bundle(rules)), "speaker.rules")
    assert not [caveat for caveat in every_caveat(read) if caveat.kind == "confound"]


def test_settings_one_arm_moved_together_are_one_caveat_on_that_arm_alone(held: ReportInput) -> None:
    read = _confounded(held, "speaker.rules", "speaker.tone")
    both = ("confound:speaker.rules", "confound:speaker.tone")
    touches = caveat_touches(read)
    assert {touches[one].arms for one in both} == {("shorter",)} and len({touches[one].cause for one in both}) == 1
    landed = [{"id": one, "material_if": "it matters"} for one in both]
    leads, rest = page_order(_doc(confidence={"form": "low", "caveats": landed}), read)
    # Page one compares another arm, so what is tangled on this one folds under its name.
    assert not leads and [(caveat.ids, caveat.only) for caveat in rest] == [(both, ("shorter",))]
    look = block_look(read, fact_arms(read))
    caveats = [caveat for caveat in every_caveat(read) if caveat.kind == "confound"]
    assert caveat_label(caveats, read, look) == "Rules and tone changed together on shorter"


# --- an arm nobody labelled -----------------------------------------------------------------------------------------


def _unlabelled(held: ReportInput, names: dict[str, str]) -> ReportInput:
    """The input with arms named as code spells one from a level it cuts."""
    text = held.model_dump_json(by_alias=True)
    for label, spelled in names.items():
        text = text.replace(json.dumps(label), json.dumps(spelled))
    return ReportInput.model_validate_json(text)


def test_an_arm_nobody_labelled_is_named_by_what_it_changed_and_that_name_is_its_key(held: ReportInput) -> None:
    cut = elide_level(str(held.arms[1].settings["speaker.rules"]))
    spelled = _unlabelled(held, {"plain": f"rules {cut}", "longer": f"rules {cut} (2)", "shorter": f"rules {cut}, dry"})
    snapshot = report_snapshot(spelled, scope_id="s", campaign_id=None, source="report_input", created_by="t")
    read = frozen_input(snapshot)

    named = ["own", "changed rules 1", "changed rules 2", "changed rules, tone dry"]
    assert [arm.id for arm in read.arms] == named and [arm.name for arm in fact_arms(read)] == named
    assert (
        resolve("settings.changed rules 1.speaker.rules", read).value
        != resolve("settings.changed rules 2.speaker.rules", read).value
    )
    assert {contrast.arm for contrast in read.exploratory} <= set(named)
    assert ELISION not in campaign_overview(read, "s").arms[1].model_dump_json()
    # The view alone is renamed: what is stored, and its digest, are as they were frozen.
    assert ReportInput.model_validate(snapshot.report_input) == spelled
    assert frozen_input(snapshot.model_copy()) == read


def test_a_labelled_campaign_is_read_as_it_was_frozen(held: ReportInput) -> None:
    assert readable_arms(held) is held


def test_a_setting_and_what_it_resolved_into_are_one_change(held: ReportInput) -> None:
    plain = held.arms[1]
    text = plain.settings["speaker.rules"]
    twice = plain.model_copy(update={"settings": {**plain.settings, "rules_as_sent": text}})
    both = held.model_copy(update={"arms": [held.arms[0], twice, *held.arms[2:]]})
    read = readable_arms(_unlabelled(both, {"plain": f"rules {elide_level(str(text))}"}))
    assert read.arms[1].id == "changed rules" and "rules_as_sent" not in read.arms[1].settings
