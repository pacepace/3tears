"""a data path's fallback from its fast form to a slow one must be counted, never only marked.

the hub's COPY encoder fell back from Arrow to per-value Python on every write for weeks: its ``except``
carried ``# NOSILENT: <reason>``, which satisfies :func:`~threetears.enforcement.no_silent_swallow.find_silent_swallows`,
and nothing counted it. an audit (2026-11-28) found ten more like it. so, in a data-path module (the repo
names the set, :attr:`~threetears.enforcement.no_silent_swallow.NoSilentSwallowConfig.data_path_modules`), a
branch that takes a slow path calls :func:`threetears.observe.slow_path` in that branch, and a marker alone is
refused there:

- an ``except`` handler whose body calls a slow-path function (``to_pylist``, ``as_py``, ``save_rows``,
  ``copy_records_to_table``, ``json.dumps``, ...: :attr:`NoSilentSwallowConfig.slow_calls`), or whose comments
  (the line above the ``except`` through its first statement, a ``# NOSILENT:`` reason included) say it falls
  back (value by value, as JSON, row by row, ...: :data:`_SLOW_FALLBACK_WORDS`);
- an ``if`` testing a fast path's ``None`` / ``False`` answer (``x is None``, ``not x``, ``x is False``, or an
  ``or`` / ``and`` of them) whose body calls a slow-path function.

a path slow by design is listed in
:attr:`NoSilentSwallowConfig.slow_by_design` as ``path:qualname`` with its reason; an entry that no longer
matches a finding is itself reported, so the list only holds what is still true.
"""

from __future__ import annotations

import ast
import fnmatch
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from threetears.enforcement.common import Violation, iter_python_files, parse_python_file
from threetears.enforcement.underscore_access.ledger import MODULE_SCOPE, enclosing_scopes

__all__ = ["find_uncounted_slow_paths"]

_CATEGORY: Final = "no_silent_swallow.slow_path"
_STALE_CATEGORY: Final = "no_silent_swallow.slow_path_allowlist"

#: words a handler's comment uses to say it falls back to a slower path
_SLOW_FALLBACK_WORDS: Final = re.compile(
    r"value by value|row by row|one by one|one at a time|as json|json text|as its json|in python|"
    r"python values|per value|per row|whole read|read whole|slow",
    re.IGNORECASE,
)


def _called_names(node: ast.AST) -> Iterator[str]:
    """every name called anywhere under ``node`` (``f(...)``, ``x.f(...)``), and every function handed as the first
    argument of a call (``asyncio.to_thread(f, ...)``), not descending into nested functions or classes.

    :param node: the subtree
    :ptype node: ast.AST
    :return: the names
    :rtype: Iterator[str]
    """
    stack = [node]
    while stack:
        current = stack.pop()
        if current is not node and isinstance(current, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        if isinstance(current, ast.Call):
            for target in (current.func, *current.args[:1]):
                if isinstance(target, ast.Name):
                    yield target.id
                elif isinstance(target, ast.Attribute):
                    yield target.attr
        stack.extend(ast.iter_child_nodes(current))


def _calls_any(body: list[ast.stmt], names: frozenset[str]) -> bool:
    """whether any statement of ``body`` calls one of ``names``.

    :param body: the statements
    :ptype body: list[ast.stmt]
    :param names: the names
    :ptype names: frozenset[str]
    :return: whether one is called
    :rtype: bool
    """
    return any(name in names for stmt in body for name in _called_names(stmt))


def _is_none_check(test: ast.expr) -> bool:
    """whether ``test`` checks a fast path's ``None`` or ``False`` answer: ``x is None``, ``x is False``, ``x == None``,
    ``not x``, or an ``or`` / ``and`` with one of those in it.

    :param test: an ``if`` test
    :ptype test: ast.expr
    :return: whether it is such a check
    :rtype: bool
    """
    if isinstance(test, ast.BoolOp):
        return any(_is_none_check(value) for value in test.values)
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return True
    if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Is | ast.Eq):
        right = test.comparators[0]
        return isinstance(right, ast.Constant) and right.value in (None, False)
    return False


def _comments_say_slow(source_lines: list[str], first: int, last: int) -> bool:
    """whether a comment on lines ``first`` to ``last`` (1-based, inclusive) says the code falls back to a slower path.

    :param source_lines: the file's lines
    :ptype source_lines: list[str]
    :param first: the first line
    :ptype first: int
    :param last: the last line
    :ptype last: int
    :return: whether one does
    :rtype: bool
    """
    for line in source_lines[max(0, first - 1) : last]:
        at = line.find("#")
        if at >= 0 and _SLOW_FALLBACK_WORDS.search(line[at:]):
            return True
    return False


def _module_findings(
    path: Path, tree: ast.Module, source_lines: list[str], slow_calls: frozenset[str], counters: frozenset[str]
) -> Iterator[tuple[int, str, str]]:
    """each uncounted slow path in one module: its line, its symbol and why it is one.

    :param path: the module
    :ptype path: Path
    :param tree: its syntax tree
    :ptype tree: ast.Module
    :param source_lines: its lines
    :ptype source_lines: list[str]
    :param slow_calls: the slow-path functions
    :ptype slow_calls: frozenset[str]
    :param counters: the functions that count one
    :ptype counters: frozenset[str]
    :return: the findings
    :rtype: Iterator[tuple[int, str, str]]
    """
    del path
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            if _calls_any(node.body, counters):
                continue
            body_line = node.body[0].lineno if node.body else node.lineno
            if _calls_any(node.body, slow_calls):
                yield node.lineno, "except", "the handler runs a slow path"
            elif _comments_say_slow(source_lines, node.lineno - 1, body_line):
                yield node.lineno, "except", "the handler's comment says it falls back to a slow path"
        elif isinstance(node, ast.If) and _is_none_check(node.test):
            if _calls_any(node.body, slow_calls) and not _calls_any(node.body, counters):
                yield node.lineno, "if", "the fast path's None/False branch runs a slow path"


def _in_scope(path: Path, repo_root: Path, data_path_modules: tuple[str, ...]) -> bool:
    """whether ``path`` is a data-path module: its repo-relative path matches one of the globs.

    :param path: the module
    :ptype path: Path
    :param repo_root: the repo root
    :ptype repo_root: Path
    :param data_path_modules: repo-relative globs (``*`` crosses directories)
    :ptype data_path_modules: tuple[str, ...]
    :return: whether it is
    :rtype: bool
    """
    try:
        relative = path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return False
    return any(fnmatch.fnmatchcase(relative, pattern) for pattern in data_path_modules)


def find_uncounted_slow_paths(
    src_roots: tuple[Path, ...],
    repo_root: Path,
    data_path_modules: tuple[str, ...],
    slow_calls: frozenset[str],
    counters: frozenset[str],
    slow_by_design: tuple[tuple[str, str], ...],
) -> list[Violation]:
    """every slow path in a data-path module that does not count itself, and every stale allowlist entry.

    :param src_roots: the src roots to scan
    :ptype src_roots: tuple[Path, ...]
    :param repo_root: the repo root the globs and allowlist paths are relative to
    :ptype repo_root: Path
    :param data_path_modules: repo-relative globs naming the data-path modules
    :ptype data_path_modules: tuple[str, ...]
    :param slow_calls: the slow-path functions
    :ptype slow_calls: frozenset[str]
    :param counters: the functions that count a slow path (``slow_path``)
    :ptype counters: frozenset[str]
    :param slow_by_design: ``("path:qualname", reason)`` for each path slow by design
    :ptype slow_by_design: tuple[tuple[str, str], ...]
    :return: the violations
    :rtype: list[Violation]
    """
    allowed = {key: reason for key, reason in slow_by_design}
    used: set[str] = set()
    violations: list[Violation] = []
    for key, reason in slow_by_design:
        if not reason.strip():
            violations.append(Violation(_STALE_CATEGORY, repo_root, 0, key, f"{key} gives no reason it is slow"))
    if not data_path_modules:
        return violations
    for root in src_roots:
        for path in iter_python_files(root):
            if not _in_scope(path, repo_root, data_path_modules):
                continue
            tree = parse_python_file(path)
            if tree is None:
                continue
            source_lines = path.read_text(encoding="utf-8").splitlines()
            findings = list(_module_findings(path, tree, source_lines, slow_calls, counters))
            if not findings:
                continue
            scopes = enclosing_scopes(path)
            relative = path.resolve().relative_to(repo_root.resolve()).as_posix()
            for line, symbol, why in findings:
                key = f"{relative}:{scopes.get(line, MODULE_SCOPE)}"
                if key in allowed:
                    used.add(key)
                    continue
                violations.append(
                    Violation(
                        category=_CATEGORY,
                        file=path,
                        line=line,
                        symbol=symbol,
                        reason=(
                            f"{why} without counting it; call threetears.observe.slow_path(site, rows, why) in that "
                            "branch (a NOSILENT marker is not enough in a data-path module), or list it in "
                            f"slow_by_design as {key!r} with the reason it is slow by design"
                        ),
                    )
                )
    for key in allowed.keys() - used:
        violations.append(Violation(_STALE_CATEGORY, repo_root, 0, key, f"{key} has no uncounted slow path; remove it"))
    return violations
