"""enforcement: every PostgreSQL pool in a package's ``src`` is built by the platform helper, so its wait is bounded.

asyncpg's ``Pool.acquire(timeout=None)`` waits on the pool's queue with no limit, and every implicit acquire
(``pool.fetch`` / ``execute`` / ``copy_*`` ...) takes that route: with every connection held, a request hung with no
error, log line or metric. :class:`threetears.core.utils.pg_pool_acquire.BoundedAcquirePool` bounds that wait, logs
and counts it, and :func:`threetears.core.utils.pg_pool_kwargs.create_pool_with_startup_timeout` is the one place that
builds one (owner ruling 2026-12-03). A pool built any other way is a pool whose wait is unbounded again, so this
refuses, in every package's ``src``:

- a call to ``asyncpg.create_pool`` (it builds a plain ``asyncpg.Pool``), however it is imported or aliased;
- a construction of ``asyncpg.Pool`` itself (``asyncpg.Pool(...)``, ``asyncpg.pool.Pool(...)``);
- a construction of ``BoundedAcquirePool`` outside the helper's module (a second place deciding its arguments);
- a subclass of ``asyncpg.Pool`` outside ``pg_pool_acquire.py`` (a second pool class with its own wait).

A mention in a docstring or comment is text, not code, and the AST never sees it. A reference that is not a call
(``inspect.signature(asyncpg.create_pool)``, which the helper reads asyncpg's own defaults from) is not a pool.

Static parsing only -- no imports executed -- consistent with the rest of ``tests/enforcement``.
"""

from __future__ import annotations

import ast
from pathlib import Path

from threetears.enforcement.common import find_local_src_roots, parse_python_path

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: the helper's module: the one place a ``BoundedAcquirePool`` is built. Repo-relative posix.
_HELPER = "packages/core/src/threetears/core/utils/pg_pool_kwargs.py"
#: the bounded pool's module: the one subclass of ``asyncpg.Pool``. Repo-relative posix.
_POOL_CLASS_MODULE = "packages/core/src/threetears/core/utils/pg_pool_acquire.py"

#: what builds a plain asyncpg pool, by the dotted name it resolves to
_PLAIN_POOL_BUILDERS = frozenset(
    {"asyncpg.create_pool", "asyncpg.pool.create_pool", "asyncpg.Pool", "asyncpg.pool.Pool"}
)
#: asyncpg's pool class, by the dotted names it resolves to
_ASYNCPG_POOL = frozenset({"asyncpg.Pool", "asyncpg.pool.Pool"})
#: the bounded pool class, by the dotted names it is importable as
_BOUNDED_POOL = frozenset(
    {"threetears.core.utils.pg_pool_acquire.BoundedAcquirePool", "threetears.core.utils.BoundedAcquirePool"}
)


def _imported_names(tree: ast.Module) -> dict[str, str]:
    """every name a module binds by import, mapped to the dotted name it stands for.

    ``import asyncpg`` binds ``asyncpg``; ``import asyncpg.pool`` binds ``asyncpg`` too; ``import asyncpg as pg``
    binds ``pg`` -> ``asyncpg``; ``from asyncpg.pool import Pool as P`` binds ``P`` -> ``asyncpg.pool.Pool``.

    :param tree: the parsed module
    :ptype tree: ast.Module
    :return: local name -> dotted name
    :rtype: dict[str, str]
    """
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname is not None:
                    names[alias.asname] = alias.name
                else:
                    root = alias.name.split(".")[0]
                    names[root] = root
        elif isinstance(node, ast.ImportFrom) and node.module is not None and node.level == 0:
            for alias in node.names:
                names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return names


def _dotted(node: ast.expr, imported: dict[str, str]) -> str | None:
    """the dotted name an expression resolves to through the module's imports, or None when it is not a name chain.

    :param node: a call's function, or a class base
    :ptype node: ast.expr
    :param imported: the module's imported names (:func:`_imported_names`)
    :ptype imported: dict[str, str]
    :return: the dotted name, or None
    :rtype: str | None
    """
    parts: list[str] = []
    current: ast.expr = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    result: str | None = None
    if isinstance(current, ast.Name):
        head = imported.get(current.id, current.id)
        result = ".".join([head, *reversed(parts)])
    return result


def pool_construction_findings(tree: ast.Module, relative: str) -> list[str]:
    """every pool construction in one module that does not go through the helper.

    :param tree: the parsed module
    :ptype tree: ast.Module
    :param relative: the module's repo-relative posix path
    :ptype relative: str
    :return: one finding per offending call or class, ``path:line: what``
    :rtype: list[str]
    """
    imported = _imported_names(tree)
    findings: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _dotted(node.func, imported)
            if name in _PLAIN_POOL_BUILDERS:
                findings.append(f"{relative}:{node.lineno}: calls {name} (an unbounded asyncpg pool)")
            elif name in _BOUNDED_POOL and relative != _HELPER:
                findings.append(f"{relative}:{node.lineno}: builds BoundedAcquirePool outside the helper")
        elif isinstance(node, ast.ClassDef) and relative != _POOL_CLASS_MODULE:
            for base in node.bases:
                if _dotted(base, imported) in _ASYNCPG_POOL:
                    findings.append(f"{relative}:{node.lineno}: class {node.name} subclasses asyncpg's Pool")
    return findings


def _source_files() -> list[Path]:
    """every shipped python file across the workspace's ``src`` trees.

    :return: python files under each package's ``src``
    :rtype: list[Path]
    """
    found: list[Path] = []
    for root in find_local_src_roots(_REPO_ROOT):
        found.extend(sorted(path for path in root.rglob("*.py") if "__pycache__" not in path.parts))
    return found


def _findings_in(source: str, relative: str = "packages/x/src/threetears/x/mod.py") -> list[str]:
    """the walker's findings over ``source``, as if it lived at ``relative``.

    :param source: module source
    :ptype source: str
    :param relative: where it lives
    :ptype relative: str
    :return: the findings
    :rtype: list[str]
    """
    return pool_construction_findings(ast.parse(source), relative)


def test_the_source_trees_were_discovered() -> None:
    """a silent zero would pass the gate below; the helper and the pool class must be among what is read."""
    relatives = {path.relative_to(_REPO_ROOT).as_posix() for path in _source_files()}
    assert len(relatives) > 100
    assert {_HELPER, _POOL_CLASS_MODULE} <= relatives


def test_every_pool_is_built_by_the_helper() -> None:
    """no package builds a PostgreSQL pool except through ``create_pool_with_startup_timeout``."""
    findings: list[str] = []
    for path in _source_files():
        findings.extend(pool_construction_findings(parse_python_path(path), path.relative_to(_REPO_ROOT).as_posix()))
    assert not findings, (
        "these build a PostgreSQL pool outside the platform helper:\n  "
        + "\n  ".join(findings)
        + "\n\nStart the pool with threetears.core.utils.pg_pool_kwargs.create_pool_with_startup_timeout: its pool "
        "bounds the wait for a connection (asyncpg's own waits for ever, and a full pool then hangs a request with no "
        "error, log line or metric), names it when it runs out, and counts it. A pool that must wait without limit "
        "passes acquire_timeout=None there, with a comment saying why."
    )


class TestTheWalker:
    """the gate's own walker, over sources written to be caught and to be let through."""

    def test_a_create_pool_call_is_caught_however_it_is_imported(self) -> None:
        assert len(_findings_in("import asyncpg\nasync def f():\n    await asyncpg.create_pool('d')\n")) == 1
        assert len(_findings_in("import asyncpg as pg\npg.create_pool('d')\n")) == 1
        assert len(_findings_in("from asyncpg import create_pool as cp\ncp('d')\n")) == 1
        assert len(_findings_in("import asyncpg.pool\nasyncpg.pool.create_pool('d')\n")) == 1
        assert len(_findings_in("from asyncpg import pool\npool.create_pool('d')\n")) == 1

    def test_a_plain_pool_construction_is_caught(self) -> None:
        assert len(_findings_in("import asyncpg\nasyncpg.Pool('d', min_size=1)\n")) == 1
        assert len(_findings_in("from asyncpg.pool import Pool\nPool('d')\n")) == 1

    def test_a_subclass_of_asyncpgs_pool_is_caught_outside_the_pool_class_module(self) -> None:
        source = "import asyncpg\nclass Mine(asyncpg.Pool):\n    pass\n"
        assert len(_findings_in(source)) == 1
        assert _findings_in(source, _POOL_CLASS_MODULE) == []

    def test_the_bounded_pool_is_built_only_by_the_helper(self) -> None:
        source = (
            "from threetears.core.utils.pg_pool_acquire import BoundedAcquirePool\nBoundedAcquirePool(pool_name='x')\n"
        )
        assert len(_findings_in(source)) == 1
        assert _findings_in(source, _HELPER) == []
        assert len(_findings_in("from threetears.core import utils\nutils.BoundedAcquirePool(pool_name='x')\n")) == 1

    def test_text_and_references_that_build_nothing_are_let_through(self) -> None:
        source = (
            '"""usage::\n\n    pool = await asyncpg.create_pool(dsn)\n"""\n'
            "import inspect\nimport asyncpg\n"
            "# asyncpg.create_pool(dsn) in a comment\n"
            "DEFAULTS = inspect.signature(asyncpg.create_pool)\n"
            "def typed(pool: asyncpg.Pool) -> bool:\n    return isinstance(pool, asyncpg.Pool)\n"
            "class Other:\n    def create_pool(self): ...\n"
            "Other().create_pool()\n"
        )
        assert _findings_in(source) == []
