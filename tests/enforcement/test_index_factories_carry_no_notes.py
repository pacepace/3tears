"""enforcement: a SQLAlchemy ``Index`` in the sources carries no index notes in its ``info``.

An index's purpose, plan test and reason are written once: in the migration that builds it, or in
``tests/enforcement/_index_declarations.txt`` when its migration carries none. The index walk applies them to the
index by name wherever it is declared. A table factory's ``Index(..., info={"purpose": ...})`` is a second copy of the
same notes: someone edits one copy, and the walk reads the other. So no ``Index`` under any package's ``src/`` may
hold a ``purpose``, ``plan_test`` or ``reason`` key in its ``info``.
"""

from __future__ import annotations

import ast
from pathlib import Path

from threetears.enforcement.common import find_local_src_roots, parse_python_path

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: the notes the index walk reads off a SQLAlchemy ``Index``'s ``info`` (``no_whole_reads.schema._info``)
_NOTE_KEYS = frozenset({"purpose", "plan_test", "reason"})


def _info_keys(info: ast.expr) -> list[str]:
    """the keys an ``info=`` value spells: a dict literal's constant keys, or ``dict(...)``'s keywords.

    :param info: the ``info`` keyword's value
    :ptype info: ast.expr
    :return: the keys, in order
    :rtype: list[str]
    """
    if isinstance(info, ast.Dict):
        return [key.value for key in info.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)]
    if isinstance(info, ast.Call) and isinstance(info.func, ast.Name) and info.func.id == "dict":
        return [keyword.arg for keyword in info.keywords if keyword.arg is not None]
    return []


def _offences(path: Path) -> list[tuple[int, str]]:
    """each ``Index(...)`` in ``path`` whose ``info`` carries an index note.

    :param path: a source file
    :ptype path: Path
    :return: ``(line, key)`` for each note found
    :rtype: list[tuple[int, str]]
    """
    found: list[tuple[int, str]] = []
    for node in ast.walk(parse_python_path(path)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if name != "Index":
            continue
        for keyword in node.keywords:
            if keyword.arg == "info":
                found.extend((node.lineno, key) for key in _info_keys(keyword.value) if key in _NOTE_KEYS)
    return found


def _sources() -> list[Path]:
    """every Python module under the repo's own ``src/`` trees.

    :return: the modules, sorted
    :rtype: list[Path]
    """
    return sorted(path for root in find_local_src_roots(_REPO_ROOT) for path in root.rglob("*.py"))


def test_no_index_in_the_sources_carries_its_notes_in_info() -> None:
    """Flips if any ``Index`` under a package's ``src/`` holds a ``purpose``, ``plan_test`` or ``reason`` key in its
    ``info``: move the note to the index's migration, or to ``_index_declarations.txt`` when the migration has none,
    and leave the ``Index`` bare."""
    offenders = [
        f"{path.relative_to(_REPO_ROOT).as_posix()}:{line} info[{key!r}]"
        for path in _sources()
        for line, key in _offences(path)
    ]
    assert offenders == [], offenders


def test_the_scan_reads_the_table_factories() -> None:
    """Flips if the scan stops reaching the modules that declare SQLAlchemy indexes: a scan reading nothing passes
    everything."""
    sources = {path.relative_to(_REPO_ROOT).as_posix() for path in _sources()}
    for factory in (
        "packages/scheduled-jobs/src/threetears/scheduled_jobs/tables.py",
        "packages/agent/wake/src/threetears/agent/wake/tables.py",
        "packages/agent/skills/src/threetears/agent/skills/tables.py",
    ):
        assert factory in sources, factory


def test_a_planted_index_note_is_caught(tmp_path: Path) -> None:
    """Flips if the scan misses a note in either spelling of ``info`` (a dict literal, ``dict(...)``), on a bare or an
    attribute ``Index``, or reports an ``info`` that carries no note."""
    planted = tmp_path / "planted.py"
    planted.write_text(
        "import sqlalchemy as sa\n"
        "from sqlalchemy import Index\n"
        'Index("a", "x", info={"purpose": "p", "plan_test": "t"})\n'
        'sa.Index("b", "x", info=dict(reason="r"))\n'
        'Index("c", "x", info={"owner": "o"})\n'
        'Index("d", "x")\n',
        encoding="utf-8",
    )
    assert _offences(planted) == [(3, "purpose"), (3, "plan_test"), (4, "reason")]
