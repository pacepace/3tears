"""Luck is a figure for a reader: no module that decides reads it.

``analysis/luck.py`` holds a paired sign-flip that is exact for arms that are the same and too eager as a test of the
mean, so a verdict, a gate, a floor, a margin or a stopping rule read on it would be wrong more often than it says.

- **Only the readers named here import it**, anywhere in the package, however the import is written and wherever it
  sits; a module that starts to is red until someone says it decides nothing.
- **No module that decides reaches luck or one of those readers**, through any run of imports.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
_LUCK = "threetears.evals.analysis.luck"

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


#: The modules that compute a reading a decision is made on. One split out of these, or that comes to decide, goes here.
_DECIDES = (
    # every reading's arithmetic, the bets and the intervals
    "analysis/stats.py",
    "analysis/significance.py",
    "analysis/permutation.py",
    "kernel/seeded_draw.py",
    # which readings a family is made of, over which cells and trials, in which committed order
    "analysis/bundle/comparisons.py",
    "analysis/bundle/measures.py",
    "analysis/bundle/design.py",
    "analysis/bundle/cell_reads.py",
    "analysis/bundle/trials.py",
    "analysis/cells.py",
    "schema/hashing.py",
    # which measures a question's family holds (family_measure)
    "kernel/declaration.py",
    # which runs the bet reads as one comparison (QUICK_PATH_KINDS)
    "kernel/candidate_kind.py",
    # which results count, and what a cell's figure is
    "kernel/result_condition.py",
    "kernel/metrics.py",
    "kernel/scoring.py",
    "kernel/claims/readings.py",
    "kernel/unit_rubric.py",
    "analysis/reporting.py",
    "analysis/confusion.py",
    # a claim read's draw, interval and lean test
    "analysis/claim_read.py",
    # the strata it draws over and the most claims it takes of one cell (STRATA_OF, CLAIMS_PER_CELL)
    "schema/claim_read.py",
    # the digest of a cell's evidence, which seeds its draw (claim_evidence_digest)
    "kernel/claims/grading.py",
)

#: A module named in a string: a lazy export's table, or ``import_module("threetears...")``.
_NAMED = re.compile(r"threetears(?:\.\w+)+")


def _imports(source: str, package: str) -> set[str]:
    """Every module a module's source imports, at any depth, absolutely or relative to ``package``: each ``from x import
    y`` as both ``x`` and ``x.y``, since ``y`` may be a module."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(name.name for name in node.names)
        if isinstance(node, ast.ImportFrom):
            parts = package.split(".")
            base = ".".join(parts[: len(parts) - node.level + 1]) if node.level else ""
            module = ".".join(part for part in (base, node.module) if part)
            found.update((module, *(f"{module}.{name.name}" for name in node.names)))
    return found


def _reads_luck(source: str, package: str) -> bool:
    """Whether a module's source imports the luck module."""
    return _LUCK in _imports(source, package)


def _names(source: str) -> set[str]:
    """Every module of the framework a source names in a string of its own."""
    strings = (node.value for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Constant))
    return {value for value in strings if isinstance(value, str) and _NAMED.fullmatch(value)}


def test_only_the_named_readers_import_luck() -> None:
    found = {
        path.relative_to(_SRC).as_posix()
        for path in _SRC.rglob("*.py")
        if _reads_luck(path.read_text(encoding="utf-8"), ".".join(path.relative_to(_SRC).parent.parts))
    }
    assert found == set(_READERS), "luck is a figure for a reader: name the module here with what it does, or stop"


def test_no_file_that_decides_reaches_luck_through_any_import() -> None:
    """Followed to the end, so a module split out of a deciding one is held to it with no list to add it to."""
    kept_apart = {_LUCK, *(reader.removesuffix(".py").replace("/", ".") for reader in _READERS)}
    reached_from = {"threetears.evals." + path.removesuffix(".py").replace("/", "."): "" for path in _DECIDES}
    waiting = list(reached_from)
    while waiting:
        module = waiting.pop()
        assert module not in kept_apart, f"a decision reaches {module}, which reads luck, from {reached_from[module]}"
        path = _SRC / (module.replace(".", "/") + ".py")
        if not path.is_file():
            continue  # a package, or a name a module holds
        source = path.read_text(encoding="utf-8")
        named = _names(source) if reached_from[module] == "" else set()
        for found in _imports(source, module.rpartition(".")[0]) | named:
            if found.startswith("threetears.evals.") and found not in reached_from:
                reached_from[found] = module
                waiting.append(found)
    assert "threetears.evals.schema.models" in reached_from, "no import is followed, so this checks nothing"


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
