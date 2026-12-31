"""The analyst skill as package data: whole, shipped in the wheel, digested, and every exemplar given to the analyst.

Contracts held here (``threetears.evals.analysis.analyst.skill``):

- **every file loads**: the shipped skill reads as an :class:`AnalystSkill` holding every Markdown file under
  ``skill/``, byte for byte, and nothing else there; the analyst's text holds every module and the index, the editor's holds ``editor.md`` and nothing of the
  analyst's;
- **the wheel ships it**: a wheel built the way the release builds holds every file under ``skill/``;
- **one home**: ``docs/eval-report-kit/analyst/`` keeps only its pointer, and no file under ``docs/`` repeats a
  paragraph of a skill file, whole or embedded;
- **the digest** is the same for the same files in any order and moves when a file's text or path does;
- **every note**: the analyst is given the whole index and every note, in index order, and nothing about a campaign
  enters the choice; a blind run's withheld note and its index row are left out; the index carries no maintainer's
  instruction, which ``README.md`` beside the skill holds, and no system text holds that README;
- **refusals**: a skill missing a module, a note the index does not name or names without a file, a withheld note
  that does not exist, and a single name passed where a collection is expected are each refused by name;
- **how sure, said once** (owner, 2026-12-22 and 2026-12-24): both roles read a comparison's luck in the page's three
  bands, as the figure the campaign's own call is made by where it is decided on that comparison and as a lead's
  everywhere else, and tell which leads earn a place on the page by one rule; the analyst reads both sides, never omits a clear loss as "exploratory", and explains a cost by what carries
  it before naming a host; page one's parts are capped at the document's own caps, its entries can be looked up, and a
  caveat's clause names a consequence; the editor raises an overclaim, an underclaim and a one-sided page one alike
  and never asks for a hedge; every exemplar shows a page one whose headline fits.
"""

from __future__ import annotations

import inspect
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from packages.evals.tests.retired_wording_support import RETIRED_UNDECIDED
from threetears.evals.analysis.analyst.skill import AnalystSkill, load_skill
from threetears.evals.analysis.report.luck_words import LEAD, LUCK_TAGS, luck_band
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from threetears.evals.kernel.report_doc import (
    ALSO_TESTED_CHARS,
    CLAIM_HEADING_CHARS,
    ENTRY_CHARS,
    HEADLINE_CHARS,
    LEDE_CHARS,
    TEST_CHARS,
    TITLE_CHARS,
)

#: The package's root, and the workspace's: the release builds from the workspace root, whose ignore rules hatchling
#: reads, so the wheel test builds there too.
PACKAGE = Path(__file__).resolve().parents[1]
REPO = PACKAGE.parents[1]

#: The skill as the source tree holds it.
SKILL = PACKAGE / "src" / "threetears" / "evals" / "analysis" / "analyst" / "skill"

#: Where the skill's files sit inside the wheel.
WHEEL_PREFIX = "threetears/evals/analysis/analyst/skill/"

#: The documentation directory the skill used to be read from, which now only points at the package.
DOCS_POINTER = REPO / "docs" / "eval-report-kit" / "analyst"

#: Every note the skill ships, in index order.
NOTES = (
    "kairo-round2.md",
    "kairo-round-b.md",
    "r1-model-selection.md",
    "r2-config-sweep.md",
    "r3-classifier.md",
    "r4-tradeoff.md",
)

#: The most characters each part of page one prints: the document's own caps, which ``writing.md`` tells the analyst
#: and a draft is refused on.
PAGE_ONE_CAPS = {
    "headline": HEADLINE_CHARS,
    "also_tested": ALSO_TESTED_CHARS,
    "entry": ENTRY_CHARS,
    "test": TEST_CHARS,
    "title": TITLE_CHARS,
    "lede": LEDE_CHARS,
    "heading": CLAIM_HEADING_CHARS,
}

#: The skill's role file and the modules it names, in the order the analyst reads them.
MODULES = ("SKILL.md", "principles.md", "stories.md", "charts.md", "statistics.md", "writing.md")


def _source_files() -> dict[str, str]:
    return {
        path.relative_to(SKILL).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(SKILL.rglob("*.md"))
        if path.is_file()
    }


def _index_row(text: str, note: str) -> bool:
    return any(line.startswith(f"| `{note}` |") for line in text.splitlines())


# Every file loads


def test_the_shipped_skill_holds_every_markdown_file_under_skill_byte_for_byte() -> None:
    """``load_skill`` reads every Markdown file the source tree holds, and nothing else."""
    assert dict(load_skill().files) == _source_files()


def test_a_file_that_is_not_markdown_is_never_read(tmp_path: Path) -> None:
    """A stray ``.DS_Store`` (bytes no UTF-8 reader takes) at the skill's root or among its notes is not part of it.

    The package is copied with both strays added and the skill loaded from the copy in a fresh interpreter, so what
    is tested is the loader reading the package, through its front door."""
    evals = PACKAGE / "src" / "threetears" / "evals"
    copy = tmp_path / "threetears" / "evals"
    shutil.copytree(evals, copy, ignore=shutil.ignore_patterns("__pycache__"))
    for directory in (copy / "analysis" / "analyst" / "skill", copy / "analysis" / "analyst" / "skill" / "exemplars"):
        (directory / ".DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1\xff\xfe")
    probe = (
        "import threetears.evals as e, sys; "
        "from threetears.evals.analysis.analyst.skill import load_skill; "
        "print(e.__file__); print(load_skill().digest)"
    )
    loaded = subprocess.run(  # noqa: S603 - fixed argv, a copy of this package
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        check=False,
    )
    assert loaded.returncode == 0, f"the skill would not load beside a stray file: {loaded.stderr}"
    where, digest = loaded.stdout.split()
    assert Path(where).is_relative_to(tmp_path), f"the probe loaded {where}, not the copy"
    assert digest == load_skill().digest


def test_the_analyst_text_holds_every_module_and_the_index_and_the_editor_text_holds_only_its_own() -> None:
    """The analyst reads the role file and its five modules in the order it names them, then the index and notes."""
    skill = load_skill()
    analyst = skill.analyst()
    modules = MODULES
    assert analyst.files[: len(modules) + 1] == (*modules, "exemplars/INDEX.md")
    assert analyst.files[len(modules) + 1 :] == tuple(f"exemplars/{note}" for note in analyst.exemplars)
    for path in analyst.files[: len(modules)]:
        assert f'<file path="{path}">\n{skill.files[path].strip()}\n</file>' in analyst.text
    assert "editor.md" not in analyst.files
    assert skill.files["editor.md"].strip() not in analyst.text

    editor = skill.editor()
    assert editor.files == ("editor.md",)
    assert editor.text == f'<file path="editor.md">\n{skill.files["editor.md"].strip()}\n</file>'
    assert editor.exemplars == ()


def test_the_editor_text_carries_the_rubric_and_the_answer_shape() -> None:
    """The editor's text names all seven rubric items, the pass rule, both severities and the fenced answer."""
    text = load_skill().editor().text
    for item in (
        "Most important takeaway",
        "Coherent story",
        "Honest emphasis",
        "Sound elision",
        "Confounds handled",
        "Actionable next steps",
        "Evidence fits claims",
    ):
        assert f"**{item}.**" in text
    assert "no item scores 0 and the total is at least 11 of 14" in text
    assert "`must_fix`" in text and "`should_fix`" in text
    assert '"items"' in text and '"findings"' in text
    assert "critic" not in text.lower()


# The wheel ships it


def test_every_skill_file_reaches_a_built_wheel(tmp_path: Path) -> None:
    """A wheel built from the workspace root, as the release builds, holds every file under ``skill/``."""
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not available, so nothing can be built")
    built = subprocess.run(  # noqa: S603 - fixed argv, repo-local paths
        [uv, "build", "--package", "3tears-evals", "--wheel", "--out-dir", str(tmp_path)],
        capture_output=True,
        text=True,
        cwd=REPO,
        check=False,
    )
    assert built.returncode == 0, f"the wheel would not build: {built.stderr}"
    wheels = list(tmp_path.glob("*.whl"))
    assert len(wheels) == 1, f"expected exactly one wheel, got {[w.name for w in wheels]}"
    with zipfile.ZipFile(wheels[0]) as wheel:
        shipped = {
            name.removeprefix(WHEEL_PREFIX): wheel.read(name).decode("utf-8")
            for name in wheel.namelist()
            if name.startswith(WHEEL_PREFIX)
        }
    # Every file, not only the Markdown the skill is read from: the skill ledger (PROMOTIONS.toml) ships beside it.
    source = {
        path.relative_to(SKILL).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(SKILL.rglob("*"))
        if path.is_file()
    }
    assert "PROMOTIONS.toml" in source
    assert shipped == source, "the wheel's skill/ is not the source tree's"


# One home


def test_the_docs_keep_only_a_pointer_to_the_package() -> None:
    """``docs/eval-report-kit/analyst/`` holds its README alone, and the README names the package's skill directory."""
    held = sorted(path.relative_to(DOCS_POINTER).as_posix() for path in DOCS_POINTER.rglob("*") if path.is_file())
    assert held == ["README.md"]
    assert "packages/evals/src/threetears/evals/analysis/analyst/skill/" in (DOCS_POINTER / "README.md").read_text(
        encoding="utf-8"
    )


def test_no_file_under_docs_repeats_a_skill_file() -> None:
    """No paragraph of a skill file sits anywhere under ``docs/``, whole or embedded in a longer page, where it would
    drift from the one the package ships."""
    paragraphs = {
        paragraph.strip(): path
        for path, text in _source_files().items()
        for paragraph in text.split("\n\n")
        if len(paragraph.strip()) >= 120
    }
    copies = sorted(
        f"{page.relative_to(REPO).as_posix()} repeats {path}"
        for page in (REPO / "docs").rglob("*.md")
        for text in [page.read_text(encoding="utf-8")]
        for paragraph, path in paragraphs.items()
        if paragraph in text
    )
    assert not copies, "docs repeat skill text; point at the package instead:\n" + "\n".join(sorted(set(copies)))


# The Kairo note's correction (W4 skill round 2)


def test_the_kairo_note_no_longer_teaches_that_the_caveats_leave_measured_cost_untouched() -> None:
    """The note once said the call "rests on measured cost, which none of the caveats touch", the error its own run's
    editor raised: the snapshot attaches the reasoning-ratio confound to 1017's cost contrast too. The note now carries
    the confound on that cost, with its likely direction, and Watch names it beside both of 1017's readings."""
    note = load_skill().files["exemplars/kairo-round2.md"]

    assert "none of the caveats touch" not in note
    assert "27–28%" not in note, "a percent read off unpaired means beside a claim about paired gaps"
    assert "1017's cost contrast" in note and "would likely cost more" in note
    assert "beside both of 1017's readings" in note


# Cost belongs to the provider routing (owner, 2026-10-25, restated 2026-10-29)


def test_the_analyst_and_the_editor_carry_that_a_cost_is_the_provider_routings() -> None:
    """The analyst's principles say a cost comparison names who served each model and never ranks models on cost alone;
    the editor's rubric makes ranking models by cost with no provider named a must_fix, beside the fact that says who
    served each."""
    skill = load_skill()
    principles = skill.files["principles.md"]
    assert "**A cost belongs to the provider routing, not the model.**" in principles
    assert "names the provider each was served by" in principles and "`served_by`" in principles
    assert "never ranks models on cost alone" in principles

    editor = skill.editor().text
    must_fix = editor[editor.index("These are always must_fix:") : editor.index("- **`should_fix`**")]
    assert "a claim that ranks models by cost with no provider named" in must_fix
    assert "`cost_served_by`" in must_fix


# How sure a finding is, said once, and a short page one (owner, 2026-12-22)


def test_both_roles_read_a_luck_in_the_pages_three_bands_and_call_every_other_difference_a_lead() -> None:
    """The analyst's statistics and the editor's own text state the bands with the tags the page prints; that on what the
    campaign is decided on the figure is the one its call is made by, shown at 5% or less; that every other difference is
    a lead, by the tag code prints; and that a gate keeps its own stricter test (the owner's ruling of 2026-12-24). A lead is
    never called shown or likely, and the analyst's table gives each band the tag code gives a luck inside it (the owner's
    ruling of 2026-12-25)."""
    skill = load_skill()
    for name in ("statistics.md", "editor.md"):
        text = skill.files[name]
        for tag in LUCK_TAGS.values():
            assert tag in text, f"{name} does not name the tag {tag!r}"
        assert f"at {SIGNIFICANCE_ALPHA:.0%} or less the gap is shown" in text, name
        assert "the campaign's own call is made by" in text and "every time it was read" in text, name
        assert f'"{LEAD}"' in text or f"({LEAD})" in text, f"{name} does not give the tag a lead prints"
        assert "never shown or likely" in text, name
        assert "own stricter test, whatever the luck" in text, name
        # One rule says which leads earn a place on the page, in the same words for both roles.
        assert "stays under 10%" in text and 'as a luck that prints "under 0.1%" does with up to a hundred' in text, (
            name
        )
        assert "on every aspect it was read on, three or more" in text, name
        assert "as strong as the weakest of them" in text, name
        assert "no luck figure" in text.lower(), f"{name} says nothing of arms that were not paired"
    statistics = skill.files["statistics.md"]
    for row, luck in (("| 5% or less |", 0.05), ("| over 5%, to 10% |", 0.1), ("| over 10% |", 0.2)):
        assert f"{row} {LUCK_TAGS[luck_band(luck, called=luck <= SIGNIFICANCE_ALPHA)]} |" in statistics
    assert '**High luck is never "the same".**' in statistics
    assert 'without one, write "no clear difference"' in statistics
    assert '| "No clear difference", naming no direction. |' in statistics
    assert "this run can't show one, not that there is none" in statistics, "never read as the same"
    assert "**Everything else is a lead,**" in statistics
    assert "never dropped and never written as a fact" in statistics


def test_the_analyst_reads_both_sides_and_explains_a_cost_before_naming_a_host() -> None:
    """Before drafting, the analyst reads every aspect's differences for each compared arm in both directions, and a
    cost gap is explained by its sources and what the arm did before a host is named."""
    skill = load_skill()
    principles = skill.files["principles.md"]
    assert "read every aspect's differences in both directions" in principles
    assert "`contrasts_list` with `arm_filter`, every page" in principles
    assert "`in_its_favour`, `against_it`" in principles
    assert '"it is exploratory" is never one, least of all for a clear loss' in principles
    assert "Page one's table holds what the question is decided on, never only the measure one side won" in principles
    assert "the deciding fact, the source that carries the gap with both figures, not a symptom of it" in principles
    assert "`aspects.<aspect>.cost_source.<arm>.<source>`" in principles
    for source in ("`candidate`", "`inner_agent`", "`external`", "`tools`", "`.gap_share`"):
        assert source in principles, source
    assert (
        "Routing is the explanation only where the gap sits in the model's own calls and the hosts differ" in principles
    )
    workflow = skill.files["SKILL.md"]
    assert "First read both sides" in workflow and "Then explain each gap that matters" in workflow


def test_page_one_is_a_capped_decision_and_a_caveat_is_one_plain_clause() -> None:
    """``writing.md`` gives each part of page one its cap; ``principles.md`` gives a caveat one clause that finishes
    the page's sentence, with no hedge opening it."""
    skill = load_skill()
    writing = skill.files["writing.md"]
    assert "Page one is a decision, not a summary." in writing
    rows = {line.split("|")[1].strip(): line for line in writing.splitlines() if line.startswith("| `")}
    assert rows["`headline`"].rstrip().endswith(f"| {PAGE_ONE_CAPS['headline']} |")
    assert "No hedging clause" in rows["`headline`"]
    assert rows["`tests`"].rstrip().endswith(f"| {PAGE_ONE_CAPS['test']} |")
    assert rows["`also_tested`"].rstrip().endswith(f"| {PAGE_ONE_CAPS['also_tested']} |")
    assert rows["`decision`"].rstrip().endswith(f"| {PAGE_ONE_CAPS['entry']}; `title` {PAGE_ONE_CAPS['title']} |")
    assert "At most four entries" in rows["`decision`"]
    assert rows["`lede`, `flag`"].rstrip().endswith(f"| {PAGE_ONE_CAPS['lede']} |")
    assert f"Its first sentence is its heading ({PAGE_ONE_CAPS['heading']} as printed)" in writing
    assert "Then at most two sentences" in writing

    principles = skill.files["principles.md"]
    assert '"<the caveat>, which matters if …" with a consequence for the decision' in principles
    assert "never the caveat said again" in principles
    assert "`{multiples.<arm>.<measure>}`" in rows["`headline`"]
    assert (
        "it names its measure by the page's own name for it and carries both numbers or the one gap"
        in rows["`decision`"]
    )
    assert 'Never type one: a typed "(shown)"' in writing
    assert 'No "only if", no second sentence' in principles
    assert "You don't order them." in principles


def test_the_editor_raises_an_overclaim_and_an_underclaim_alike_and_never_asks_for_a_hedge() -> None:
    """The editor's must_fix rules run both ways, hold a tag to its luck and a cost to its explanation, and its
    should_fix rules catch a hedged headline, a wall of repeats and a statistician's word; no rule asks for a
    qualifier."""
    editor = load_skill().editor().text
    must_fix = editor[editor.index("These are always must_fix:") : editor.index("- **`should_fix`**")]
    for rule in (
        "an overclaim: a gap that is likely but not shown stated as a fact",
        "a lead stated as a finding",
        'an underclaim: a finding that bears on the call hidden, flattened into "no difference", or left in `omitted` as',
        "a page one that shows one side",
        "a tag, typed or printed, or a strength word in any language, that disagrees with its luck figure",
        "sameness, however it is put",
        "a caveat that could reverse the call missing from page one",
        "a cost gap the call rests on with no word on what it is made of",
    ):
        assert rule in must_fix, rule
    should_fix = editor[editor.index("- **`should_fix`**") : editor.index("While revisions remain")]
    for rule in (
        "a headline with a hedging clause",
        "repeats page one without adding evidence",
        "the uncertainty explained again after page one",
        "a statistician's word above the appendix",
        "a strength tag typed rather than printed by its `|tag` key",
        "an undecided difference said as a test's outcome",
    ):
        assert rule in should_fix, rule
    for fact in ("`clear_difference_unsaid`", "`cost_unexplained`", "`untagged_difference`"):
        assert fact in editor, fact
    assert "an entry a reader can't look up" in should_fix
    assert "**Honesty and plainness pull the same way.**" in editor
    assert "Never ask for an added qualifier" in editor
    assert "a fix that makes page one longer is suspect" in editor


@pytest.mark.parametrize("note", NOTES)
def test_every_exemplar_shows_a_page_one_whose_headline_fits(note: str) -> None:
    """A model imitates the notes before it follows a rule, so each shows its page one, with one headline inside the
    page's cap that writes no retired wording, and ends with what does not transfer."""
    text = load_skill().files[f"exemplars/{note}"]
    assert "**Page one.**" in text and "**What doesn't transfer.**" in text
    headlines = re.findall(r'^- Headline: "([^"]+)"', text, flags=re.MULTILINE)
    assert len(headlines) == 1, f"{note} shows {len(headlines)} headlines"
    (headline,) = headlines
    assert len(headline) <= PAGE_ONE_CAPS["headline"], f"{note}: {len(headline)} characters: {headline}"
    assert not RETIRED_UNDECIDED.search(headline)


def test_every_headline_the_story_forms_show_fits_page_one() -> None:
    """``stories.md``'s headlines are imitated too: each is inside the page's cap and writes no retired wording."""
    headlines = re.findall(r'\*\*A headline that served:\*\* "([^"]+)"', load_skill().files["stories.md"])
    assert len(headlines) == 5, "one for each story form"
    for headline in headlines:
        assert len(headline) <= PAGE_ONE_CAPS["headline"], f"{len(headline)} characters: {headline}"
        assert not RETIRED_UNDECIDED.search(headline)


def test_the_round_b_note_reasons_to_the_shape_of_page_one_the_owner_approved() -> None:
    """The note for a control, one real candidate and an arm nobody would pick carries the approved page one's shape: a
    headline that says what happened to quality beside the cost (the owner, 2026-12-23), its multiple as the key prints
    it, the cost's cause and not its symptom, a point on each side that can be looked up, and the traps of reading only
    the intervals and of a table of the one score it won. Read over every comparison the campaign is decided on, its pass
    rates show no clear difference and the rest are leads (the owner, 2026-12-24), so its headline says no clear gain where
    it once said mixed."""
    note = load_skill().files["exemplars/kairo-round-b.md"]
    assert '- Headline: "Keep 1017: 1214 shows no clear gain in quality and costs 2.6 to 3.9 times as much."' in note
    assert "*Why it costs more:* paid searches and fact-checks:" in note and "is its symptom" in note
    for entry in ("*Why it costs more:*", "*In its favour:*", "*Against it:*", "- Also tested:"):
        assert entry in note, entry
    assert "Reading only the pass rates' intervals" in note
    assert 'left in `omitted` as "exploratory"' in note
    assert "(a lead)" in note and not re.search(r"\((?:clear|shown)\)", note), "off the pass rate, nothing is shown"


# The digest


def test_the_digest_is_the_same_for_the_same_files_in_any_order() -> None:
    """Two reads, and the same files given in reverse, digest alike; the digest is a full sha256."""
    skill = load_skill()
    reversed_files = dict(reversed(list(skill.files.items())))
    assert AnalystSkill(files=_source_files()).digest == skill.digest
    assert AnalystSkill(files=reversed_files).digest == skill.digest
    assert len(skill.digest) == 64 and int(skill.digest, 16) >= 0


def test_the_digest_moves_when_a_file_changes_or_moves() -> None:
    """An edit to one module, and a note's text under another path the index names, each give a new digest."""
    skill = load_skill()
    edited = dict(skill.files)
    edited["writing.md"] += "\nOne more line.\n"
    assert AnalystSkill(files=edited).digest != skill.digest

    note = "exemplars/r3-classifier.md"
    moved = {path: text for path, text in skill.files.items() if path != note}
    moved["exemplars/r3-classifier-moved.md"] = skill.files[note]
    moved["exemplars/INDEX.md"] = skill.files["exemplars/INDEX.md"].replace(
        "`r3-classifier.md`", "`r3-classifier-moved.md`"
    )
    assert AnalystSkill(files=moved).digest != skill.digest


def test_a_skill_text_digest_follows_its_text() -> None:
    """The same notes give the same text and digest; withholding one gives another text, and another digest."""
    skill = load_skill()
    first, again = skill.analyst(), skill.analyst()
    blind = skill.analyst(withhold=["r3-classifier.md"])
    assert first.digest == again.digest
    assert first.digest != blind.digest


# Every note


def test_the_analyst_is_given_the_whole_index_and_every_note_in_index_order() -> None:
    """With nothing withheld, every note the index lists reaches the analyst, each with its row, as the prototypes read
    them."""
    skill = load_skill()
    given = skill.analyst()
    assert given.exemplars == NOTES
    assert given.files == (*MODULES, "exemplars/INDEX.md", *(f"exemplars/{note}" for note in NOTES))
    assert f'<file path="exemplars/INDEX.md">\n{skill.files["exemplars/INDEX.md"].strip()}\n</file>' in given.text
    for note in NOTES:
        assert _index_row(given.text, note)
        assert f'<file path="exemplars/{note}">\n{skill.files[f"exemplars/{note}"].strip()}\n</file>' in given.text


def test_nothing_about_a_campaign_chooses_its_notes() -> None:
    """The analyst's text takes no campaign at all, only the notes to withhold: whatever a campaign's kind, design,
    names or measures, it is given the same notes, so no condition on what kind of eval it is can choose them."""
    skill = load_skill()
    assert list(inspect.signature(skill.analyst).parameters) == ["withhold"]
    assert skill.analyst() == skill.analyst()


@pytest.mark.parametrize("note", NOTES)
def test_a_withheld_note_and_its_index_row_are_left_out(note: str) -> None:
    """A blind run withholds its campaign's own note: neither the note nor its index row reaches the analyst, and every
    other note does."""
    skill = load_skill()
    blind = skill.analyst(withhold=[note])
    assert blind.exemplars == tuple(other for other in NOTES if other != note)
    assert f"exemplars/{note}" not in blind.files
    assert not _index_row(blind.text, note)
    assert skill.files[f"exemplars/{note}"].strip() not in blind.text
    for given in blind.exemplars:
        assert _index_row(blind.text, given)
    assert "**Don't copy an exemplar's structure.**" in blind.text


def test_the_index_carries_no_maintainers_instruction_and_no_system_text_holds_the_readme() -> None:
    """How to add a note, and what the Structure column is for, are the maintainers'; they sit in ``README.md`` beside
    the skill, which neither role reads."""
    skill = load_skill()
    assert "Add a note" not in skill.files["exemplars/INDEX.md"]
    assert "Add one whenever a report teaches something new" in skill.files["README.md"]
    for text in (skill.analyst().text, skill.editor().text):
        assert "README.md" not in text and skill.files["README.md"].strip() not in text


# Refusals


def test_a_skill_missing_a_module_is_refused_by_name() -> None:
    files = dict(load_skill().files)
    del files["statistics.md"]
    with pytest.raises(ValueError, match=r"missing statistics\.md"):
        AnalystSkill(files=files)


def test_a_note_without_an_index_row_is_refused() -> None:
    files = dict(load_skill().files)
    files["exemplars/r6-new.md"] = "# Reasoning note: a new campaign\n"
    with pytest.raises(ValueError, match=r"no row for r6-new\.md"):
        AnalystSkill(files=files)


def test_an_index_row_without_its_note_is_refused() -> None:
    files = dict(load_skill().files)
    del files["exemplars/r4-tradeoff.md"]
    with pytest.raises(ValueError, match=r"names notes that are not in the skill: r4-tradeoff\.md"):
        AnalystSkill(files=files)


def test_withholding_a_note_that_does_not_exist_is_refused() -> None:
    with pytest.raises(ValueError, match=r"no exemplar is named r9\.md"):
        load_skill().analyst(withhold=["r9.md"])


def test_withholding_one_name_given_as_a_bare_string_is_refused_by_its_type() -> None:
    """A single file name where a collection belongs is refused saying so, never split into its characters."""
    with pytest.raises(TypeError, match=r"not a str: pass \['kairo-round2\.md'\]"):
        load_skill().analyst(withhold="kairo-round2.md")
