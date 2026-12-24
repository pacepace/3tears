"""Luck is a figure for a reader: no module that decides reads it.

``analysis/luck.py`` holds a paired sign-flip that is exact for arms that are the same and too eager as a test of the
mean, so a verdict, a gate, a floor, a margin or a stopping rule read on it would be wrong more often than it says.

- **Only the readers named here import it**, anywhere in the package, however the import is written and wherever it
  sits; a module that starts to is red until someone says it decides nothing.
- **No file that decides is, or imports, luck or one of those readers**, so no decision reaches luck through one. The
  figure's own error rate is certified (``stats_certificate.py``, ``luck.*``), which makes it a file the certificate is
  counted on (``FOR_A_READER``) and not one that decides (``DECIDES``).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from packages.evals.tests.stats_certificate import DECIDES, imported_files

_SRC = Path(__file__).resolve().parents[1] / "src"
_LUCK = "threetears.evals.analysis.luck"
_ANALYSIS = "packages/evals/src/threetears/evals/analysis/"

#: The modules that read luck, each with what it does with it.
_READERS = {
    "threetears/evals/analysis/aa_check.py": "states how often luck would part two identical arms, beside the check",
    "threetears/evals/analysis/comparison_luck.py": "reads a stored comparison's luck, for the report input and code's page",
    "threetears/evals/analysis/report_input_build.py": "carries each contrast's luck to the report's analyst",
    "threetears/evals/analysis/report/doc_page/compare.py": (
        'reads the edge of "likely" alone, to say under the table how big a gap the page\'s luck words could miss'
    ),
    "threetears/evals/analysis/report/luck_words.py": "says it in words",
}


def _reads_luck(source: str, package: str) -> bool:
    """Whether a module's source imports the luck module, at any depth, absolutely or relative to ``package``."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import) and any(name.name == _LUCK for name in node.names):
            return True
        if isinstance(node, ast.ImportFrom):
            parts = package.split(".")
            base = ".".join(parts[: len(parts) - node.level + 1]) if node.level else ""
            module = ".".join(part for part in (base, node.module) if part)
            if module == _LUCK or any(f"{module}.{name.name}" == _LUCK for name in node.names):
                return True
    return False


def test_only_the_named_readers_import_luck() -> None:
    found = {
        path.relative_to(_SRC).as_posix()
        for path in _SRC.rglob("*.py")
        if _reads_luck(path.read_text(encoding="utf-8"), ".".join(path.relative_to(_SRC).parent.parts))
    }
    assert found == set(_READERS), "luck is a figure for a reader: name the module here with what it does, or stop"


def test_no_file_that_decides_is_or_imports_a_reader_of_luck() -> None:
    reached = set(imported_files(DECIDES)) | set(DECIDES)
    assert _ANALYSIS + "stats.py" in reached, "the files that decide are not found, so this checks nothing"
    assert not reached & {_ANALYSIS + "luck.py", *(f"packages/evals/src/{reader}" for reader in _READERS)}


@pytest.mark.parametrize(
    "source",
    [
        "from threetears.evals.analysis.luck import luck_p",
        "from threetears.evals.analysis import luck",
        "import threetears.evals.analysis.luck as odds",
        "def f():\n    from .luck import luck_p",
    ],
)
def test_each_way_of_importing_it_is_seen(source: str) -> None:
    assert _reads_luck(source, "threetears.evals.analysis")
