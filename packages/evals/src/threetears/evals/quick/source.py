"""The source of a function, and of whatever built it, read as written and never by what a process holds.

:func:`pieces_of` reads a runner's or a grader's code for :mod:`threetears.evals.quick.ran`. It follows names, as a reader
of the file would: from the function to each name it uses, to the statements that bind that name where the function can
see it, to the names those use, and so on. A value a function closes over, a ``functools.partial`` fixes or an object was
constructed with is followed the same way, to the expression that gave it: the argument at the call that built it. So
``build(f"Be {TONE}.")`` is read as those words and as ``TONE``'s own statement, whatever ``TONE`` came to.

**Every name followed ends one of two ways: in source, which is digested, or marked not read.** Nothing is left out
between them: what :meth:`_Reader.follow` finds no source for it marks (:meth:`_Reader.unread`), a call that is nowhere
to be found, a parameter only another program fills, an attribute nothing written sets. Source never holds what the
program works out as it runs (a key taken from the environment, the hour, an object's id), so none of these is ever an
edit; that a file or a service it reads has changed is not seen either.

**Another module's code is not followed**, only its data: a text, a table or an object imported from a module of the
caller's own is read where that module writes it. The standard library, installed packages and this one are read no
further than their name.

**A value a process holds is used only to tell which of several calls built the function** (:meth:`_Reader._sites`): the
one a module's name holds the result of, or whose written arguments come to the values it holds. It is never recorded.

**Reading costs a run little, and wakes nothing.** One :class:`Loaded` serves a run: it looks once through the modules of
the caller's own code, never an installed one, and at each value by its type alone, since asking a value for an attribute,
or ``isinstance`` for its class, makes a library's lazy object load what it stands for. A file is read again each run and
parsed again only where its text changed (:func:`_parsed`).
"""

from __future__ import annotations

import ast
import builtins
import copy
import functools
import importlib.machinery
import importlib.util
import inspect
import linecache
import re
import sys
import sysconfig
import textwrap
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import accumulate
from pathlib import Path
from types import FunctionType, GetSetDescriptorType, MemberDescriptorType, MethodType, ModuleType
from typing import Any

from threetears.evals.schema.hashing import canonical_digest

#: The piece of a function's code that is the function itself, among the names it uses.
ITSELF = ""

#: What stands for a piece whose source could not be found: neither changed nor the same.
NOT_READ = "not read"

#: What closes the digest of a piece read only in part: a difference in what was read is a change, and none is not known.
_IN_PART = " in part"

#: A name that says the text bound to it is a credential. A model's stop token is none.
_CREDENTIAL = re.compile(
    r"(?:passw(?:or)?d|passphrase|secret|credentials?|authorization|(?:api|access|secret|private|auth)_?key"
    r"|(?<!stop_)(?<!start_)(?<!end_)(?<!bos_)(?<!eos_)(?<!pad_)(?<!sep_)token)$",
    re.IGNORECASE,
)

type _Function = ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda
type _Defined = _Function | ast.ClassDef

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_CONTAINERS = (ast.Dict, ast.List, ast.Tuple, ast.Set)

#: The kinds of value a call is told by.
_DATA = (str, bytes, int, float, tuple, list, dict, set, frozenset)

#: The methods of a text that give another by nothing but their arguments.
_TEXT_METHODS = frozenset(
    "capitalize format join lower lstrip removeprefix removesuffix replace rstrip strip title upper".split()
)

#: What a call only looks at a function or a class with, so that its being handed one builds nothing.
_LOOKS = frozenset("callable hasattr id isinstance issubclass print repr type".split())

#: Where installed code is: the standard library, the installed packages, and this package, as written and as resolved.
_INSTALLED = tuple(
    {
        each
        for path in (
            *(sysconfig.get_path(each) for each in ("stdlib", "platstdlib", "purelib", "platlib")),
            *sys.modules["threetears.evals"].__path__,
        )
        for each in (path, str(Path(path).resolve()))
    }
)

#: How the name of a compiled module's file ends.
_COMPILED = (*importlib.machinery.EXTENSION_SUFFIXES, *importlib.machinery.BYTECODE_SUFFIXES)

#: The kinds of value that are neither a module, nor code, nor an object of the caller's own: most of what a module holds.
_PLAIN = frozenset({str, bytes, int, float, bool, type(None), tuple, list, dict, set, frozenset})

#: What a module and a class hold, read past any attribute access they define: a lazy module loads itself on one.
_IN_MODULE: Callable[[Any], dict[str, Any]] = vars(ModuleType)["__dict__"].__get__
_IN_CLASS: Callable[[Any], Mapping[str, Any]] = vars(type)["__dict__"].__get__


def _is(value: object, kind: type) -> bool:
    """Whether a value is of a kind by its type alone: ``isinstance`` asks the value for its class, which wakes a lazy
    one."""
    return issubclass(type(value), kind)


def _held_by(value: object) -> Mapping[str, Any]:
    """What an object keeps in its own ``__dict__``, read past anything its class makes of it; empty where it keeps none."""
    for kind in type.__getattribute__(type(value), "__mro__"):
        if (own := _IN_CLASS(kind).get("__dict__")) is not None:
            if type(own) not in (GetSetDescriptorType, MemberDescriptorType):
                return {}
            held: Mapping[str, Any] | None = own.__get__(value)
            return {} if held is None else held
    return {}


@functools.lru_cache(maxsize=65536)
def _installed(path: str) -> bool:
    """Whether a file is installed code, not the caller's own."""
    return "site-packages" in path or path.startswith(_INSTALLED) or str(Path(path).resolve()).startswith(_INSTALLED)


def asked_of(value: object) -> dict[str, Any] | None:
    """What a ``Model.prompt`` runner or a ``Model`` states it sends (its ``asked``); ``None`` for anything else, a
    function wrapped around such a runner (``functools.wraps`` copies its attributes) among them."""
    held = _held_by(value)
    asked = None if "__wrapped__" in held else held.get("asked")
    return asked if type(asked) is dict else None


def pieces_of(function: object, loaded: Loaded | None = None) -> dict[str, str] | None:
    """A digest of each piece of ``function``'s code, by name: the function itself (:data:`ITSELF`), each name it uses and
    each value it was built with, one whose source is not to be found as :data:`NOT_READ`. ``None`` where its own source
    cannot be read. A source is digested as parsed, so a comment or a reformatting moves nothing, while a docstring,
    which a runner may send, does.

    :param function: The function, or an object that is called.
    :param loaded: What the process has loaded, where one run reads several functions; looked at afresh for ``None``.
    :return: The digests.
    """
    reader = _Reader(Loaded() if loaded is None else loaded)
    reader.read(ITSELF, function)
    return reader.digests() if ITSELF in reader.texts else None


def pieces_moved(then: Mapping[str, str], now: Mapping[str, str]) -> list[str]:
    """The pieces of a function's code that changed, appeared or went between two readings, by name; one that either
    could not read is not among them (:func:`pieces_unread`)."""
    return [
        name
        for name in dict.fromkeys([*now, *then])
        if (was := _read_of(then.get(name))) != (is_now := _read_of(now.get(name))) and NOT_READ not in (was, is_now)
    ]


def pieces_unread(then: Mapping[str, str], now: Mapping[str, str]) -> list[str]:
    """The pieces of a function's code that either of two readings could not read whole, by name."""
    return [
        name
        for name in dict.fromkeys([*now, *then])
        if any(held == NOT_READ or held.endswith(_IN_PART) for held in (then.get(name, ""), now.get(name, "")))
    ]


def _read_of(piece: str | None) -> str | None:
    return None if piece is None else piece.removesuffix(_IN_PART)


# --- one file --------------------------------------------------------------------------------------------------------


def _last_name(node: ast.AST | None) -> str:
    """The last name of what an expression names: ``c`` for ``a.b.c``, and the text of a dict's key; else empty."""
    match node:
        case ast.Name(id=name) | ast.Attribute(attr=name) | ast.Constant(value=str(name)):
            return name
        case _:
            return ""


def _root(node: ast.AST) -> str:
    """The name an expression starts from: ``a`` for ``a.b["c"].d``; else empty."""
    while isinstance(node, ast.Attribute | ast.Subscript | ast.Call):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node.id if isinstance(node, ast.Name) else ""


def _targets(node: ast.expr | None) -> Iterator[ast.expr]:
    """Each target of an assignment to ``node``: ``a`` and ``b["c"]`` for ``a, *b["c"]``."""
    match node:
        case ast.Tuple(elts=held) | ast.List(elts=held):
            for each in held:
                yield from _targets(each)
        case ast.Starred(value=value):
            yield from _targets(value)
        case ast.expr():
            yield node


def _bound_by(*targets: ast.expr | None) -> set[str]:
    """The names an assignment to ``targets`` binds."""
    return {each.id for target in targets for each in _targets(target) if isinstance(each, ast.Name)}


def _changed_by(node: ast.AST) -> set[str]:
    """The names a statement changes in place: what it assigns an item or an attribute of, calls a method of
    (``T.update(...)``), or hands to a function (``fill(T)``), where it is that call alone."""
    match node:
        case ast.Assign(targets=targets):
            return {_root(each) for target in targets for each in _targets(target) if not isinstance(each, ast.Name)}
        case ast.AnnAssign(target=target) | ast.AugAssign(target=target) if not isinstance(target, ast.Name):
            return {_root(target)}
        case ast.Expr(value=ast.Call(func=func, args=args)) if _last_name(func) not in _LOOKS:
            handed = {each.id for each in args if isinstance(each, ast.Name)}
            return handed | ({_root(func)} if isinstance(func, ast.Attribute) else set())
        case _:
            return set()


def _parameters(function: _Function) -> list[str]:
    """The names a call's arguments fill in order."""
    return [each.arg for each in (*function.args.posonlyargs, *function.args.args)]


def _defaults(function: _Function) -> dict[str, ast.expr]:
    """Each parameter's default, by its name."""
    given, named = function.args.defaults, zip(function.args.kwonlyargs, function.args.kw_defaults, strict=True)
    placed = _parameters(function)
    return dict(zip(placed[len(placed) - len(given) :], given, strict=True)) | {
        each.arg: default for each, default in named if default is not None
    }


def _bound_in(node: ast.AST) -> Iterator[tuple[str, ast.expr]]:
    """Each name a node binds to a value, with that value: an assignment's targets, a call's keywords, a dict's keys and
    a function's defaults."""
    match node:
        case ast.Assign(targets=targets, value=value):
            yield from ((_last_name(target), value) for target in targets)
        case ast.AnnAssign(target=target, value=ast.expr() as value) | ast.NamedExpr(target=target, value=value):
            yield _last_name(target), value
        case ast.keyword(arg=str(name), value=value):
            yield name, value
        case ast.Dict(keys=keys, values=values):
            yield from ((_last_name(key), value) for key, value in zip(keys, values, strict=True))
        case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.Lambda():
            yield from _defaults(node).items()


def _without_credentials(node: ast.AST, credential: bool) -> str:
    """A node as source, laid out one way, each text bound to a credential's name left out, or every one where the node is
    itself a ``credential``."""

    def bound(held: ast.AST) -> list[ast.AST]:
        return [
            *([held] if credential else []),
            *(value for each in ast.walk(held) for name, value in _bound_in(each) if _CREDENTIAL.search(name)),
        ]

    if bound(node):
        node = copy.deepcopy(node)
        for value in bound(node):
            for part in ast.walk(value):
                if isinstance(part, ast.Constant) and isinstance(part.value, str | bytes):
                    part.value = "a credential"
    return ast.unparse(node)


@dataclass(frozen=True)
class _Binding:
    """Where a name is bound: the scope, and what binds it there; ``by`` is empty for a function's parameter."""

    scope: ast.AST
    by: Sequence[ast.AST] = ()


class _Unknown(Exception):
    """An expression whose value is not written out."""


class _File:
    """A file as parsed, with what its module holds: what each of its names is bound by. What is worked out of the tree is
    kept with it, for every reading of the same text; what a module holds is one reading's (:meth:`of`)."""

    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.held: Mapping[str, Any] = {}
        self.installed = False
        self.parents: dict[ast.AST, ast.AST] = {}
        self.names: dict[str, list[ast.Name]] = {}
        self.attributes: dict[str, list[ast.Attribute]] = {}
        self.imports: dict[str, list[tuple[ast.ImportFrom, str]]] = {}
        self._definitions: dict[tuple[str, int], list[_Defined]] = {}
        self._binders: dict[ast.AST, dict[str, list[ast.AST]]] = {}
        self._elsewhere: dict[ast.AST, dict[str, bool]] = {}
        #: None until worked out, then one: a list, so that every reading's copy of the file shares it.
        self._changing: list[dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]]] = []
        self._changers: dict[str, list[ast.AST]] = {}
        self._texts: dict[tuple[ast.AST, bool], str] = {}
        self._used: dict[ast.AST, list[tuple[ast.Name, _Binding | None]]] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
            if isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Load):
                    self.names.setdefault(node.id, []).append(node)
            elif isinstance(node, ast.Attribute):
                self.attributes.setdefault(node.attr, []).append(node)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    self.imports.setdefault(alias.name, []).append((node, alias.asname or alias.name))
            elif isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
                line = min(each.lineno for each in (node, *getattr(node, "decorator_list", ())))
                self._definitions.setdefault((getattr(node, "name", "<lambda>"), line), []).append(node)

    def of(self, held: Mapping[str, Any], installed: bool) -> _File:
        """The file as one reading has it: what its module holds now, over the same tree and all worked out of it."""
        now = copy.copy(self)
        now.held, now.installed = held, installed
        return now

    def text(self, name: str, node: ast.AST) -> str:
        """A node as source, what is bound to a credential's name left out, as the whole is where ``name`` is one."""
        key = (node, _CREDENTIAL.search(name) is not None)
        if (known := self._texts.get(key)) is None:
            known = self._texts[key] = _without_credentials(node, key[1])
        return known

    def used(self, node: ast.AST) -> list[tuple[ast.Name, _Binding | None]]:
        """Each name a node uses that is bound outside it, with what binds it, ``None`` for one nothing in the file does."""
        if (known := self._used.get(node)) is None:
            known = []
            for each in ast.walk(node):
                if isinstance(each, ast.Name) and isinstance(each.ctx, ast.Load):
                    found = self.bound(each.id, each)
                    if found is None or not self.within(found.scope, node):
                        known.append((each, found))
            self._used[node] = known
        return known

    def above(self, node: ast.AST) -> Iterator[tuple[ast.AST, ast.AST]]:
        """Each node ``node`` is in, innermost first, with the child of it that leads to ``node``."""
        while (parent := self.parents.get(node)) is not None:
            yield parent, node
            node = parent

    def within(self, node: ast.AST, holder: ast.AST) -> bool:
        """Whether ``node`` is ``holder`` or in it."""
        return node is holder or any(parent is holder for parent, _ in self.above(node))

    def defined(self, kind: tuple[type[ast.AST], ...], name: str, line: int | None) -> list[Any]:
        """The definitions of ``name`` that open on ``line``, their decorators included. Two lambdas on one line are not
        told apart, so both are given, and a change to either is one to both."""
        found = [] if line is None else self._definitions.get((name, line), [])
        return [each for each in found if isinstance(each, kind)]

    def binders(self, scope: ast.AST) -> dict[str, list[ast.AST]]:
        """What binds each name in a scope's own body, inside its ``if``, ``for``, ``with`` and ``try`` blocks too, and
        what changes one in place there."""
        if (known := self._binders.get(scope)) is not None:
            return known
        found: dict[str, list[ast.AST]] = {}
        changes: dict[str, list[ast.AST]] = {}
        declared = self._elsewhere.setdefault(scope, {})
        body: list[ast.AST] | ast.AST = getattr(scope, "body", [])
        waiting = [*reversed(body)] if isinstance(body, list) else [body]
        while waiting:
            node = waiting.pop()
            for name in self._binds(node):
                found.setdefault(name, []).append(node)
            if isinstance(node, ast.Global | ast.Nonlocal):
                declared |= dict.fromkeys(node.names, isinstance(node, ast.Global))
            for name in _changed_by(node):
                changes.setdefault(name, []).append(node)
            if not isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
                waiting += reversed(list(ast.iter_child_nodes(node)))
        self._binders[scope] = {name: [*by, *changes.get(name, ())] for name, by in found.items()}
        return self._binders[scope]

    @staticmethod
    def _binds(node: ast.AST) -> set[str]:
        """The names a node itself binds in the scope it is in."""
        match node:
            case ast.Assign(targets=targets):
                return _bound_by(*targets)
            case ast.AnnAssign(target=target, value=ast.expr()) | ast.AugAssign(target=target):
                return _bound_by(target)
            case ast.For(target=target) | ast.AsyncFor(target=target) | ast.NamedExpr(target=target):
                return _bound_by(target)
            case ast.withitem(optional_vars=target):
                return _bound_by(target)
            case ast.Import(names=names) | ast.ImportFrom(names=names):
                return {each.asname or each.name.partition(".")[0] for each in names}
            case (
                ast.FunctionDef(name=str(name))
                | ast.AsyncFunctionDef(name=str(name))
                | ast.ClassDef(name=str(name))
                | ast.ExceptHandler(name=str(name))
                | ast.MatchAs(name=str(name))
                | ast.MatchStar(name=str(name))
                | ast.MatchMapping(rest=str(name))
            ):
                return {name}
            case _:
                return set()

    def bound(self, name: str, at: ast.AST) -> _Binding | None:
        """What binds ``name`` as ``at`` sees it, by Python's own rules of scope; ``None`` for a name nothing in the file
        binds."""
        in_a_function = False
        for scope, child in self.above(at):
            if isinstance(scope, _COMPREHENSIONS):
                iters = [each.iter for each in scope.generators if name in _bound_by(each.target)]
                if iters and not self.within(at, scope.generators[0].iter):
                    return _Binding(scope, iters)
            elif isinstance(scope, _FUNCTIONS):
                # prose-canary: allow — a node of the caller's own syntax tree, no text a model wrote
                if child is not scope.body and not (isinstance(scope.body, list) and child in scope.body):
                    continue  # a default, a decorator or an annotation: read where the function is defined
                in_a_function = True
                by = self.binders(scope).get(name)
                if (in_the_module := self._elsewhere[scope].get(name)) is not None:
                    if in_the_module:
                        break
                    continue
                if name in [*_parameters(scope), *(each.arg for each in scope.args.kwonlyargs)] or name in [
                    each.arg for each in (scope.args.vararg, scope.args.kwarg) if each is not None
                ]:
                    return _Binding(scope)
                if by:
                    return _Binding(scope, by)
            # prose-canary: allow — a node of the caller's own syntax tree, no text a model wrote
            elif isinstance(scope, ast.ClassDef) and not in_a_function and child in scope.body:
                if by := self.binders(scope).get(name):
                    return _Binding(scope, by)
        by = self.binders(self.tree).get(name)
        return _Binding(self.tree, by) if by else None

    def changers(self, name: str) -> list[ast.AST]:
        """The functions of the file that change the module's ``name`` in place or bind it (``global``), and the statements
        of the module that call one, itself or through another function of the file."""
        if (known := self._changers.get(name)) is not None:
            return known
        first = self._changing_functions().get(name, [])
        changing = list(dict.fromkeys(first))
        for function in changing:  # grows as it is read
            for call in self.names.get(function.name, []):
                around = [
                    each for each, _ in self.above(call) if isinstance(each, ast.FunctionDef | ast.AsyncFunctionDef)
                ]
                changing += [each for each in around if each not in changing]
        named = {each.name for each in changing}
        calling = [
            each
            for each in self.tree.body
            if changing
            and isinstance(each, ast.Expr | ast.Assign)
            and any(_calls(each, function) for function in named)
        ]
        self._changers[name] = [*dict.fromkeys(first), *calling]
        return self._changers[name]

    def _changing_functions(self) -> dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]]:
        """The functions that change each of the module's names in place, or bind it."""
        if self._changing:
            return self._changing[0]
        found: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
        for node in self.parents:
            if not isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign | ast.Expr | ast.Global):
                continue
            around = [each for each, _ in self.above(node) if isinstance(each, ast.FunctionDef | ast.AsyncFunctionDef)]
            if not around:
                continue
            for name in set(node.names) if isinstance(node, ast.Global) else _changed_by(node):
                bound = None if isinstance(node, ast.Global) else self.bound(name, node)
                if isinstance(node, ast.Global) or (bound is not None and isinstance(bound.scope, ast.Module)):
                    found.setdefault(name, []).extend(around)
        self._changing.append(found)
        return found

    def parts(self, binder: ast.AST) -> list[ast.AST]:
        """What of a statement decides the name it binds: the whole of it, but only the head of a loop, with the head of
        each block it stands in, whose condition or loop decides it too."""
        heads: list[ast.AST] = []
        for parent, child in self.above(binder):
            if isinstance(parent, (*_FUNCTIONS, ast.ClassDef, ast.Module)):
                break
            match parent:
                case ast.If(test=test) | ast.While(test=test) if child is not test:
                    heads.append(test)
                case ast.For(target=target, iter=over) | ast.AsyncFor(target=target, iter=over) if child is not over:
                    heads += [target, over]
                case ast.Match(subject=subject):
                    heads.append(subject)
                case ast.With(items=items) | ast.AsyncWith(items=items) if child not in items:
                    heads += items
        match binder:
            case ast.For(target=target, iter=over) | ast.AsyncFor(target=target, iter=over):
                return [target, over, *heads]
            case ast.ExceptHandler(type=caught):
                return [each for each in (caught, *heads) if each is not None]
            case _:
                return [binder, *heads]

    def worked_out(self, node: ast.expr) -> Any:
        """The value of an expression that is written out, worked out from literals and from names bound to one once.

        :raises _Unknown: Anything else. It is never recorded: it tells which of several calls built a function.
        """
        match node:
            case ast.Constant(value=value):
                return value
            case ast.Name(id=name):
                found = self.bound(name, node)
                if (
                    found is not None
                    and isinstance(found.scope, ast.Module)
                    and len(found.by) == 1
                    and isinstance(found.by[0], ast.Assign | ast.AnnAssign)
                    and self.parts(found.by[0]) == [found.by[0]]
                    and type(held := self.held.get(name)) in _DATA
                ):
                    return held
            case ast.JoinedStr(values=values):
                return "".join(str(self.worked_out(each)) for each in values)
            case ast.FormattedValue(value=held, conversion=-1, format_spec=None):
                return self.worked_out(held)
            case ast.List(elts=held) | ast.Tuple(elts=held):
                return (list if isinstance(node, ast.List) else tuple)(self.worked_out(each) for each in held)
            case ast.Dict(keys=keys, values=values) if all(keys):
                return {self.worked_out(k): self.worked_out(v) for k, v in zip(keys, values, strict=True) if k}
            case ast.Subscript(value=table, slice=place):
                return self._try(lambda: self.worked_out(table)[self.worked_out(place)])
            case ast.BinOp(left=left, op=ast.Add(), right=right):
                return self._try(lambda: self.worked_out(left) + self.worked_out(right))
            case ast.BinOp(left=left, op=ast.Mod(), right=right):
                return self._try(lambda: self.worked_out(left) % self.worked_out(right))
            case ast.Call(func=ast.Attribute(value=held, attr=method), args=args, keywords=keywords) if (
                method in _TEXT_METHODS and all(each.arg for each in keywords)
            ):
                text = self.worked_out(held)
                if type(text) is str:
                    given = [self.worked_out(each) for each in args]
                    named = {str(each.arg): self.worked_out(each.value) for each in keywords}
                    return self._try(lambda: getattr(text, method)(*given, **named))
            case ast.Call(func=func, args=[held], keywords=[]) if _last_name(func) == "dedent":
                return self._try(lambda: textwrap.dedent(self.worked_out(held)))
        raise _Unknown

    @staticmethod
    def _try(work: Callable[[], Any]) -> Any:
        try:
            return work()
        except (TypeError, ValueError, LookupError, AttributeError) as exc:
            raise _Unknown from exc


# --- the calls that build a function -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Site:
    """Somewhere a function was built: a call, whose arguments fill its parameters after the first ``skipped`` arguments,
    or, with no ``call``, an expression or a statement whose parts are not told apart."""

    file: _File
    node: ast.AST
    call: ast.Call | None = None
    skipped: int = 0

    def given(self, name: str, placed: Sequence[str]) -> list[ast.AST]:
        """The expressions that can give the parameter ``name`` its value, of the ``placed`` ones an argument fills by
        its place; empty where the call leaves it to its default."""
        if self.call is None:
            return [self.node]
        named = [each.value for each in self.call.keywords if each.arg == name]
        if named:
            return [*named]
        spread: list[ast.AST] = [each for each in self.call.keywords if each.arg is None]
        args = self.call.args[self.skipped :]
        starred = next((n for n, each in enumerate(args) if isinstance(each, ast.Starred)), len(args))
        place = placed.index(name) if name in placed else None
        if place is not None and place < starred:
            return [args[place]] if place < len(args) else spread
        return [*(args[starred:] if place is not None else []), *spread]

    def named(self, placed: Sequence[str]) -> list[str]:
        """What to call each argument the call gives: the parameter it fills, else its place."""
        if self.call is None:
            return []
        args = self.call.args[self.skipped :]
        return [
            *(placed[n] if n < len(placed) else f"argument {n + 1}" for n in range(len(args))),
            *(each.arg for each in self.call.keywords if each.arg),
            *(name for name in placed[len(args) :] if any(each.arg is None for each in self.call.keywords)),
        ]


@dataclass
class _Birth:
    """How one function or object came to be, as far as what it holds tells: the thing, the values it holds by the name
    of the parameter that gave each, and those of them that are read as themselves (a function, a model)."""

    thing: object
    values: Mapping[str, Any] = field(default_factory=dict)

    def itself(self, name: str) -> bool:
        """Whether the value held under ``name`` is a function or a model, read as itself."""
        held = self.values.get(name)
        return type(held) is FunctionType or asked_of(held) is not None


def _defined_in(kind: type) -> str:
    """The name of the module a class was defined in."""
    name = _IN_CLASS(kind).get("__module__")
    return name if type(name) is str else ""


def _written_in(held: Mapping[str, Any]) -> str | None:
    """The file a module holding ``held`` was written in; ``None`` for one that is compiled, or has none."""
    path = held.get("__file__")
    return path if type(path) is str and not path.endswith(_COMPILED) else None


@functools.lru_cache(maxsize=256)
def _parsed(text: bytes | str) -> _File:
    """A file's text, parsed. Kept by the text itself, so what was read of a file is used again only while it is
    unchanged to the byte, whatever its date says."""
    return _File(ast.parse(text))


class Loaded:
    """What a process has loaded of the caller's own code, as one run looks at it, for every function the run reads.

    The modules are looked through once, when something is first asked of them: only those whose file is not installed
    code, and each value by its type, so that nothing is woken. What installed code holds is not looked at, so a runner
    built only there is one whose building is not found.
    """

    def __init__(self) -> None:
        self._looked = False
        self._files: dict[tuple[str, int], _File | None] = {}
        self._texts: dict[str, bytes | str] = {}
        #: Each module of the caller's own: its file, what it holds, and the id of each value it holds.
        self._own: list[tuple[str, dict[str, Any], frozenset[int]]] = []
        #: The places in it of the modules that hold a module, by its dict's id, or something one defines, by its name.
        self._using: dict[int | str | None, list[int]] = {}

    def _look(self) -> None:
        """Look once through the modules of the caller's own."""
        if self._looked:
            return
        self._looked = True
        for module in list(sys.modules.values()):
            if not _is(module, ModuleType):
                continue
            held = _IN_MODULE(module)
            path = _written_in(held)
            if path is None or _installed(path):
                continue
            values = list(held.values())
            self._own.append((path, held, frozenset(map(id, values))))
            using: set[int | str | None] = set()
            for value in values:
                kind = type(value)
                if kind is FunctionType:
                    # A wrapped function keeps the module it was written in, and has its wrapper's globals.
                    using.add(id(value.__globals__))
                    using.add(value.__module__)
                elif issubclass(kind, ModuleType):
                    using.add(id(_IN_MODULE(value)))
                elif kind not in _PLAIN:
                    using.add(_defined_in(value if issubclass(kind, type) else kind))
            for each in using:
                self._using.setdefault(each, []).append(len(self._own) - 1)

    def file(self, path: str, held: Mapping[str, Any]) -> _File | None:
        """A file, parsed, with what its module holds; ``None`` where there is none to read, or it cannot be parsed."""
        key = (path, id(held))
        if key not in self._files:
            try:
                self._files[key] = _parsed(self._text(path, held)).of(held, _installed(path))
            except SyntaxError, ValueError, RecursionError:
                self._files[key] = None  # NOSILENT: what it was asked for is then marked not read
        return self._files[key]

    def module_file(self, name: str) -> _File | None:
        """The file a module was written in (:meth:`file`), by the module's name."""
        module = sys.modules.get(name)
        held = _IN_MODULE(module) if _is(module, ModuleType) else {}
        path = _written_in(held)
        return None if path is None else self.file(path, held)

    def _text(self, path: str, held: Mapping[str, Any]) -> bytes | str:
        """A file's text as it is now, or as the interpreter keeps it for what no file holds (a notebook's cell).

        :raises ValueError: There is none.
        """
        if path not in self._texts:
            try:
                self._texts[path] = Path(path).read_bytes()
            except OSError, ValueError:
                linecache.checkcache(path)
                self._texts[path] = "".join(linecache.getlines(path, dict(held)))
        if not self._texts[path]:
            raise ValueError(f"{path} holds no source")
        return self._texts[path]

    def users(self, home: _File, name: str) -> list[_File]:
        """The files of the caller's own that hold ``home``'s module or something it defines, and spell ``name``: the ones
        that may call it."""
        self._look()
        defined = home.held.get("__name__")
        keys: list[int | str] = [id(home.held)]
        if type(defined) is str:
            keys.append(defined)
            # ``import a.b`` holds ``a``, through which ``a.b`` is reached.
            for package in accumulate(defined.split(".")[:-1], "{}.{}".format):
                if _is(module := sys.modules.get(package), ModuleType):
                    keys.append(id(_IN_MODULE(module)))
        places = {place for key in keys for place in self._using.get(key, ())}
        found = []
        for place in sorted(places):
            path, held, _ = self._own[place]
            if held is home.held:
                continue
            try:
                text = self._text(path, held)
            except ValueError:
                continue  # NOSILENT: a module whose file is empty, or gone, calls nothing that can be read
            spelled = name in text if isinstance(text, str) else not name.isascii() or name.encode() in text
            # A module loaded twice, as a script and by its name, is one text, whose calls are read as ``home``'s.
            if spelled and (file := self.file(path, held)) is not None and file.tree is not home.tree:
                found.append(file)
        return found

    def holders(self, thing: object) -> list[tuple[_File, str]]:
        """Each module of the caller's own that holds ``thing``, as its file, and the name it holds it by."""
        self._look()
        return [
            (file, name)
            for path, held, ids in self._own
            if id(thing) in ids and (file := self.file(path, held)) is not None
            for name, value in list(held.items())
            if value is thing
        ]


class _Reader:
    """One function's code, read piece by piece: each piece's sources in :attr:`texts`, and the pieces some of whose
    source is not to be found in :attr:`missing`."""

    def __init__(self, loaded: Loaded) -> None:
        self._loaded = loaded
        self.texts: dict[str, set[str]] = {}
        self.missing: set[str] = set()
        self._seen: set[tuple[object, ...]] = set()
        self._births: list[_Birth] = []
        self._traced: list[tuple[_File, ast.AST]] = []

    def digests(self) -> dict[str, str]:
        """Each piece as it is recorded."""
        read = {
            name: canonical_digest(sorted(texts))[:16] + (_IN_PART if name in self.missing else "")
            for name, texts in self.texts.items()
        }
        return read | dict.fromkeys(sorted(self.missing - set(read)), NOT_READ)

    def unread(self, name: str) -> None:
        """Mark a piece whose source is not to be found."""
        self.missing.add(name)

    def _first_time(self, *key: object) -> bool:
        new = key not in self._seen
        self._seen.add(key)
        return new

    def _put(self, name: str, text: str) -> None:
        self.texts.setdefault(name, set()).add(text)

    # --- files

    def _class_file(self, kind: type) -> _File | None:
        """The file a class was written in: a method's, which knows its own, else its module's."""
        for each in _IN_CLASS(kind).values():
            if type(each) is FunctionType and each.__qualname__.startswith(f"{kind.__qualname__}."):
                if (file := self._loaded.file(each.__code__.co_filename, each.__globals__)) is not None:
                    return file
        return self._loaded.module_file(_defined_in(kind))

    def _function_nodes(self, function: FunctionType) -> tuple[_File | None, Sequence[_Function]]:
        """The file a function was written in, and its definition there."""
        code = function.__code__
        file = self._loaded.file(code.co_filename, function.__globals__)
        return file, [] if file is None else file.defined(_FUNCTIONS, code.co_name, code.co_firstlineno)

    def _class_nodes(self, kind: type) -> tuple[_File | None, Sequence[ast.ClassDef]]:
        """The file a class was written in, and its definition there."""
        file = self._class_file(kind)
        line = _IN_CLASS(kind).get("__firstlineno__")
        return file, [] if file is None else file.defined((ast.ClassDef,), kind.__name__, line)

    def _holding(self, thing: object, home: _File | None) -> list[tuple[str, _File, ast.AST]]:
        """What binds each name that holds ``thing``, in ``home`` and in every module of the caller's own, by that name:
        the statement that built it, or took it from where it was built."""
        places = [] if home is None else [(home, name) for name, value in list(home.held.items()) if value is thing]
        places += [
            (file, name) for file, name in self._loaded.holders(thing) if home is None or file.held is not home.held
        ]
        return [
            (name, file, part)
            for file, name in places
            for binder in file.binders(file.tree).get(name, [])
            if not isinstance(binder, ast.Import | ast.ImportFrom)
            for part in file.parts(binder)
        ]

    # --- what is read

    def read(self, name: str, given: Any) -> None:
        """Read a callable, or a model, under ``name``."""
        if not self._first_time("read", name, id(given)):
            return
        if (asked := asked_of(given)) is not None:
            self._put(name, canonical_digest(asked))
        elif _is(given, functools.partial):
            self._partial(name, given)
        elif _is(given, MethodType):
            if _is(given.__self__, type):
                self._class(name, given.__self__)
            else:
                self._object(name, given.__self__)
            self.read(name, given.__func__)
        elif _is(given, FunctionType):
            self._function(name, given)
        elif (wrapped := _held_by(given).get("__wrapped__")) is not None:
            self.read(name, wrapped)
        elif _is(given, type):
            self._class(name, given)
        else:
            self._object(name, given)

    def _function(self, name: str, function: FunctionType) -> None:
        """A function written in Python: its source, each name it uses, and through them what it closes over."""
        code = function.__code__
        file, nodes = self._function_nodes(function)
        if file is None or not nodes:
            self.unread(name)
            return
        held: dict[str, Any] = {}
        for key, cell in zip(code.co_freevars, function.__closure__ or (), strict=True):
            try:
                held[key] = cell.cell_contents
            except ValueError:
                continue  # NOSILENT: a name its enclosing function has not bound yet is read by its source all the same
        given = function.__defaults__ or ()
        defaults = dict(zip(code.co_varnames[code.co_argcount - len(given) : code.co_argcount], given, strict=True))
        for node in nodes:
            for key, default in _defaults(node).items():
                if isinstance(default, ast.Name) and key in (values := defaults | (function.__kwdefaults__ or {})):
                    held.setdefault(default.id, values[key])
        birth = self._born(function, held)
        if file.installed:
            # Another's code, read no further than itself, around functions and values of the caller's.
            for node in nodes:
                self._put(name, file.text(name, node))
            for key in code.co_freevars:
                if birth.itself(key):
                    self.read(key, held[key])
                else:
                    self._as_held(key, birth, file)
            return
        for node in nodes:
            self.trace(name, file, node, birth)
        for key in code.co_freevars:
            if key in self.texts or key in self.missing:
                continue
            # Every value it closes over ends in source or in a mark, one it only ever counts in among them.
            inner = nodes[0].body if isinstance(nodes[0], ast.Lambda) else nodes[0].body[0]
            found = file.bound(key, inner)
            self.follow(ast.Name(key, ast.Load()), file, found, birth)
            imported = found is not None and all(isinstance(by, ast.Import | ast.ImportFrom) for by in found.by)
            if key not in self.texts and not (found is not None and found.by and imported):
                self.unread(key)

    def _partial(self, name: str, given: functools.partial[Any]) -> None:
        """A ``functools.partial``: the function, and the argument that fixed each value where it was called."""
        self.read(name, given.func)
        values = {f"argument {n}": value for n, value in enumerate(given.args, 1)} | given.keywords
        birth = self._born(given, values)
        if name in self.texts:
            # Which arguments it fixes is written code, whether or not each one's source is found.
            self._put(name, f"partial({', '.join(values)})")
        function: Any = given.func.__func__ if type(given.func) is MethodType else given.func
        file: _File | None = None
        nodes: Sequence[_Defined] = []
        if _is(function, FunctionType):
            file, nodes = self._function_nodes(function)
        elif _is(function, type):
            file, nodes = self._class_nodes(function)
        placed = [f"argument {n}" for n in range(1, len(given.args) + 1)]
        sites, sure = self._sites(file, nodes, birth, placed, partial=True)
        for key in values:
            if birth.itself(key):
                self.read(key, values[key])
                continue
            found = [(site, each) for site in sites for each in site.given(key, placed)]
            for site, each in found:
                self.trace(key, site.file, each)
            if not (found and sure):
                self.unread(key)

    def _class(self, name: str, kind: type) -> None:
        """A class: its source, and each name it uses, its bases in the same file among them."""
        file, nodes = self._class_nodes(kind)
        if file is None or not nodes or file.installed:
            self.unread(name)
            return
        for node in nodes:
            self.trace(name, file, node)

    def _object(self, name: str, given: object) -> None:
        """An object with a method that is called: its class, and what it was constructed with, as written; then each value
        it holds, a function or a model as itself, and any other only where something written sets it, since a run may
        change it: one nothing written sets is not read."""
        kind = type(given)
        file, nodes = self._class_nodes(kind)
        attributes = dict(_held_by(given))
        if file is None or not nodes or file.installed:
            # Another's class: what is the caller's is the statement that made this one of it.
            self._as_held(name, self._born(given, {}), file)
            return
        self._class(name, kind)
        try:
            placed = [*inspect.signature(kind).parameters]
        except TypeError, ValueError:
            placed = []  # NOSILENT: its arguments are then named by their places
        birth = self._born(given, {key: held for key, held in attributes.items() if self._as_given(key, placed, nodes)})
        sites, sure = self._sites(file, nodes, birth, placed)
        for site in sites:
            if site.call is None:
                self.trace(name, site.file, site.node)
            named = site.named(placed)
            for key in named:
                for each in [] if birth.itself(key) else site.given(key, [*placed, *named[len(placed) :]]):
                    self.trace(key, site.file, each)
        if placed and not (sites and sure):
            self.unread(kind.__name__)
        setting = [
            (holder, where, part)
            for holder, where, part in self._holding(given, file)
            if not any(site.file is where and where.within(site.node, part) for site in sites)
        ]
        for holder, where, part in setting:
            self.trace(holder, where, part)
        for key, held in attributes.items():
            if type(held) is FunctionType or asked_of(held) is not None:
                self.read(key, held)
            elif not self._written_attribute(key, kind) and not any(_names(key, part) for _, _, part in setting):
                self.unread(key)

    @staticmethod
    def _as_given(key: str, placed: Sequence[str], nodes: Sequence[ast.ClassDef]) -> bool:
        """Whether an attribute still holds the argument of its name: one its class sets once, to that, or never, as a
        dataclass's field."""
        sets = [
            each
            for node in nodes
            for each in ast.walk(node)
            if isinstance(each, ast.Attribute) and each.attr == key and not isinstance(each.ctx, ast.Load)
        ]
        plain = [
            each
            for node in nodes
            for each in ast.walk(node)
            if isinstance(each, ast.Assign) and _last_name(each.targets[0]) == key == _last_name(each.value)
        ]
        return key in placed and len(sets) == len(plain) <= 1

    def _written_attribute(self, key: str, kind: type) -> bool:
        """Whether an attribute is one its class, or one it extends, is written to have."""
        return any(_names(key, node) for each in kind.__mro__ for node in self._class_nodes(each)[1])

    # --- names

    def trace(self, name: str, file: _File, node: ast.AST, birth: _Birth | None = None) -> None:
        """Read a piece of a file under ``name``, and follow each name it uses."""
        if not self._first_time("trace", name, id(node), id(birth)):
            return
        self._put(name, file.text(name, node))
        self._traced.append((file, node))
        for used, found in file.used(node):
            self.follow(used, file, found, birth)

    def follow(self, used: ast.Name, file: _File, found: _Binding | None, birth: _Birth | None) -> None:
        """Follow a name to what binds it: each way ends in source (:meth:`trace`) or in the name marked not read, but a
        name that is another module's code, a builtin or the interpreter's own, which is not the caller's to change."""
        name = used.id
        if found is None:
            if name in vars(builtins) or name.startswith("__"):
                return
            starred = [
                node for node in file.tree.body if isinstance(node, ast.ImportFrom) and node.names[0].name == "*"
            ]
            if not any(self._imported(name, name, file, node) for node in starred):
                self.unread(name)
            return
        if isinstance(found.scope, ast.Module):
            if (asked := asked_of(file.held.get(name))) is not None:
                self._put(name, canonical_digest(asked))
                return
        elif birth is not None and birth.itself(name):
            self.read(name, birth.values[name])
            return
        if isinstance(found.scope, _FUNCTIONS) and not found.by:
            self._parameter(name, file, found.scope, birth)
        for binder in found.by:
            if isinstance(binder, ast.Import):
                self._attribute_of(used, file)
            elif isinstance(binder, ast.ImportFrom):
                alias = next(each for each in binder.names if (each.asname or each.name) == name)
                if not self._imported(name, alias.name, file, binder):
                    self._attribute_of(used, file)
            else:
                for part in file.parts(binder):
                    self.trace(name, file, part, birth)
        for changer in file.changers(name) if isinstance(found.scope, ast.Module) else ():
            self.trace(name, file, changer)

    def _imported(self, name: str, there: str, file: _File, node: ast.ImportFrom) -> bool:
        """Read data imported from a module where that module writes it; whether the module holds it at all, any code
        among it, which is not followed."""
        package = file.held.get("__package__") or ""
        try:
            source = importlib.util.resolve_name("." * node.level + (node.module or ""), package)
        except ImportError, ValueError:
            return False  # NOSILENT: a module that cannot be named is marked by the caller, or was never imported
        module = sys.modules.get(source)
        if not _is(module, ModuleType) or there not in _IN_MODULE(module) or _is(_IN_MODULE(module)[there], ModuleType):
            return False
        self._data(name, module, there)
        return True

    def _attribute_of(self, used: ast.Name, file: _File) -> None:
        """Read data named as a module's attribute (``prompts.V2``) where that module writes it."""
        value = file.held.get(used.id)
        node: ast.AST = used
        while _is(value, ModuleType) and isinstance(parent := file.parents.get(node), ast.Attribute):
            if not _is(held := _IN_MODULE(value).get(parent.attr), ModuleType):
                self._data(parent.attr, value, parent.attr)
            value, node = held, parent

    def _data(self, name: str, module: Any, there: str) -> None:
        """A name of another module: a model as what it asks, data as that module writes it, and code not at all."""
        inside = _IN_MODULE(module)
        held = inside.get(there)
        if (asked := asked_of(held)) is not None:
            self._put(name, canonical_digest(asked))
            return
        path = inside.get("__file__")
        if _is(held, FunctionType) or _is(held, type) or inside.get("__name__") in sys.builtin_module_names:
            return
        if type(path) is str and _installed(path):
            return
        written = _written_in(inside)
        file = None if written is None else self._loaded.file(written, inside)
        binders = [] if file is None else file.binders(file.tree).get(there, [])
        if file is None or not binders:
            self.unread(name)
            return
        for binder in binders:
            if isinstance(binder, ast.ImportFrom):
                alias = next(each for each in binder.names if (each.asname or each.name) == there)
                self._imported(name, alias.name, file, binder)
            else:
                for part in file.parts(binder):
                    self.trace(name, file, part)

    # --- what fills a parameter

    def _parameter(self, name: str, file: _File, function: _Function, birth: _Birth | None) -> None:
        """Follow a function's parameter to each argument that can have filled it: at the calls that can have built what
        ``birth`` tells of, else at every call of the function."""
        placed = _parameters(function)
        inside = file.parents.get(function)
        if isinstance(inside, ast.ClassDef) and not any(
            _last_name(each) == "staticmethod" for each in getattr(function, "decorator_list", ())
        ):
            if name in placed[:1]:
                self._itself(name, file, inside, birth)
                return
            placed = placed[1:]
        sites, sure = self._sites(file, [function], birth, placed)
        # *args and **kwargs are filled by the whole call.
        one = name in placed or any(each.arg == name for each in function.args.kwonlyargs)
        default = _defaults(function).get(name)
        for site in sites:
            given = site.given(name, placed) if one else [site.node]
            for each in given:
                self.trace(name, site.file, each)
            if not given and default is not None:
                self.trace(name, file, default)
            elif not given:
                self.unread(name)
        if not (sites and sure):
            self.unread(name)

    def _itself(self, name: str, file: _File, kind: ast.ClassDef, birth: _Birth | None) -> None:
        """A method's first parameter: the object it is held to be, else its class and every call that makes one."""
        if birth is not None and name in birth.values:
            self.read(name, birth.values[name])
            return
        self.trace(name, file, kind)
        sites, sure = self._sites(file, [kind], None, [])
        for site in sites:
            self.trace(name, site.file, site.node)
        if not (sites and sure):
            self.unread(name)

    def _born(self, thing: object, values: Mapping[str, Any]) -> _Birth:
        birth = _Birth(thing, values)
        self._births.append(birth)  # held for the reading, since a piece is told as read by its birth's id
        return birth

    def _as_held(self, name: str, birth: _Birth, file: _File | None) -> None:
        """Read what built a thing of another's code by the statements that hold it, the only ones that are the caller's."""
        holding = self._holding(birth.thing, file)
        for _, where, part in holding:
            self.trace(name, where, part)
        if not holding:
            self.unread(name)

    def _sites(
        self,
        file: _File | None,
        nodes: Sequence[_Defined],
        birth: _Birth | None,
        placed: Sequence[str],
        *,
        partial: bool = False,
    ) -> tuple[list[_Site], bool]:
        """The calls that can have built what ``birth`` tells of from the function or class ``nodes``, or, with none, every
        call of it; and whether these are all there can be, which they are not where the function was also handed on to be
        called out of sight.

        Where a module's name holds the thing, what binds that name is where it was built. Otherwise it is any call whose
        written arguments do not come to something else than it holds, and only the ones that come to exactly that where
        there is one."""
        holding = [] if birth is None else self._holding(birth.thing, file)
        sites: list[_Site] = []
        out_of_sight = False
        uses: list[tuple[_File, ast.expr]] = []
        for node in nodes:
            found = [] if file is None or file.installed else self._uses(file, node)
            uses += found
            for where, use in found:
                site = self._site(where, use, partial, isinstance(node, ast.ClassDef))
                out_of_sight |= site is None
                sites += [] if site is None or site.node is _NOWHERE or site in sites else [site]
        if holding:
            there = [
                site for site in sites if any(site.file is f and f.within(site.node, part) for _, f, part in holding)
            ]
            if not there:
                whole = [_Site(where, part) for _, where, part in holding]
                return whole, file is None or file.installed or self._leads(whole, uses)
            return self._matching(there, file, nodes, birth, placed)[0] or there, True
        matching, exact = self._matching(sites, file, nodes, birth, placed)
        return matching, exact or not out_of_sight

    def _leads(self, sites: Sequence[_Site], uses: Sequence[tuple[_File, ast.expr]]) -> bool:
        """Whether what is written at ``sites``, followed through, comes to a use of what built the thing: a table filled
        out of sight does not."""
        followed = _Reader(self._loaded)
        for site in sites:
            followed.trace(ITSELF, site.file, site.node)
        return any(there is file and file.within(use, node) for file, node in followed._traced for there, use in uses)

    @staticmethod
    def _matching(
        sites: Sequence[_Site],
        file: _File | None,
        nodes: Sequence[_Defined],
        birth: _Birth | None,
        placed: Sequence[str],
    ) -> tuple[list[_Site], bool]:
        """The calls whose written arguments are what ``birth`` holds, and that they are known to be; else those that may
        be, some of what they give being worked out as the program runs."""
        defaults = {k: v for node in nodes if isinstance(node, _FUNCTIONS) for k, v in _defaults(node).items()}
        rebound = {
            name
            for node in nodes
            if file is not None and not isinstance(node, ast.ClassDef)
            for name in file.binders(node)
        }
        exact: list[_Site] = []
        open_to: list[_Site] = []
        held = {} if birth is None else birth.values
        asked_for = [name for name in placed if name in held and name not in rebound]
        for site in sites:
            told, agree = 0, 0
            for name in asked_for if site.call is not None else ():
                given = site.given(name, placed) or ([defaults[name]] if name in defaults else [])
                where = site.file if site.given(name, placed) else file
                try:
                    if len(given) != 1 or not isinstance(given[0], ast.expr) or where is None:
                        raise _Unknown
                    value = where.worked_out(given[0])
                except _Unknown:
                    # Not told by this argument, so the call stays among those that may be, unless its words are not there.
                    told += len(given) == 1 and not _may_come_to(given[0], held[name])
                    continue
                told += 1
                agree += type(value) is type(held[name]) and value == held[name]
            if told > agree:
                continue
            (exact if told and told == len(asked_for) else open_to).append(site)
        return (exact, True) if exact else (open_to, False)

    def _uses(self, home: _File, defined: _Defined) -> list[tuple[_File, ast.expr]]:
        """Every expression that is ``defined`` itself, in its file and in each file that holds something of it: its name,
        a name it was assigned to or a table's item it was put under, and a call of a function that returns it."""
        found: list[tuple[_File, ast.expr]] = [(home, defined)] if isinstance(defined, ast.Lambda) else []
        if not isinstance(defined, ast.Lambda):
            scope = home.parents.get(defined)
            found += [
                (home, each)
                for each in home.names.get(defined.name, [])
                if (bound := home.bound(defined.name, each)) is not None and defined in bound.by
            ]
            method = isinstance(scope, ast.ClassDef)
            if method:
                found += [(home, each) for each in home.attributes.get(defined.name, [])]
            if method or defined in home.binders(home.tree).get(defined.name, []):
                for file in self._loaded.users(home, defined.name):
                    found += self._uses_elsewhere(file, defined.name, method)
        done: set[ast.AST] = set()
        for file, use in found:  # grows as it is read
            if use in done:
                continue
            done.add(use)
            found += self._through(file, use, done)
        return list(dict.fromkeys(found))

    @staticmethod
    def _uses_elsewhere(file: _File, name: str, method: bool) -> Iterator[tuple[_File, ast.expr]]:
        """Where a file of another module names ``name``: as it imported it, by name or with all a module
        holds, or as an attribute of a module it imported."""
        for node, called in file.imports.get(name, []):
            for each in file.names.get(called, []):
                if (bound := file.bound(called, each)) is not None and node in bound.by:
                    yield file, each
        for each in file.names.get(name, []) if "*" in file.imports else ():
            if file.bound(name, each) is None:
                yield file, each
        for whole in file.attributes.get(name, []):
            root = file.bound(_root(whole), whole)
            if method or (root and any(isinstance(each, ast.Import | ast.ImportFrom) for each in root.by)):
                yield file, whole

    def _through(self, file: _File, use: ast.expr, done: set[ast.AST]) -> Iterator[tuple[_File, ast.expr]]:
        """What else is the function, where ``use`` is: the names it is assigned to, and the calls of what returns it."""
        table = False
        for parent, child in file.above(use):
            if isinstance(parent, _CONTAINERS):
                table = True
            elif isinstance(parent, ast.IfExp | ast.BoolOp | ast.Await):
                continue
            elif isinstance(parent, ast.Assign | ast.AnnAssign | ast.NamedExpr) and child is parent.value:
                targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
                for name in _bound_by(*targets):
                    for each in file.names.get(name, []):
                        if (bound := file.bound(name, each)) is None or parent not in bound.by:
                            continue
                        item = file.parents.get(each)
                        if not table:
                            yield file, each
                        elif isinstance(item, ast.Subscript) and item.value is each:
                            yield file, item
                return
            elif isinstance(parent, ast.Return) or (isinstance(parent, ast.Lambda) and child is parent.body):
                function = next(each for each, _ in file.above(child) if isinstance(each, _FUNCTIONS))
                if function not in done:
                    done.add(function)
                    for where, made in self._uses(file, function):
                        call = where.parents.get(made)
                        if isinstance(call, ast.Call) and call.func is made:
                            yield where, call
                return
            else:
                return

    def _site(self, file: _File, use: ast.expr, partial: bool, kind: bool) -> _Site | None:
        """What is done with the function, or with the class where ``kind``, at ``use``: a call of it, or a partial made
        of it; :data:`_NOWHERE` where nothing is built by it; ``None`` where it is handed on, to be called out of
        sight."""
        parent = file.parents.get(use)
        call = parent if isinstance(parent, ast.Call) else None
        nothing = _Site(file, _NOWHERE)
        if call is not None and call.func is not use and call.args[:1] == [use] and self._is_partial(call.func, file):
            return _Site(file, call, call, 1)
        if partial:
            return nothing
        if call is not None and call.func is use:
            return _Site(file, call, call)
        if isinstance(parent, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            return _Site(file, parent) if use in parent.decorator_list else nothing
        if isinstance(parent, ast.Attribute) and not kind:
            return nothing
        if isinstance(parent, ast.Attribute):
            whole: ast.AST = parent
            for above, child in file.above(parent):
                if not isinstance(above, ast.Attribute | ast.Subscript) and not (
                    isinstance(above, ast.Call) and above.func is child
                ):
                    break
                whole = above
            return _Site(file, whole) if isinstance(whole, ast.Call) else nothing
        if call is not None and _last_name(call.func) in ("map", "starmap"):
            return _Site(file, call)
        if call is not None and _last_name(call.func) in _LOOKS:
            return nothing
        for above, child in file.above(use):
            if isinstance(above, ast.arg | ast.Compare | ast.ExceptHandler | ast.Expr) or (
                isinstance(above, ast.FunctionDef | ast.AsyncFunctionDef) and child is above.returns
            ):
                return nothing
            if isinstance(above, ast.AnnAssign) and child is above.annotation:
                return nothing
            if isinstance(above, ast.Assign | ast.AnnAssign | ast.NamedExpr | ast.Return | ast.Lambda):
                return nothing  # followed to where that name, or what returns it, is used (_through)
            if isinstance(above, ast.Call | ast.stmt | ast.arguments):
                return None
        return nothing

    @staticmethod
    def _is_partial(func: ast.expr, file: _File) -> bool:
        return _last_name(func) == "partial" or (
            isinstance(func, ast.Name) and file.held.get(func.id) is functools.partial
        )


def _may_come_to(node: ast.AST, value: Any) -> bool:
    """Whether an expression worked out in part as the program runs can have come to a value: an f-string only to a text
    that holds its written words in their order, and anything else to any."""
    if not isinstance(node, ast.JoinedStr):
        return True
    words = [str(each.value) for each in node.values if isinstance(each, ast.Constant)]
    return _is(value, str) and re.search(".*".join(map(re.escape, words)), value, re.DOTALL) is not None


def _names(key: str, node: ast.AST) -> bool:
    """Whether a piece of source sets, declares or spells an attribute's name."""
    return any(
        (isinstance(each, ast.Attribute) and each.attr == key and not isinstance(each.ctx, ast.Load))
        or (isinstance(each, ast.Name) and each.id == key and not isinstance(each.ctx, ast.Load))
        or (isinstance(each, ast.Constant) and each.value == key)
        or (isinstance(each, ast.keyword | ast.FunctionDef | ast.AsyncFunctionDef) and _spelled(each) == key)
        for each in ast.walk(node)
    )


def _calls(node: ast.AST, function: str) -> bool:
    """Whether a statement calls a function of the file by its name."""
    return any(isinstance(each, ast.Call) and _last_name(each.func) == function for each in ast.walk(node))


def _spelled(node: ast.keyword | ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    return node.arg if isinstance(node, ast.keyword) else node.name


#: The node of a site at which nothing is built.
_NOWHERE = ast.Pass()


__all__ = ["ITSELF", "NOT_READ", "Loaded", "asked_of", "pieces_moved", "pieces_of", "pieces_unread"]
