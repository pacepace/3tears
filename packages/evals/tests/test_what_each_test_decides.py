"""Which test decides what: better or worse is called by one module, and nothing that claims a gap is small reads it.

Owner ruling, 2026-12-24: a version is better or worse when its gap is more than luck. ``analysis/luck.py`` counts luck
exactly for versions that behave alike, and ``analysis/shown.py`` is the one place that calls a row on it. The count is
too eager as a test of how big a gap is, so a claim about size (no worse than a margin, an equivalence, a floor, a
guardrail, a rule to stop) read on it would be wrong more often than it says. Each of those keeps its own test.

- **Only the modules named here import luck or the rule**, anywhere in the package, however the import is written and
  wherever it sits. One that starts to is red until someone says here what it does with it.
- **No module a claim about size is computed in reaches either**, through any run of imports. The bundle's schema and the
  words of the style guide name what is stored and are not followed: a type is not a decision.
- **In each module that holds both and reads a claim about size beside them**, the functions that touch either are named,
  and none that reads a margin, a floor or a guardrail is among them.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
_LUCK = "threetears.evals.analysis.luck"
_SHOWN = "threetears.evals.analysis.shown"

#: The modules that read luck, each with what it does with it.
_READ_LUCK = {
    "threetears/evals/analysis/shown.py": "calls a campaign's rows on it, the only module that calls anything",
    "threetears/evals/analysis/bundle/comparisons.py": (
        "asks which way a gap points, and whether trials nobody read are what kept a row from being called"
    ),
    "threetears/evals/analysis/campaign_readings.py": (
        "asks whether trials nobody read are what kept a row from being called"
    ),
    "threetears/evals/analysis/aa_check.py": "states how often luck would part two identical arms, beside the check",
    "threetears/evals/analysis/comparison_luck.py": "reads a stored comparison's luck, for the report input and code's page",
    "threetears/evals/analysis/report_input_build.py": "carries each contrast's luck to the report's analyst",
    "threetears/evals/analysis/report/doc_page/compare.py": (
        'reads the edge of "likely" alone, to say under the table how big a gap the page\'s luck words could miss'
    ),
    "threetears/evals/analysis/report/luck_words.py": "says it in words",
    "threetears/evals/analysis/report/keys/luck.py": (
        'reads the edge of "likely" alone, to say the level a quick comparison\'s range is read at'
    ),
    "threetears/evals/analysis/report/keys/families.py": (
        'reads the edge of "likely" alone, to say where a quick comparison\'s range leaves out zero'
    ),
    "threetears/evals/analysis/style.py": "reads the same edge, to say it in the glossary",
}

#: The modules that read the rule, each with what it asks it.
_READ_THE_RULE = {
    "threetears/evals/analysis/bundle/comparisons.py": "has every row a campaign is decided on called together",
    "threetears/evals/analysis/campaign_readings.py": "has every pair of a choice called together, and says why a row was not",
    "threetears/evals/analysis/bundle/assemble.py": (
        "asks how often a campaign could call anything by luck, where comparisons joined it after the first results"
    ),
    "threetears/evals/analysis/comparison_luck.py": "asks how few cases could tell two versions apart, to say beside a row",
    "threetears/evals/analysis/bundle/schema.py": "names why a row was held back, as a stored field's type",
    "threetears/evals/analysis/__init__.py": "exports that type, which a host reads off the stored field",
}

#: The modules that name what is stored, and compute nothing: an import of one is not followed.
_NAMES_ALONE = frozenset({"threetears.evals.analysis.bundle.schema", "threetears.evals.analysis.style"})

#: The modules that compute a claim about how big a gap is, or a reading every claim rests on. One split out of these,
#: or that comes to compute one, goes here.
_KEEP_THEIR_OWN_TEST = (
    # every reading's arithmetic, the bets, the intervals and the guardrail's rule
    "analysis/stats.py",
    "analysis/significance.py",
    "analysis/permutation.py",
    "kernel/seeded_draw.py",
    # the floors and the bars, and the margins a page states
    "analysis/floors.py",
    "analysis/bundle/bars.py",
    "analysis/criteria.py",
    "analysis/report_margins.py",
    "quick/guardrails.py",
    # which readings a campaign is decided on, over which cells and trials, in which committed order
    "analysis/bundle/deciding.py",
    "analysis/bundle/measures.py",
    "analysis/bundle/design.py",
    "analysis/bundle/cell_reads.py",
    "analysis/bundle/trials.py",
    # which versions count, and which came late
    "analysis/bundle/counted.py",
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


def _names(source: str) -> set[str]:
    """Every module of the framework a source names in a string of its own."""
    strings = (node.value for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Constant))
    return {value for value in strings if isinstance(value, str) and _NAMED.fullmatch(value)}


def _importers(module: str) -> set[str]:
    """Every file of the package that imports ``module``."""
    return {
        path.relative_to(_SRC).as_posix()
        for path in _SRC.rglob("*.py")
        if module in _imports(path.read_text(encoding="utf-8"), ".".join(path.relative_to(_SRC).parent.parts))
    }


def test_only_the_named_modules_import_luck_or_the_rule_that_calls_on_it() -> None:
    assert _importers(_LUCK) == set(_READ_LUCK), "name the module here with what it does with luck, or stop"
    assert _importers(_SHOWN) == set(_READ_THE_RULE), "name the module here with what it asks the rule, or stop"


def test_the_stored_shape_takes_a_type_of_the_rule_and_nothing_else() -> None:
    source = (_SRC / "threetears/evals/analysis/bundle/schema.py").read_text(encoding="utf-8")
    found = {name for name in _imports(source, "threetears.evals.analysis.bundle") if name.startswith((_SHOWN, _LUCK))}
    assert found == {_SHOWN, f"{_SHOWN}.HeldBack"}


def test_no_claim_about_how_big_a_gap_is_reaches_luck_through_any_import() -> None:
    """Followed to the end, so a module split out of one of these is held to it with no list to add it to."""
    kept_apart = {_LUCK, _SHOWN}
    reached_from = {
        "threetears.evals." + path.removesuffix(".py").replace("/", "."): "" for path in _KEEP_THEIR_OWN_TEST
    }
    waiting = list(reached_from)
    for module in waiting:
        assert (_SRC / (module.replace(".", "/") + ".py")).is_file(), f"{module} is gone: name what took its place"
    while waiting:
        module = waiting.pop()
        assert module not in kept_apart, f"a claim about size reaches {module} from {reached_from[module]}"
        path = _SRC / (module.replace(".", "/") + ".py")
        if module in _NAMES_ALONE or not path.is_file():
            continue  # names alone, a package, or a name a module holds
        source = path.read_text(encoding="utf-8")
        named = _names(source) if reached_from[module] == "" else set()
        for found in _imports(source, module.rpartition(".")[0]) | named:
            if found.startswith("threetears.evals.") and found not in reached_from:
                reached_from[found] = module
                waiting.append(found)
    assert "threetears.evals.schema.models" in reached_from, "no import is followed, so this checks nothing"


#: The functions that name luck or the rule, in each module that holds both and reads a claim about size beside them.
_TOUCH_EITHER = {
    "bundle/comparisons.py": {
        "_Tested.lost",
        "_by_direction",
        "_called",
        "_in_every_reading",
        "_read_alone",
        "_read_together",
        "_side_trials",
        "_tilted_p",
        "_why_uncalled",
        "called_together",
        "identical_arms_family",
    },
    "campaign_readings.py": {"_Pair.alone", "_Pair.interval", "_lost_of", "_open_on_unread", "_pair_readings"},
}

#: The functions there that read a claim about size, by their names.
_READS_A_SIZE = re.compile("guardrail|margin|within|floor|drop")


@pytest.mark.parametrize("module", _TOUCH_EITHER)
def test_where_a_module_holds_both_no_guardrail_floor_or_margin_is_read_on_luck(module: str) -> None:
    source = (_SRC / "threetears/evals/analysis" / module).read_text(encoding="utf-8")
    tree = ast.parse(source)
    taken = {
        name.asname or name.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module in (_LUCK, _SHOWN)
        for name in node.names
    }
    functions = {
        f"{owner.name}.{node.name}" if isinstance(owner, ast.ClassDef) else node.name: node
        for owner in ast.walk(tree)
        if isinstance(owner, ast.Module | ast.ClassDef)
        for node in owner.body
        if isinstance(node, ast.FunctionDef)
    }
    touching = {
        name
        for name, function in functions.items()
        if any(isinstance(node, ast.Name) and node.id in taken for part in function.body for node in ast.walk(part))
    }
    assert touching == _TOUCH_EITHER[module]
    sizes = {name for name in functions if _READS_A_SIZE.search(name)}
    assert sizes and not sizes & touching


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
    assert _LUCK in _imports(source, "threetears.evals.analysis")
