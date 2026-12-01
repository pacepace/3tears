"""how a scanned source file reads as a module: its dotted name, its import bindings, its string constants.

Two domains resolve a name across the scanned trees without running anything: ``audit_details``
(an audit call's ``event_type``) and ``audit_row_deletes`` (the functions an erasure path reaches,
and the table a delete names). Both read a file the same way, so the reading lives here once, and a
fix to it reaches both.

- :func:`module_name`: the dotted module a file under a source root is imported as.
- :func:`import_entries` and :func:`import_bindings`: an import statement as raw entries (cacheable,
  before the importing module's name is known), then the entries as local name -> ``(module,
  member)``, a relative import made absolute against the importer and one that climbs past the
  source root dropped.
- :func:`module_string_constants`: the module-level ``NAME = "literal"`` bindings. A reader that
  must know a name's one value takes only names bound exactly once; a gate that errs toward
  catching every spelling passes ``every_binding=True`` and takes each value any binding holds.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import Path

__all__ = [
    "import_bindings",
    "import_entries",
    "module_name",
    "module_string_constants",
]


def module_name(path: Path, root: Path) -> tuple[str, bool]:
    """the dotted module name a file has under its source root.

    :param path: the ``.py`` file
    :ptype path: Path
    :param root: the source root it sits under
    :ptype root: Path
    :return: ``(dotted name, is_package)``; a package ``__init__`` is named as its package
    :rtype: tuple[str, bool]
    """
    parts = list(path.relative_to(root).with_suffix("").parts)
    is_package = parts[-1] == "__init__"
    if is_package:
        parts = parts[:-1]
    return ".".join(parts), is_package


def import_entries(statement: ast.Import | ast.ImportFrom) -> list[tuple[str, int, str, str | None]]:
    """one import statement as ``(local name, relative level, module, member)`` entries.

    ``import a.b`` binds ``a`` to module ``a``; ``import a.b as x`` binds ``x`` to ``a.b``; ``from m
    import n [as x]`` binds ``n`` (or ``x``) to member ``n`` of ``m`` at the statement's level. The
    module of ``from . import n`` is ``""``. ``member`` is ``None`` for a module import.

    :param statement: the import
    :ptype statement: ast.Import | ast.ImportFrom
    :return: the entries, in the statement's order
    :rtype: list[tuple[str, int, str, str | None]]
    """
    entries: list[tuple[str, int, str, str | None]] = []
    if isinstance(statement, ast.Import):
        for alias in statement.names:
            if alias.asname is not None:
                entries.append((alias.asname, 0, alias.name, None))
            else:
                first = alias.name.split(".")[0]
                entries.append((first, 0, first, None))
    else:
        for alias in statement.names:
            entries.append((alias.asname or alias.name, statement.level, statement.module or "", alias.name))
    return entries


def _absolute(level: int, module: str, *, importer: str, is_package: bool) -> str | None:
    """the absolute module an import at ``level`` names from ``importer``.

    :param level: the relative level, ``0`` for an absolute import
    :ptype level: int
    :param module: the module as written (``""`` for ``from . import n``)
    :ptype module: str
    :param importer: the importing module's dotted name
    :ptype importer: str
    :param is_package: whether the importing module is a package ``__init__``
    :ptype is_package: bool
    :return: the absolute module name, or ``None`` when the relative import climbs past the root
    :rtype: str | None
    """
    if level == 0:
        return module
    parts = importer.split(".") if importer else []
    base = parts if is_package else parts[:-1]
    climb = level - 1
    if climb > len(base):
        return None
    anchor = base[: len(base) - climb]
    return ".".join([*anchor, module] if module else anchor)


def import_bindings(
    entries: Iterable[tuple[str, int, str, str | None]], *, importer: str, is_package: bool
) -> dict[str, tuple[str, str | None]]:
    """each local name the entries bind, to ``(absolute module, member)``; a later binding of a name wins.

    which statements the entries come from is the caller's choice (module-level only, or every
    import in the file). An entry whose relative import climbs past the source root binds nothing.

    :param entries: the entries, as :func:`import_entries` makes them
    :ptype entries: Iterable[tuple[str, int, str, str | None]]
    :param importer: the importing module's dotted name, the base of a relative import
    :ptype importer: str
    :param is_package: whether the importing module is a package ``__init__``
    :ptype is_package: bool
    :return: local name -> ``(module, member)``; ``member`` is ``None`` for a module import
    :rtype: dict[str, tuple[str, str | None]]
    """
    bound: dict[str, tuple[str, str | None]] = {}
    for local, level, module, member in entries:
        source = _absolute(level, module, importer=importer, is_package=is_package)
        if source is not None:
            bound[local] = (source, member)
    return bound


def module_string_constants(tree: ast.Module, *, every_binding: bool = False) -> tuple[tuple[str, str], ...]:
    """the module-level ``NAME = "literal"`` (or ``NAME: T = "literal"``) bindings, in source order.

    by default only a name bound exactly once at module level, and never rebound by ``global``, is
    kept: a reader that resolves a name to its one value cannot use a name bound twice (a
    conditional or ``try`` binding counts). With ``every_binding`` each literal binding is kept,
    a name bound to two literals appearing twice: a gate that must see every spelling a name can
    take reads them all.

    :param tree: the parsed module
    :ptype tree: ast.Module
    :param every_binding: keep every literal binding rather than only singly bound names
    :ptype every_binding: bool
    :return: ``(name, value)`` pairs
    :rtype: tuple[tuple[str, str], ...]
    """
    bindings: dict[str, int] = {}
    literals: list[tuple[str, str]] = []
    for statement in tree.body:
        for name in _bound_names(statement):
            bindings[name] = bindings.get(name, 0) + 1
        target, value = _single_assignment(statement)
        if target is not None and isinstance(value, ast.Constant) and isinstance(value.value, str):
            literals.append((target, value.value))
    if every_binding:
        return tuple(literals)
    rebound_globally = {name for node in ast.walk(tree) if isinstance(node, ast.Global) for name in node.names}
    return tuple((name, value) for name, value in literals if bindings.get(name) == 1 and name not in rebound_globally)


def _single_assignment(statement: ast.stmt) -> tuple[str | None, ast.expr | None]:
    """the name and value of ``NAME = value`` / ``NAME: T = value``, else nothing.

    :param statement: a module-level statement
    :ptype statement: ast.stmt
    :return: ``(name, value)`` or ``(None, None)``
    :rtype: tuple[str | None, ast.expr | None]
    """
    result: tuple[str | None, ast.expr | None] = (None, None)
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name):
        result = (statement.targets[0].id, statement.value)
    elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
        result = (statement.target.id, statement.value)
    return result


def _bound_names(statement: ast.stmt) -> Iterable[str]:
    """every name one module-level statement binds, at any depth of that statement.

    a conditional or ``try`` binding counts: a name bound on two paths is bound twice.

    :param statement: a module-level statement
    :ptype statement: ast.stmt
    :return: the bound names, with repeats
    :rtype: Iterable[str]
    """
    names: list[str] = []
    for node in ast.walk(statement):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.append(node.id)
        elif isinstance(node, ast.alias):
            names.append((node.asname or node.name).split(".")[0])
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and node is statement:
            names.append(node.name)
    if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        # a function body's own assignments are its locals, not module bindings.
        names = [statement.name]
    return names
