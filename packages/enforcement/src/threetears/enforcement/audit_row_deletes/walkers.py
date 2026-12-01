"""AST walkers for audit-row-delete enforcement.

**What is a delete of audit rows.** Either a SQL text -- a string literal, an f-string, or a ``+`` or
``%`` concatenation of them -- holding ``DELETE FROM <table>`` or ``TRUNCATE [TABLE] [ONLY] <table>[, ...]``,
or a call to a keyed delete helper (:data:`~threetears.enforcement.audit_row_deletes.config.DEFAULT_DELETE_HELPERS`)
with an argument naming the table. A table may be schema-qualified and quoted, and may be spelled
through a name: a ``{NAME}`` in an f-string, a ``+ NAME``, or a bare ``NAME`` argument, resolved
against every module-level string constant of that name in the scanned trees. A docstring or a
bare string statement is not SQL, and is not read. A ``%`` text takes its operand, or each element
of a tuple operand in order, in place of its ``%s`` placeholders.

**Rule one: the only delete is the allowed one.** A delete of audit rows anywhere in the scanned
trees fails unless the function holding it is one of the config's ``allowed_deleters``, and the
failure names the file, line and function. This is stricter than "no erasure path deletes": a
delete off every erasure path is still a second delete the norm does not allow.

**Rule two: no erasure path runs the prune.** The erasure paths are every function (and the
module-level code) of the config's ``erasure_modules``, its ``erasure_functions``, every function
that refers to one of them, transitively up through its callers, and every function any of those
refers to, transitively down. The walk goes down from a caller of erasure (a host's erasure flow
that runs the prune through a helper of its own is caught at the helper) but never up again from
what it reaches down: a scheduler that calls the same helper, and never erasure, is not an erasure
path. A reference is resolved through the module's imports, not matched by name:
``f``, ``module.f`` or ``package.module.f`` for a module-level function, ``Class.method`` through
an imported class, and ``self.method`` / ``cls.method`` within the class, re-exports from a
package ``__init__`` followed. One of them that refers to a ``prune_names`` name -- a call, a
callback passed on, an import -- fails, and that check is by name, so an alias of the prune does
not hide it.

**What it cannot see.** A table name computed at run time (a call, a parameter, a constant built
from parts); a delete through an ORM or a collection (no collection serves an audit table); and,
on the erasure paths, a function reached only through an object it was handed (``obj.helper()``,
a callback parameter), or through a module of another repository. A text whose placeholders name
constants with many values is read in at most :data:`_MAX_SPELLINGS` (64) spellings, the values in
sorted order, with no signal when the cap cuts: a text with two placeholders that each name a widely
shared constant name could leave an audit table's spelling unread.
"""

from __future__ import annotations

import ast
import itertools
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from threetears.enforcement.common import (
    Violation,
    dotted,
    import_bindings,
    import_entries,
    iter_python_files,
    module_name,
    module_string_constants,
    relative_posix_path,
)
from threetears.enforcement.common.scan_cache import file_facts

from threetears.enforcement.audit_row_deletes.config import AuditRowDeletesConfig, is_delete_shaped

__all__ = ["AuditRowDelete", "AuditRowDeleteScan", "collect_audit_row_deletes", "find_audit_row_delete_violations"]

#: the owner of code outside every function and method
_MODULE = "<module>"

#: how many spellings of one text the walker tries when its placeholders name several constants
_MAX_SPELLINGS = 64

_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_DELETE = re.compile(r"\bdelete\s+from\s+(?:only\s+)?([\w\".{}]+)", re.IGNORECASE)
_TRUNCATE = re.compile(r"\btruncate\s+(?:table\s+)?(?:only\s+)?([\w\".{}]+(?:\s*,\s*[\w\".{}]+)*)", re.IGNORECASE)


@dataclass(frozen=True)
class _Text:
    """one SQL-shaped text in a function, its names kept as ``{NAME}`` placeholders."""

    line: int
    text: str


@dataclass(frozen=True)
class _HelperCall:
    """one call to a keyed delete helper, each argument rendered as a text (a bare name as ``{NAME}``)."""

    line: int
    helper: str
    arguments: tuple[str, ...]


@dataclass(frozen=True)
class _Function:
    """what one function (or a module's top-level code) holds that the rules read."""

    qualname: str
    line: int
    references: frozenset[str]
    dotted_references: frozenset[str]
    texts: tuple[_Text, ...]
    helper_calls: tuple[_HelperCall, ...]


@dataclass
class _Owner:
    """what the collector has gathered so far for one function."""

    line: int
    references: set[str] = field(default_factory=set)
    dotted_references: set[str] = field(default_factory=set)
    texts: list[_Text] = field(default_factory=list)
    helper_calls: list[_HelperCall] = field(default_factory=list)


@dataclass(frozen=True)
class _FileFacts:
    """one file's functions, module-level string constants and imports.

    each import is ``(local name, relative level, module, imported name or None for a module import)``.
    """

    functions: tuple[_Function, ...]
    constants: tuple[tuple[str, str], ...]
    imports: tuple[tuple[str, int, str, str | None], ...]


@dataclass(frozen=True)
class AuditRowDelete:
    """one delete of audit rows the walker found.

    :ivar path: repo-relative posix path of the file
    :ivar line: 1-based line of the delete
    :ivar owner: the qualname of the function holding it (``<module>`` for top-level code)
    :ivar table: the audit table it deletes from
    :ivar how: the SQL verb or the helper that deletes
    """

    path: str
    line: int
    owner: str
    table: str
    how: str

    @property
    def site(self) -> str:
        """``<path>:<owner>``, the spelling ``allowed_deleters`` uses.

        :return: the site
        :rtype: str
        """
        return f"{self.path}:{self.owner}"


@dataclass(frozen=True)
class AuditRowDeleteScan:
    """what the walker found: every delete of audit rows, and every function it holds an erasure path.

    :ivar deletes: the deletes, in file then line order
    :ivar erasure_paths: each erasure-path function as ``<path>:<qualname>``
    """

    deletes: tuple[AuditRowDelete, ...]
    erasure_paths: frozenset[str]


class _Collector(ast.NodeVisitor):
    """walks one module, attributing what it finds to the innermost enclosing function."""

    def __init__(self) -> None:
        self._scope: list[str] = []
        self._owner_stack: list[str] = [_MODULE]
        self._owners: dict[str, _Owner] = {_MODULE: _Owner(1)}
        self.imports: list[tuple[str, int, str, str | None]] = []

    def facts(self) -> tuple[_Function, ...]:
        """the functions found, in the order first seen.

        :return: the functions
        :rtype: tuple[_Function, ...]
        """
        return tuple(
            _Function(
                qualname=name,
                line=owner.line,
                references=frozenset(owner.references),
                dotted_references=frozenset(owner.dotted_references),
                texts=tuple(owner.texts),
                helper_calls=tuple(owner.helper_calls),
            )
            for name, owner in self._owners.items()
        )

    def _owner(self) -> _Owner:
        return self._owners[self._owner_stack[-1]]

    def _enter_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for expression in (*node.decorator_list, *node.args.defaults, *node.args.kw_defaults):
            if expression is not None:
                self.visit(expression)
        qualname = ".".join([*self._scope, node.name])
        self._owners.setdefault(qualname, _Owner(node.lineno))
        self._scope.append(node.name)
        self._owner_stack.append(qualname)
        self._visit_body(node.body)
        self._owner_stack.pop()
        self._scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802 -- ast.NodeVisitor's naming
        """a function: its own owner, named under the enclosing classes and functions."""
        self._enter_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:  # noqa: N802 -- ast.NodeVisitor's naming
        """an async function: its own owner, as a function is."""
        self._enter_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:  # noqa: N802 -- ast.NodeVisitor's naming
        """a class: its methods are owners named under it; its other statements stay with the enclosing owner."""
        for expression in (*node.decorator_list, *node.bases, *(keyword.value for keyword in node.keywords)):
            self.visit(expression)
        self._scope.append(node.name)
        self._visit_body(node.body)
        self._scope.pop()

    def visit_Module(self, node: ast.Module) -> None:  # noqa: N802 -- ast.NodeVisitor's naming
        """the module: its top-level code is the ``<module>`` owner."""
        self._visit_body(node.body)

    def _visit_body(self, body: list[ast.stmt]) -> None:
        for statement in body:
            is_text_statement = (
                isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Constant)
                and isinstance(statement.value.value, str)
            )
            if not is_text_statement:
                self.visit(statement)

    def visit_Name(self, node: ast.Name) -> None:  # noqa: N802 -- ast.NodeVisitor's naming
        """a name read or written: a reference."""
        self._owner().references.add(node.id)
        self._owner().dotted_references.add(node.id)

    def visit_Attribute(self, node: ast.Attribute) -> None:  # noqa: N802 -- ast.NodeVisitor's naming
        """``x.name``: a reference to ``name``, and to ``x.name`` when ``x`` is name-rooted."""
        self._owner().references.add(node.attr)
        spelled = dotted(node)
        if spelled is not None:
            self._owner().dotted_references.add(spelled)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:  # noqa: N802 -- ast.NodeVisitor's naming
        """``from m import name``: a reference to ``name``, and a binding the resolver follows."""
        self._owner().references.update(alias.name for alias in node.names)
        self.imports.extend(import_entries(node))

    def visit_Import(self, node: ast.Import) -> None:  # noqa: N802 -- ast.NodeVisitor's naming
        """``import a.b`` binds ``a`` to module ``a``; ``import a.b as x`` binds ``x`` to ``a.b``."""
        self.imports.extend(import_entries(node))

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802 -- ast.NodeVisitor's naming
        """a call: a bare-name callee is a call by name; a delete-shaped callee's arguments are kept as texts."""
        owner = self._owner()
        callee: str | None = None
        if isinstance(node.func, ast.Name):
            callee = node.func.id
        elif isinstance(node.func, ast.Attribute):
            callee = node.func.attr
        if callee is not None and is_delete_shaped(callee):
            spelled = [
                _render(argument, bare_name=True) for argument in (*node.args, *(k.value for k in node.keywords))
            ]
            owner.helper_calls.append(_HelperCall(node.lineno, callee, tuple(t for t in spelled if t is not None)))
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:  # noqa: N802 -- ast.NodeVisitor's naming
        """a string literal: a text."""
        if isinstance(node.value, str):
            self._owner().texts.append(_Text(node.lineno, node.value))

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:  # noqa: N802 -- ast.NodeVisitor's naming
        """an f-string: one text, each name in it a placeholder."""
        self._text_then_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:  # noqa: N802 -- ast.NodeVisitor's naming
        """a ``+`` or ``%`` over strings: one text, each name in it a placeholder."""
        self._text_then_visit(node)

    def _text_then_visit(self, node: ast.expr) -> None:
        rendered = _render(node, bare_name=False)
        if rendered is not None:
            self._owner().texts.append(_Text(node.lineno, rendered))
        self.generic_visit(node)


def _render(node: ast.expr, *, bare_name: bool) -> str | None:
    """``node`` as a text, its names as ``{NAME}`` placeholders, or ``None`` when it is not one.

    :param node: the expression
    :ptype node: ast.expr
    :param bare_name: whether a bare name on its own is a text (an operand, a helper's argument)
    :ptype bare_name: bool
    :return: the text
    :rtype: str | None
    """
    result: str | None = None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        result = node.value
    elif isinstance(node, (ast.Name, ast.Attribute)) and bare_name:
        result = "{" + (node.id if isinstance(node, ast.Name) else node.attr) + "}"
    elif isinstance(node, ast.JoinedStr):
        result = "".join(
            value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else _formatted(value)
            for value in node.values
        )
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _render(node.left, bare_name=True)
        right = _render(node.right, bare_name=True)
        if left is not None and right is not None:
            result = left + right
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        left = _render(node.left, bare_name=False)
        if left is not None:
            result = _percent_filled(left, node.right.elts if isinstance(node.right, ast.Tuple) else [node.right])
    return result


def _percent_filled(text: str, operands: list[ast.expr]) -> str:
    """``text`` with its ``%s`` placeholders filled, in order, by the rendered operands.

    an operand that is not a text fills its ``%s`` with a placeholder no constant matches; a ``%s``
    with no operand left is kept as written.

    :param text: the left side of the ``%``
    :ptype text: str
    :param operands: the right side, one element per ``%s``
    :ptype operands: list[ast.expr]
    :return: the filled text
    :rtype: str
    """
    pieces = text.split("%s")
    filled = [pieces[0]]
    for index, piece in enumerate(pieces[1:]):
        value = "%s"
        if index < len(operands):
            rendered = _render(operands[index], bare_name=True)
            value = rendered if rendered is not None else "{?}"
        filled.extend((value, piece))
    return "".join(filled)


def _formatted(value: ast.expr) -> str:
    """one ``{...}`` of an f-string: a name as its placeholder, anything else as one no constant matches.

    :param value: the f-string part
    :ptype value: ast.expr
    :return: the placeholder
    :rtype: str
    """
    inner = value.value if isinstance(value, ast.FormattedValue) else value
    result = "{?}"
    if isinstance(inner, ast.Name):
        result = "{" + inner.id + "}"
    elif isinstance(inner, ast.Attribute):
        result = "{" + inner.attr + "}"
    return result


def _audit_row_delete_facts(path: Path, tree: ast.Module) -> _FileFacts:
    """one file's facts for the scan, kept in the scan cache by the file's bytes.

    every call whose callee's name says it deletes is kept here, so the cached fact does not
    depend on a config; the config's ``delete_helpers``, each refused unless its name says so too
    (:func:`~threetears.enforcement.audit_row_deletes.config.is_delete_shaped`), are filtered from
    them afterwards. every literal binding of a module-level name is kept, not only a singly bound
    one: a name bound to two tables is read as both.

    :param path: the file
    :ptype path: Path
    :param tree: its parsed module
    :ptype tree: ast.Module
    :return: its functions and module-level string constants
    :rtype: _FileFacts
    """
    collector = _Collector()
    collector.visit(tree)
    return _FileFacts(
        functions=collector.facts(),
        constants=module_string_constants(tree, every_binding=True),
        imports=tuple(collector.imports),
    )


def _spellings(text: str, constants: dict[str, frozenset[str]]) -> Iterator[str]:
    """``text`` with each placeholder replaced by each value a constant of that name holds.

    :param text: the text, with ``{NAME}`` placeholders
    :ptype text: str
    :param constants: name -> every value a module-level constant of that name holds
    :ptype constants: dict[str, frozenset[str]]
    :return: the spellings, at most :data:`_MAX_SPELLINGS`
    :rtype: Iterator[str]
    """
    names = list(dict.fromkeys(_PLACEHOLDER.findall(text)))
    choices = [sorted(constants.get(name, frozenset({f"{{{name}}}"}))) for name in names]
    for combination in itertools.islice(itertools.product(*choices), _MAX_SPELLINGS):
        spelled = text
        for name, value in zip(names, combination, strict=True):
            spelled = spelled.replace(f"{{{name}}}", value)
        yield spelled


def _bare_table(spelled: str) -> str:
    return spelled.strip().split(".")[-1].strip('"').strip().lower()


def _tables_in_sql(text: str) -> Iterator[tuple[str, str]]:
    for match in _DELETE.finditer(text):
        yield "DELETE", _bare_table(match.group(1))
    for match in _TRUNCATE.finditer(text):
        for part in match.group(1).split(","):
            yield "TRUNCATE", _bare_table(part)


def _deletes_in(
    function: _Function, path: str, config: AuditRowDeletesConfig, constants: dict[str, frozenset[str]]
) -> list[AuditRowDelete]:
    tables = {table.lower() for table in config.audit_tables}
    found: dict[tuple[int, str, str], AuditRowDelete] = {}
    for text in function.texts:
        for spelled in _spellings(text.text, constants):
            for how, table in _tables_in_sql(spelled):
                if table in tables:
                    found.setdefault(
                        (text.line, table, how), AuditRowDelete(path, text.line, function.qualname, table, how)
                    )
    for call in function.helper_calls:
        if call.helper not in config.delete_helpers:
            continue
        for argument in call.arguments:
            for spelled in _spellings(argument, constants):
                table = _bare_table(spelled)
                if table in tables:
                    found.setdefault(
                        (call.line, table, call.helper),
                        AuditRowDelete(path, call.line, function.qualname, table, call.helper),
                    )
    return list(found.values())


def _source_files(config: AuditRowDeletesConfig) -> list[Path]:
    return [path for root in config.src_roots for path in iter_python_files(root)]


def _module_of(path: Path, src_roots: tuple[Path, ...]) -> tuple[str, bool]:
    """the dotted module a file under the first of ``src_roots`` holding it is imported as.

    :param path: the file
    :ptype path: Path
    :param src_roots: the scanned trees
    :ptype src_roots: tuple[Path, ...]
    :return: ``(module, is_package)``; the module is the file's path when it is under no root
    :rtype: tuple[str, bool]
    """
    root = next((root for root in src_roots if path.is_relative_to(root)), None)
    return module_name(path, root) if root is not None else (path.as_posix(), path.name == "__init__.py")


@dataclass(frozen=True)
class _Module:
    """one scanned module, as the resolver reads it."""

    path: str
    is_package: bool
    bindings: dict[str, tuple[str, str | None]]
    qualnames: frozenset[str]


class _Resolver:
    """resolves a function's dotted references to the scanned functions they name, through each module's imports."""

    def __init__(self, modules: dict[str, _Module]) -> None:
        self._modules = modules

    def bind(
        self, module: str, imports: tuple[tuple[str, int, str, str | None], ...]
    ) -> dict[str, tuple[str, str | None]]:
        """each local name an import binds, to ``(module, name)`` -- ``name`` ``None`` for the module itself.

        the imports are every one in the file, a function's own included. ``from package import
        module`` binds a module, not a member, when the package's submodule is scanned.

        :param module: the importing module
        :ptype module: str
        :param imports: its imports
        :ptype imports: tuple[tuple[str, int, str, str | None], ...]
        :return: local name -> what it is bound to
        :rtype: dict[str, tuple[str, str | None]]
        """
        bound = import_bindings(imports, importer=module, is_package=self._modules[module].is_package)
        return {
            local: (f"{source}.{name}", None)
            if name is not None and f"{source}.{name}" in self._modules
            else (source, name)
            for local, (source, name) in bound.items()
        }

    def _definition(self, module: str, qualname: str, hops: int = 0) -> tuple[str, str] | None:
        """``qualname`` in ``module``, following a package's re-export of its first part.

        :param module: the module
        :ptype module: str
        :param qualname: a function's, or a class's then its method's, qualname
        :ptype qualname: str
        :param hops: re-exports followed so far
        :ptype hops: int
        :return: ``(module, qualname)`` of the definition, or ``None``
        :rtype: tuple[str, str] | None
        """
        found = self._modules.get(module)
        result: tuple[str, str] | None = None
        if found is not None and qualname in found.qualnames:
            result = (module, qualname)
        elif found is not None and hops < 8:
            head, _, rest = qualname.partition(".")
            binding = found.bindings.get(head)
            if binding is not None and binding[1] is not None:
                result = self._definition(binding[0], ".".join([binding[1], *([rest] if rest else [])]), hops + 1)
        return result

    def resolve(self, module: str, owner: str, reference: str) -> tuple[str, str] | None:
        """the scanned function ``reference``, read in ``owner`` of ``module``, names.

        :param module: the module holding the reference
        :ptype module: str
        :param owner: the qualname of the function holding it
        :ptype owner: str
        :param reference: a bare name or a name-rooted dotted spelling
        :ptype reference: str
        :return: ``(module, qualname)``, or ``None`` when it names no scanned function
        :rtype: tuple[str, str] | None
        """
        head, _, rest = reference.partition(".")
        here = self._modules[module]
        result: tuple[str, str] | None = None
        if head in {"self", "cls"} and rest and "." in owner:
            result = self._definition(module, f"{owner.rsplit('.', 1)[0]}.{rest}")
        elif head in here.bindings:
            target, name = here.bindings[head]
            if name is None:
                parts = rest.split(".") if rest else []
                while parts and f"{target}.{parts[0]}" in self._modules:
                    target = f"{target}.{parts.pop(0)}"
                result = self._definition(target, ".".join(parts)) if parts else None
            else:
                result = self._definition(target, ".".join([name, *([rest] if rest else [])]))
        elif head in here.qualnames or f"{head}.{rest.split('.', 1)[0]}" in here.qualnames:
            result = self._definition(module, reference)
        return result


def _erasure_paths(
    config: AuditRowDeletesConfig, functions: dict[str, tuple[str, _Function]], resolver: _Resolver
) -> frozenset[str]:
    """every function the config holds an erasure path: the seeds, their callers, and what all of those refer to.

    up from the seeds through callers, then down from the seeds and every caller found through what
    each refers to; never up again from a function only reached down, so an unrelated caller of a
    shared helper is not enrolled.

    :param config: the config
    :ptype config: AuditRowDeletesConfig
    :param functions: ``<path>:<qualname>`` -> (its module, the function)
    :ptype functions: dict[str, tuple[str, _Function]]
    :param resolver: resolves a reference to the function it names
    :ptype resolver: _Resolver
    :return: the erasure paths, as ``<path>:<qualname>``
    :rtype: frozenset[str]
    """
    site_of: dict[tuple[str, str], str] = {
        (module, function.qualname): site for site, (module, function) in functions.items()
    }
    refers_to: dict[str, set[str]] = {}
    for site, (module, function) in functions.items():
        targets = {resolver.resolve(module, function.qualname, reference) for reference in function.dotted_references}
        refers_to[site] = {site_of[target] for target in targets if target is not None and site_of.get(target) != site}
    callers_of: dict[str, set[str]] = {}
    for site, callees in refers_to.items():
        for callee in callees:
            callers_of.setdefault(callee, set()).add(site)

    modules = set(config.erasure_modules)
    seeds = {site for site in functions if site.rsplit(":", 1)[0] in modules} | (
        set(config.erasure_functions) & set(functions)
    )
    return frozenset(_closure(_closure(seeds, callers_of), refers_to))


def _closure(start: set[str], edges: dict[str, set[str]]) -> set[str]:
    """``start`` and every site reachable from it along ``edges``.

    :param start: the sites to walk from
    :ptype start: set[str]
    :param edges: site -> the sites it leads to
    :ptype edges: dict[str, set[str]]
    :return: the reached sites, ``start`` included
    :rtype: set[str]
    """
    found = set(start)
    frontier = list(start)
    while frontier:
        for following in edges.get(frontier.pop(), ()):
            if following not in found:
                found.add(following)
                frontier.append(following)
    return found


def _scan(config: AuditRowDeletesConfig) -> tuple[AuditRowDeleteScan, dict[str, _Function]]:
    facts = file_facts(_audit_row_delete_facts, _source_files(config), root=config.repo_root, unparsable="note")
    constants_lists: dict[str, set[str]] = {}
    for fact in facts.values():
        for name, value in fact.constants:
            constants_lists.setdefault(name, set()).add(value)
    constants = {name: frozenset(values) for name, values in constants_lists.items()}
    located = {path: _module_of(path, config.src_roots) for path in facts}
    module_of = {path: module for path, (module, _) in located.items()}
    modules = {
        module_of[path]: _Module(
            path=relative_posix_path(path, config.repo_root),
            is_package=located[path][1],
            bindings={},
            qualnames=frozenset(function.qualname for function in fact.functions),
        )
        for path, fact in facts.items()
    }
    resolver = _Resolver(modules)
    for path, fact in facts.items():
        modules[module_of[path]].bindings.update(resolver.bind(module_of[path], fact.imports))
    functions: dict[str, tuple[str, _Function]] = {}
    deletes: list[AuditRowDelete] = []
    for path, fact in facts.items():
        relative = relative_posix_path(path, config.repo_root)
        for function in fact.functions:
            functions[f"{relative}:{function.qualname}"] = (module_of[path], function)
            deletes.extend(_deletes_in(function, relative, config, constants))
    deletes.sort(key=lambda delete: (delete.path, delete.line))
    scan = AuditRowDeleteScan(tuple(deletes), _erasure_paths(config, functions, resolver))
    return scan, {site: function for site, (_, function) in functions.items()}


def collect_audit_row_deletes(config: AuditRowDeletesConfig) -> AuditRowDeleteScan:
    """every delete of audit rows in the scanned trees, and every function on an erasure path.

    :param config: per-repo enforcement config
    :ptype config: AuditRowDeletesConfig
    :return: the scan
    :rtype: AuditRowDeleteScan
    """
    return _scan(config)[0]


def _violation(config: AuditRowDeletesConfig, category: str, site: str, line: int, reason: str) -> Violation:
    path, _, symbol = site.partition(":")
    return Violation(
        category=f"audit_row_deletes.{category}",
        file=config.repo_root / path,
        line=line,
        symbol=symbol or path,
        reason=reason,
    )


def _config_violations(
    config: AuditRowDeletesConfig, scan: AuditRowDeleteScan, functions: dict[str, _Function]
) -> Iterable[Violation]:
    scanned = {site.rsplit(":", 1)[0] for site in functions}
    for module in config.erasure_modules:
        if module not in scanned:
            yield _violation(
                config, "erasure_module_missing", module, 0, "erasure module not scanned; its paths are unchecked"
            )
    for site in config.erasure_functions:
        if site not in functions:
            yield _violation(
                config, "erasure_function_missing", site, 0, "erasure function not found; its path is unchecked"
            )
    deleters = {delete.site for delete in scan.deletes}
    for site in sorted(config.allowed_deleters):
        if site not in deleters:
            yield _violation(
                config,
                "allowance_unseen",
                site,
                functions[site].line if site in functions else 0,
                "allowed deleter not found, or holds no audit delete the walker sees; the allowance is stale",
            )


def find_audit_row_delete_violations(config: AuditRowDeletesConfig) -> list[Violation]:
    """check the scanned trees and return the violations found.

    :param config: per-repo enforcement config
    :ptype config: AuditRowDeletesConfig
    :return: violations: a delete outside the allowed deleters, an erasure path referring to the
        prune, and any config entry the scan cannot match
    :rtype: list[Violation]
    """
    if not config.src_roots:
        return [
            _violation(
                config, "no_src_roots", "(config)", 0, "no src roots configured; this shell is not enforcing anything"
            )
        ]
    scan, functions = _scan(config)
    violations = list(_config_violations(config, scan, functions))
    for delete in scan.deletes:
        if delete.site not in config.allowed_deleters:
            violations.append(
                _violation(
                    config,
                    "delete_outside_prune",
                    delete.site,
                    delete.line,
                    f"{delete.how} of {delete.table} rows; erasure anonymizes audit rows and the only delete is "
                    f"{', '.join(sorted(config.allowed_deleters)) or '(none allowed)'}",
                )
            )
    for site in sorted(scan.erasure_paths):
        function = functions[site]
        named = sorted(config.prune_names & function.references)
        if named and site not in config.allowed_deleters:
            violations.append(
                _violation(
                    config,
                    "erasure_reaches_prune",
                    site,
                    function.line,
                    f"an erasure path refers to {', '.join(named)}; erasure anonymizes audit rows and never deletes them",
                )
            )
    return violations
