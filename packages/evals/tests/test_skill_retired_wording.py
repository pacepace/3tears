"""Every analyst skill this package ships says how sure a finding is by its luck, and never in the retired wordings.

The owner retired the undecided wordings from everything the package prints (2026-12-22): "cannot tell apart" and the
"separated" forms before it each say less than the luck figure does, and a reader takes most of them for "the same". A
finding says its direction and carries its tag, "10 points lower (likely)". The renderer refuses the wordings above a
written page's appendix, and a report the writer drafts sits beside what the skill teaches, so a skill that teaches one
puts it back on the page. Held here on every Markdown file of every skill the package ships: the shipped skill and each
example's skills under ``examples/*/skills/``. A candidate skill is built from the shipped one where it runs, so no
checked-in copy is scanned.

The wordings are the page's own (:data:`~packages.evals.tests.retired_wording_support.RETIRED_UNDECIDED`), and the
statistical verb "separated" in any form. A skill names them only to forbid them, as one quoted list (:data:`AVOIDED`):
where the analyst is told what never to write (``writing.md``) and where the editor raises a draft that uses them
(``editor.md``). Anywhere else a wording fails, naming its file and line.

One directory is left out, by name: rung 5's ``skills/control/``, a frozen copy of the skill shipped on 2026-11-03.
Every rung-5 writer recording is keyed by its digest (and the lead-first arm's, which is built from it), so a word
changed there leaves all 14 reports unreplayable until they are recorded again at a model's price.

Mutations that turn this file red: a skill file writing "cannot tell the two apart", "not separated" or "separated
from zero" anywhere outside the quoted list; the list dropped from the analyst's rule or the editor's; the tag that
replaces them dropped from either; a skill directory added under an example without being scanned.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from packages.evals.tests.retired_wording_support import RETIRED_UNDECIDED
from threetears.evals.analysis.report.luck_words import LUCK_TAGS

PACKAGE: Final = Path(__file__).resolve().parents[1]

#: The shipped skill's directory, as the source tree holds it.
SHIPPED: Final = PACKAGE / "src" / "threetears" / "evals" / "analysis" / "analyst" / "skill"

#: Rung 5's frozen control: its recordings are keyed by its digest, so its words stay as recorded.
FROZEN: Final = PACKAGE / "examples" / "5-writer" / "skills" / "control"

#: The statistical verb in any form: "separated", "separates", "separating". "Separate charts" and "separately" are
#: other words.
RETIRED: Final = re.compile(r"\bseparat(?:ed|es|ing|ion)\b", re.IGNORECASE)

#: The one form a skill names the retired wordings in: quoted, as the words never to write.
AVOIDED: Final = '"cannot tell apart", "not separated" or "separated from zero"'

#: The files that name the retired wordings to forbid them: the analyst's rule and the editor's.
NAMING_FILES: Final = ("editor.md", "writing.md")


def _skill_files() -> Iterator[Path]:
    """Every Markdown file of every skill the package ships, the frozen control's aside."""
    yield from SHIPPED.rglob("*.md")
    for skills in sorted((PACKAGE / "examples").glob("*/skills")):
        yield from (path for path in skills.rglob("*.md") if FROZEN not in path.parents)


def test_no_skill_file_writes_a_retired_wording_outside_the_quoted_list() -> None:
    files = sorted(_skill_files())
    hits = [
        f"{path.relative_to(PACKAGE)}:{number}: {match.group(0)!r}"
        for path in files
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        for pattern in (RETIRED_UNDECIDED, RETIRED)
        for match in pattern.finditer(line.replace(AVOIDED, ""))
    ]
    assert hits == [], (
        "a skill teaches a retired wording; write the direction and its tag, '10 points lower (likely)':\n"
        + ("\n".join(hits))
    )


def test_the_analyst_and_the_editor_each_forbid_the_retired_wordings_and_name_the_tag_that_replaces_them() -> None:
    for name in NAMING_FILES:
        text = (SHIPPED / name).read_text(encoding="utf-8")
        assert AVOIDED in text, f"{SHIPPED.relative_to(PACKAGE)}/{name} does not name the retired wordings to avoid"
        assert "the direction and its tag" in text, f"{SHIPPED.relative_to(PACKAGE)}/{name} names no replacement"
        assert f"({LUCK_TAGS['likely']})" in text, f"{SHIPPED.relative_to(PACKAGE)}/{name} shows no tagged finding"


def test_every_retired_wording_the_list_names_is_one_the_page_refuses() -> None:
    """The quoted list and the page's own pattern are one rule: each wording the skill forbids is refused on a page."""
    for wording in re.findall(r'"([^"]+)"', AVOIDED):
        assert RETIRED_UNDECIDED.search(wording), wording


def test_the_scan_reads_every_skill_directory_and_leaves_out_only_the_frozen_control() -> None:
    files = set(_skill_files())
    assert SHIPPED / "statistics.md" in files
    assert PACKAGE / "examples" / "5-writer" / "skills" / "lead-first.md" in files
    assert not any(FROZEN in path.parents for path in files)
    assert (FROZEN / "statistics.md").is_file(), "the frozen control moved; point FROZEN at it"


def test_the_pattern_reads_the_retired_verb_and_none_of_its_neighbours() -> None:
    for retired in ("not separated", "nothing separates", "Separated from zero", "separating the arms"):
        assert RETIRED.search(retired), retired
    for kept in ("separate charts", "show it separately", "likely worse"):
        assert not RETIRED.search(kept), kept
