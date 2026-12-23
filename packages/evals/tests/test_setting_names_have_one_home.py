"""The recording switch and the fallback-list names are spelled in one place, and every reader imports them.

``THREETEARS_EVALS_RECORD`` is :data:`threetears.evals.kernel.RECORD_ENV`, read by
:func:`threetears.evals.kernel.rerecording` (``kernel/record_switch.py``, which both the engine and the client reach,
though neither may import the other; ``threetears.evals.quick.tools`` re-exports it), and
``THREETEARS_EVALS_<VARIABLE>_FALLBACKS`` is :func:`threetears.evals.providers.wire.fallback_list_variable`, which
only the client and the tools outside it read. A reader that spells either name itself goes inert at
the next rename and nothing says so: the on-ramp's fallback guard did, and let a live run be billed on a second key
past its cap.

**What is held.** Every file under ``packages/evals`` except the two homes and this file's samples:

- a Python file: every string literal that is not prose, an f-string read with each placeholder as ``{}``.
  A docstring, or any other string standing alone as a statement, is prose, and so is a comment;
- a file an operator or a tool reads settings from (TOML, shell, YAML, INI, JSON, text): its whole text.

Left out, as prose that names the settings for a reader: Markdown (the docs, the examples' READMEs), ``llms.txt``, and
``MIGRATIONS.toml``, which records the rename. A recording (``.jsonl``) and a rendered page are data a run wrote, not
readers. Shell readers outside the package (``scripts/test.sh``, ``scripts/_route.sh``) cannot import and are not
walked.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest

from threetears.evals.providers.wire import fallback_list_variable
from threetears.evals.kernel import RECORD_ENV

PACKAGE: Final = Path(__file__).resolve().parents[1]

#: Where each name is spelled: the only files allowed to, the switch's and the fallback lists'.
HOMES: Final = (
    PACKAGE / "src" / "threetears" / "evals" / "kernel" / "record_switch.py",
    PACKAGE / "src" / "threetears" / "evals" / "providers" / "wire.py",
)

#: The files not held: the homes, and this file, whose samples spell each shape the walk reads.
_UNHELD: Final = frozenset({*HOMES, Path(__file__).resolve()})

#: A spelling of either name. A placeholder an f-string fills reads as ``{}``, so the fallback template is caught too.
SPELLED: Final = re.compile(r"\bTHREETEARS_EVALS_RECORD\b|\bTHREETEARS_EVALS_(?:\w|\{\})*_FALLBACKS\b")

#: The cheap test a file must pass before it is parsed: both names start with it.
_STEM: Final = "THREETEARS_EVALS_"

#: Files that name the settings as prose for a reader, by name or by suffix.
_PROSE_NAMES: Final = frozenset({"llms.txt", "MIGRATIONS.toml"})
_PROSE_SUFFIXES: Final = frozenset({".md"})

#: Files other than Python an operator or a tool reads settings from.
_SETTINGS_SUFFIXES: Final = frozenset({".toml", ".sh", ".yaml", ".yml", ".ini", ".cfg", ".json", ".txt"})


def _walked() -> Iterator[Path]:
    """Every file under the package, less tool state (a ``.``-named directory) and bytecode caches."""
    for path in sorted(PACKAGE.rglob("*")):
        parts = path.relative_to(PACKAGE).parts[:-1]
        if path.is_file() and not any(part.startswith(".") or part == "__pycache__" for part in parts):
            yield path


def _text_of(node: ast.JoinedStr) -> str:
    """An f-string's text with each placeholder as ``{}``."""
    return "".join(
        part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else "{}" for part in node.values
    )


def _python_spellings(source: str) -> list[tuple[int, str]]:
    """Each string literal in ``source`` that spells either name, by line: prose (a string standing alone as a
    statement, a docstring among them) and comments are left out.

    :param source: A Python module's text.
    :return: ``(line, text)`` for each literal that spells one, in the order met.
    """
    tree = ast.parse(source)
    prose = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    inside_fstrings = {id(part) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for part in node.values}
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if id(node) in prose:
            continue
        if isinstance(node, ast.JoinedStr):
            text = _text_of(node)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in inside_fstrings:
            text = node.value
        else:
            continue
        if SPELLED.search(text):
            found.append((node.lineno, text))
    return sorted(found)


def _spellings(path: Path) -> list[str]:
    """Where ``path`` spells either name, as ``file:line: text``; ``[]`` for a file that is not held."""
    if path in _UNHELD or path.name in _PROSE_NAMES or path.suffix in _PROSE_SUFFIXES:
        return []
    if path.suffix != ".py" and path.suffix not in _SETTINGS_SUFFIXES:
        return []
    text = path.read_text(encoding="utf-8")
    if _STEM not in text:
        return []
    where = path.relative_to(PACKAGE)
    if path.suffix == ".py":
        return [f"{where}:{line}: {spelled!r}" for line, spelled in _python_spellings(text)]
    return [f"{where}:{line}" for line, row in enumerate(text.splitlines(), start=1) if SPELLED.search(row)]


def test_no_file_spells_the_recording_switch_or_a_fallback_list_name_outside_its_home() -> None:
    spelled = [site for path in _walked() for site in _spellings(path)]

    assert spelled == [], (
        "import RECORD_ENV (or rerecording) from threetears.evals.kernel, or fallback_list_variable from "
        "threetears.evals.providers.wire, instead:\n" + "\n".join(spelled)
    )


def test_each_home_holds_its_name() -> None:
    """The names the walk looks for are the ones the homes spell, so a rename there moves the walk's pattern too."""
    assert SPELLED.fullmatch(RECORD_ENV)
    assert SPELLED.fullmatch(fallback_list_variable("ANTHROPIC_API_KEY"))
    switch, lists = (home.read_text(encoding="utf-8") for home in HOMES)
    assert _python_spellings(switch), "the switch's home spells no name: the walk reads nothing"
    # the fallback lists' name is built from its prefix there, so the home holds both of its pieces
    assert '_FALLBACKS_ENV_PREFIX: Final = "THREETEARS_EVALS_"' in lists and '_FALLBACKS"' in lists


@pytest.mark.parametrize(
    ("source", "lines"),
    [
        pytest.param('import os\nos.environ.get("THREETEARS_EVALS_RECORD")\n', [2], id="a-read"),
        pytest.param('KEYS = ("A", "THREETEARS_EVALS_RECORD")\n', [1], id="a-tuple-of-names"),
        pytest.param('def f(key):\n    return f"THREETEARS_EVALS_{key}_FALLBACKS"\n', [2], id="the-template"),
        pytest.param('X = "THREETEARS_EVALS_ANTHROPIC_API_KEY_FALLBACKS"\n', [1], id="one-list-by-name"),
        pytest.param('MESSAGE = "record it with THREETEARS_EVALS_RECORD=1"\n', [1], id="in-a-message"),
        pytest.param('def f():\n    """Set ``THREETEARS_EVALS_RECORD=1``."""\n', [], id="a-docstring"),
        pytest.param("X = 1  # THREETEARS_EVALS_RECORD\n", [], id="a-comment"),
        pytest.param('X = "THREETEARS_EVALS_RECORDING"\n', [], id="a-longer-name"),
        pytest.param('X = f"{RECORD_ENV}=1"\n', [], id="imported"),
    ],
)
def test_the_walk_reads_each_spelling_it_claims_and_no_other(source: str, lines: list[int]) -> None:
    assert [line for line, _ in _python_spellings(source)] == lines
