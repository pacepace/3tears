"""Enforcement -- a collection's scoped L2 key is reached through ``BaseCollection._l2_access_key`` only.

Every read and write of a collection's scoped L2 key builds the key in ONE place, ``_l2_access_key``, so whatever
must hold before an L2 access of a key is added there once and every caller has it by construction, never a copy at
each site (the owner's DRY ruling, 2026-12-20).

This walker holds that: outside the sites listed below, no source module refers to ``.l2_key`` at all, so a new L2
read or write has to take its key from ``_l2_access_key`` (``self._l2_access_key(entity_id)``). The list is
closed and each entry says why it may build the key itself; do NOT widen it to fit new code.

AST-only, no dynamic execution.
"""

from __future__ import annotations

import ast
from pathlib import Path

__all__: list[str] = []

# this file lives at packages/core/tests/enforcement/, four levels under the repo root.
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent.parent

_SRC_GLOBS = ("packages/*/src", "packages/*/*/src")

_ATTRIBUTE = "l2_key"

#: (module path under the repo root, enclosing top-level method or function) -> why it may build the key itself.
#: ``"*"`` covers the whole module.
_ALLOWED: dict[tuple[str, str], str] = {
    ("packages/core/src/threetears/core/collections/base.py", "_l2_access_key"): "the choke point itself",
    ("packages/core/src/threetears/core/collections/base.py", "delete_l2_entry"): (
        "the eviction itself: the one L2 access that builds its own key"
    ),
    ("packages/core/src/threetears/core/collections/base.py", "l2_first_support"): (
        "hands the key builder to the L2-first support, for L2-first tables only, whose keys are the record and are "
        "never evicted"
    ),
    ("packages/core/src/threetears/core/collections/versioned_answers.py", "forget"): (
        "names keys already deleted through l2_cas_mutate for the hub's purger; no KV access here"
    ),
    ("packages/core/src/threetears/core/collections/versioned_answers.py", "_confirm"): (
        "names keys for the hub's purger; no KV access here"
    ),
    ("packages/core/src/threetears/core/collections/versioned_answers.py", "_clear_shard"): (
        "names keys already deleted through l2_cas_mutate for the hub's purger; no KV access here"
    ),
    ("packages/core/src/threetears/core/collections/versioned_answers.py", "_clear_answer"): (
        "names keys already deleted through l2_cas_mutate for the hub's purger; no KV access here"
    ),
    ("packages/langgraph/src/threetears/langgraph/checkpoint.py", "*"): (
        "the checkpointer's own l2_key (a thread's key, not a collection's): no row message evicts it"
    ),
}


def _uses(tree: ast.Module) -> list[tuple[str, int]]:
    """every reference to ``.l2_key`` in a module, with its enclosing top-level method or function.

    :param tree: the parsed module
    :ptype tree: ast.Module
    :return: (enclosing name, line) for each reference; ``"<module>"`` outside any function
    :rtype: list[tuple[str, int]]
    """
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, owner: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Attribute) and child.attr == _ATTRIBUTE:
                found.append((owner, child.lineno))
            # the outermost function names the site: a module function, or a method of a class
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and owner == "<module>":
                visit(child, child.name)
            else:
                visit(child, owner)

    visit(tree, "<module>")
    return found


def _breaches(path: str, source: str) -> list[str]:
    """the references to ``.l2_key`` in one module that the list does not allow.

    :param path: the module's path under the repo root
    :ptype path: str
    :param source: its source
    :ptype source: str
    :return: one ``path:line (owner)`` a breach
    :rtype: list[str]
    """
    if (path, "*") in _ALLOWED:
        return []
    return [
        f"{path}:{line} ({owner})"
        for owner, line in _uses(ast.parse(source, filename=path))
        if (path, owner) not in _ALLOWED
    ]


def _modules() -> list[Path]:
    """every source module of every package.

    :return: the modules
    :rtype: list[Path]
    """
    return sorted(path for pattern in _SRC_GLOBS for root in _REPO_ROOT.glob(pattern) for path in root.rglob("*.py"))


def test_a_scoped_l2_key_is_reached_only_through_l2_access_key() -> None:
    """flips if any module builds a collection's scoped L2 key with ``l2_key`` outside the closed list.

    The fix is ``self._l2_access_key(entity_id)``.
    """
    modules = _modules()
    assert len(modules) > 100, "the walker found too few modules to be walking the tree"
    breaches = [
        breach
        for module in modules
        for breach in _breaches(module.relative_to(_REPO_ROOT).as_posix(), module.read_text(encoding="utf-8"))
    ]
    assert breaches == [], "build the key with self._l2_access_key(...), not l2_key:\n" + "\n".join(breaches)


def test_every_allowed_site_still_exists() -> None:
    """a listed site whose reference is gone is dropped from the list, so the list never allows more than is used."""
    used: set[tuple[str, str]] = set()
    for module in _modules():
        path = module.relative_to(_REPO_ROOT).as_posix()
        if (path, "*") in _ALLOWED:
            used.add((path, "*"))
            continue
        used |= {(path, owner) for owner, _ in _uses(ast.parse(module.read_text(encoding="utf-8"), filename=path))}
    assert set(_ALLOWED) - used == set()


def test_the_walker_catches_a_read_that_builds_the_key_itself() -> None:
    """the walker's own check: a pull-through that reads ``kv.get(key=self.l2_key(...))`` is a breach."""
    source = (
        "class C:\n"
        "    async def _pull(self, kv, entity_id):\n"
        "        return await kv.get(key=self.l2_key(entity_id))\n"
        "    async def _ok(self, kv, entity_id):\n"
        "        return await kv.get(key=self._l2_access_key(entity_id))\n"
    )
    assert _breaches("packages/x/src/m.py", source) == ["packages/x/src/m.py:3 (_pull)"]
