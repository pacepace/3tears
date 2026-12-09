"""enforcement: the codebase holds exactly one ``probe`` declaration, the empty-table probe's, so a second needs a
deliberate change here.

WHY (Pace 2026-12-02, "declare it"): the empty-table probe (``keyed.empty_tables`` through
``threetears.core.keyed.counts._newest_exists``) steps past gone or superseded versions to the first key whose newest
is live, so no key it pins bounds it and the no-whole-reads gate cannot judge its predicate. Pace declared that one
probe, its proof the live plan test on PostgreSQL and YugabyteDB. The kind (``probe`` in
:data:`threetears.enforcement.no_whole_reads.walker.DECLARED_KINDS`) lets through only ``unknown-predicate`` and
``calls-whole-read`` of a statement ending ``LIMIT 1``; this test holds it to the one statement it was ruled for.
"""

from __future__ import annotations

import ast
from pathlib import Path

from threetears.enforcement.common import find_local_src_roots

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: the one probe Pace declared: where it is written, and the function holding it
_THE_PROBE = ("packages/core/src/threetears/core/keyed/counts.py", "_newest_exists")

#: the calls declaring a read whole (``threetears.core.declared``)
_DECLARATIONS = frozenset({"whole_read", "whole_read_block"})


def _probes() -> list[tuple[str, str]]:
    """every ``probe`` declaration in the repo's sources: its file and enclosing function.

    :return: ``(path, function)`` each, repo-relative
    :rtype: list[tuple[str, str]]
    """
    found: list[tuple[str, str]] = []
    for root in find_local_src_roots(_REPO_ROOT):
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for function in ast.walk(tree):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(function):
                    if not isinstance(node, ast.Call):
                        continue
                    func = node.func
                    name = (
                        func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
                    )
                    kind = next((keyword.value for keyword in node.keywords if keyword.arg == "kind"), None)
                    if name in _DECLARATIONS and isinstance(kind, ast.Constant) and kind.value == "probe":
                        found.append((path.relative_to(_REPO_ROOT).as_posix(), function.name))
    return found


def test_the_codebase_holds_exactly_one_probe_declaration_the_empty_table_probe() -> None:
    """Flips if a second ``probe`` declaration appears anywhere in the sources, or the empty-table probe's moves or
    goes: each new probe is a new ruling of Pace's, added here by name."""
    assert _probes() == [_THE_PROBE]
