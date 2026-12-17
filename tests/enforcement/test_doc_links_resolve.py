"""enforcement: a relative link in the docs a reader follows names a file that exists and a heading in it.

A heading is renamed and the pages linking to it are not: the link still opens the page, at its top, so nobody sees it
break. Held over the root README, ``docs/`` and the evals package's pages; a link inside a code span or a fence is an
example, not a link, and an address on the web is not read here.
"""

from __future__ import annotations

import re
from collections import Counter
from functools import cache
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]

_FENCE = re.compile(r"^ {0,3}(```+|~~~+).*?^ {0,3}\1[^\n]*$", re.M | re.S)
_CODE = re.compile(r"(`+)(?!`).+?(?<!`)\1(?!`)", re.S)
_LINK = re.compile(r"\]\(<?([^)<>\s]+)>?(?:\s+\"[^\"]*\")?\)")
_HEADING = re.compile(r"^ {0,3}#{1,6}\s+(.+?)\s*#*\s*$", re.M)
_EXPLICIT = re.compile(r"<[^>]*\b(?:id|name)=\"([^\"]+)\"")


#: an on-ramp trial's output, which git ignores: what an agent wrote there is no page of ours
_TRIAL_OUTPUT = Path("packages/evals/onramp/runs")


def _pages(root: Path) -> list[Path]:
    """every page held, in a repository at ``root``."""
    found = [*sorted((root / "docs").rglob("*.md")), *sorted((root / "packages/evals").rglob("*.md"))]
    return [root / "README.md", *(page for page in found if not page.is_relative_to(root / _TRIAL_OUTPUT))]


@cache
def _anchors(page: Path) -> frozenset[str]:
    """the anchors ``page`` has, as GitHub makes them: each heading's slug (a repeat numbered), and explicit ids."""
    text = _FENCE.sub("", page.read_text(encoding="utf-8"))
    seen: Counter[str] = Counter()
    found = set(_EXPLICIT.findall(text))
    for heading in _HEADING.findall(text):
        shown = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading).replace("`", "")
        slug = re.sub(r"[^\w\- ]", "", shown.lower()).replace(" ", "-")
        found.add(f"{slug}-{seen[slug]}" if seen[slug] else slug)
        seen[slug] += 1
    return frozenset(found)


def _broken(root: Path) -> list[str]:
    """every relative link of the pages under ``root`` that names no file, or no heading of the page it names."""
    broken: list[str] = []
    for page in _pages(root):
        text = _CODE.sub("", _FENCE.sub("", page.read_text(encoding="utf-8")))
        for link in _LINK.findall(text):
            if re.match(r"[a-z][a-z0-9+.-]*:", link, re.I) or link.startswith("/"):
                continue
            path, _, anchor = link.partition("#")
            target = (page.parent / path).resolve() if path else page
            if not target.exists():
                broken.append(f"{page.relative_to(root)}: {link} names no file")
            elif anchor and target.suffix == ".md" and anchor not in _anchors(target):
                broken.append(f"{page.relative_to(root)}: {link} names no heading there")
    return broken


def test_every_relative_link_names_a_file_and_a_heading() -> None:
    """Flips if a page is moved or a heading reworded and a link to it is left behind."""
    assert len(_pages(_REPO_ROOT)) > 20, "the pages are no longer where this test looks"
    assert _broken(_REPO_ROOT) == []


def test_a_missing_file_and_a_renamed_heading_are_each_named(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "packages/evals/onramp/runs/trial").mkdir(parents=True)
    (tmp_path / "packages/evals/onramp/runs/trial/NOTES.md").write_text("[left by a trial](gone.md)\n")
    (tmp_path / "README.md").write_text(
        "[a](docs/a.md#b-the-new-name) [b](docs/a.md#b-the-old-name) [c](gone.md) `[d](gone.md)` [e](https://x.test/#y)\n"
    )
    (tmp_path / "docs/a.md").write_text("# A\n\n## B: the `new` name\n")
    assert _broken(tmp_path) == [
        "README.md: docs/a.md#b-the-old-name names no heading there",
        "README.md: gone.md names no file",
    ]
