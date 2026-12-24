"""What an arm ran and what graded it, as far as the package can tell: what each run records of it, and what moved.

A comparison run again under its name reads the cases it ran as they ran (:mod:`threetears.evals.quick.continuation`),
which is right only while each arm is the version that answered them. So every run a comparison launches records, on its
own payload, what its arm was (:func:`record_of`):

- **a** :meth:`Model.prompt <threetears.evals.providers.Model.prompt>` **runner**: everything it sends, whole, since the
  package holds it (the template, the system message, the answer's schema, the model and its settings);
- **a** :class:`~threetears.evals.quick.logged.Log`: a digest of the outputs its cases were graded on;
- **a plain function**: a digest of each piece of its code the package can read (its source, and what it uses of its own
  file and of what it was built with), which is less than all it depends on, so a change found is a fact and none found
  is no promise.

What grades it is recorded alike: a judge's model by what it asks, and a function, or a tool the runner acts through, by
its code. A function that writes what a judge is shown is recorded apart (:func:`shown_record`), since an edit to it is
an edit to what the judge is asked.

**Only what is written in a file is read, never what a process holds.** A name of the function's file is read as the
statement that binds it, so a key taken from the environment, a run id or the hour a file was imported is never an edit.
A value a function or an object was built with is read only where it is written out, in the call that built it or in the
file. A text bound to a name that says it is a credential (``PASSWORD``, ``api_key=``) is left out of every digest.
"""

from __future__ import annotations

import ast
import copy
import functools
import inspect
import re
import sys
import textwrap
from collections.abc import Iterable, Iterator, Mapping, Sequence
from types import FunctionType, MethodType
from typing import Any

from threetears.evals.quick.answer import Answer
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.schema.models import EvalRun

log = get_logger(__name__)

#: Where a run carries what its arm ran and what graded it, on its ``host_payload``.
RAN_KEY = "ran"

#: The piece of a function's code that is the function itself, among the constants and helpers it names.
ITSELF = ""

#: What opens the digest of a value a function or an object was built with. Whether such a value can be read depends on
#: how it was given, so one that only one of two records holds is no change (:func:`pieces_moved`).
_BUILT_WITH = "built with "

#: A name that says the text bound to it is a credential. A model's stop token is none.
_CREDENTIAL = re.compile(
    r"(?:passw(?:or)?d|passphrase|secret|credentials?|authorization|(?:api|access|secret|private|auth)_?key"
    r"|(?<!stop_)(?<!start_)(?<!end_)(?<!bos_)(?<!eos_)(?<!pad_)(?<!sep_)token)$",
    re.IGNORECASE,
)


def asked_of(value: object) -> dict[str, Any] | None:
    """What a ``Model.prompt`` runner or a ``Model`` states it sends (its ``asked``); ``None`` for anything else, a
    function wrapped around such a runner (``functools.wraps`` copies its attributes) among them."""
    asked = None if hasattr(value, "__wrapped__") else getattr(value, "asked", None)
    return asked if isinstance(asked, dict) else None


def record_of(answerer: object) -> dict[str, Any]:
    """What a run records of what answered or graded it: ``{"asked": ...}`` for a ``Model.prompt`` runner or a judge's
    ``Model``, else ``{"code": ...}``, ``None`` where its source cannot be read."""
    asked = asked_of(answerer)
    return {"code": _code_digests(answerer)} if asked is None else {"asked": asked}


def shown_record(function: object) -> dict[str, Any]:
    """What a run records of a function that writes what a judge is shown (its ``case_material``): ``{"shown": ...}``, its
    code as :func:`record_of` reads a function's, ``None`` where its source cannot be read. Apart from a grader's code,
    since what a judge is shown decides its verdicts as its rubric does: an edit to it is another judge."""
    return {"shown": _code_digests(function)}


def log_record(outputs: Mapping[str, Sequence[Answer]], cases: Iterable[str], k: int) -> dict[str, Any]:
    """What a run records of a log's outputs: a digest of the ones its ``cases`` are graded on, the first ``k`` of
    each, so an output logged for a case added later moves nothing."""
    graded = {
        case: [[each.value, each.model, each.served_model, each.cost_usd] for each in outputs.get(case, ())[:k]]
        for case in cases
    }
    return {"logged": canonical_digest(graded)}


def ran_payload(ran: Mapping[str, Any]) -> dict[str, Any]:
    """What a run carries on its ``host_payload`` of what its arm ran and what graded it, under this module's key."""
    return {RAN_KEY: dict(ran)}


def ran_of(run: EvalRun) -> Any:
    """What a stored run recorded of what it ran (:func:`ran_payload`); ``None`` for a run stored before runs did."""
    return (run.host_payload or {}).get(RAN_KEY)


def _code_digests(function: object) -> dict[str, str] | None:
    """A digest of each piece of ``function``'s code the package can read, by name; ``None`` where its own source cannot be
    read, which is never a reason not to run it.

    Read: the function's own source (:data:`ITSELF`), the constants, classes and helpers of its own file it names, at any
    depth, each as the statement that binds it, and the plain values and functions it was built with (a factory's
    arguments, a ``functools.partial``'s), a value only where it is written out. A source is digested as parsed, so a
    comment or a reformatting moves nothing, while a docstring, which a runner may send, does. Not read: another module's
    code, a file it opens, a value worked out as the program ran, or a list, a dict or an object it was built with, which
    a run may itself change.
    """
    reader = _Reader()
    try:
        reader.function(ITSELF, function)
    except Exception as exc:
        contain(exc, log=log, what="reading a runner's or a grader's code failed; it is recorded as not known")
        return None
    return reader.pieces if ITSELF in reader.pieces else None


def _plain(value: object) -> bool:
    """Whether a value is one nothing can change in place: a text, a number, or a tuple of them."""
    return (
        all(map(_plain, value))
        if isinstance(value, tuple)
        else value is None or isinstance(value, str | bytes | int | float)
    )


def _among(value: object, written: Sequence[Any]) -> bool:
    """Whether a plain value is one of those written out, a tuple where its every member is."""
    if isinstance(value, tuple):
        return all(_among(each, written) for each in value)
    return any(type(each) is type(value) and each == value for each in written)


def _named_in(nodes: Iterable[ast.AST]) -> list[str]:
    return list(dict.fromkeys(n.id for node in nodes for n in ast.walk(node) if isinstance(n, ast.Name)))


def _last_name(node: ast.AST | None) -> str:
    """The last name of what an expression names: ``c`` for ``a.b.c``, and the text of a dict's key; else empty."""
    match node:
        case ast.Name(id=name) | ast.Attribute(attr=name) | ast.Constant(value=str(name)):
            return name
        case _:
            return ""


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
        case ast.arguments():
            given = [*node.posonlyargs, *node.args]
            yield from zip((each.arg for each in given[len(given) - len(node.defaults) :]), node.defaults, strict=True)
            named = zip(node.kwonlyargs, node.kw_defaults, strict=True)
            yield from ((each.arg, default) for each, default in named if default is not None)


def _source(node: ast.AST) -> str:
    """A node as source, laid out one way, each text bound to a credential's name left out."""
    kept = copy.deepcopy(node)
    for each in ast.walk(kept):
        for name, value in _bound_in(each):
            if _CREDENTIAL.search(name):
                for part in ast.walk(value):
                    if isinstance(part, ast.Constant) and isinstance(part.value, str | bytes):
                        part.value = "a credential"
    return ast.unparse(kept)


def _opens_at(node: ast.stmt | ast.expr) -> int:
    """The line a function's or a class's definition opens on, its decorators included."""
    decorators: list[ast.expr] = getattr(node, "decorator_list", [])
    return min([node.lineno, *(each.lineno for each in decorators)])


class _File:
    """A file as parsed: what binds a name in it, and which values it writes out."""

    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree

    def binding(self, name: str) -> list[ast.stmt]:
        """The statements of the module itself that bind ``name``, inside its ``if`` and ``try`` blocks too."""

        def statements(body: Iterable[ast.AST]) -> Iterator[ast.stmt]:
            for each in body:
                if isinstance(each, ast.stmt):
                    yield each
                if not isinstance(each, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.expr):
                    yield from statements(ast.iter_child_nodes(each))

        found = []
        for each in statements(self.tree.body):
            targets: Sequence[ast.AST] = (
                each.targets
                if isinstance(each, ast.Assign)
                else [each.target]
                if isinstance(each, ast.AnnAssign | ast.AugAssign)
                else []
            )
            if name in _named_in(targets) or getattr(each, "name", None) == name:
                found.append(each)
        return found

    def written(self, node: ast.expr, following: frozenset[str] = frozenset()) -> list[Any]:
        """The plain values an expression can hold that are written out in this file: a literal, a name bound to one
        wherever the file binds it, one of a list's or a dict's, texts joined, and a text dedented or stripped. Empty for
        anything worked out as the program runs, or chosen between, or for a name bound to several."""
        match node:
            case ast.Constant(value=value):
                return [value]
            case ast.Name(id=name) if name not in following:
                each_way = [self.written(value, following | {name}) for value in self._values_of(name)]
                return each_way[0] if len({repr(way) for way in each_way}) == 1 else []
            case ast.List(elts=held) | ast.Tuple(elts=held) | ast.Set(elts=held) | ast.Dict(values=held):
                return [value for each in held for value in self.written(each, following)]
            case (
                ast.Subscript(value=held)
                | ast.Call(func=ast.Attribute(value=held, attr="items" | "values"), args=[], keywords=[])
            ):
                return self.written(held, following)
            case ast.BinOp(left=left, op=ast.Add(), right=right):
                ends = self.written(right, following)
                return [a + b for a in self.written(left, following) for b in ends if type(a) is type(b) is str]
            case ast.Call(func=ast.Attribute(value=held, attr="strip"), args=[], keywords=[]) if texts := [
                each for each in self.written(held, following) if isinstance(each, str)
            ]:
                return [each.strip() for each in texts]
            case ast.Call(func=func, args=[held], keywords=[]) if _last_name(func) == "dedent":
                return [textwrap.dedent(each) for each in self.written(held, following) if isinstance(each, str)]
            case _:
                return []

    def _values_of(self, name: str) -> list[ast.expr]:
        """What each binding of ``name`` in the file, at any depth, gives it: a loop's, the values it runs over."""
        found: list[ast.expr] = []
        for node in ast.walk(self.tree):
            match node:
                case ast.Assign(targets=targets, value=value) if name in _named_in(targets):
                    found.append(value)
                case ast.AnnAssign(target=ast.Name(id=bound), value=ast.expr() as value) if bound == name:
                    found.append(value)
                case ast.NamedExpr(target=ast.Name(id=bound), value=value) if bound == name:
                    found.append(value)
                case ast.AugAssign(target=ast.Name(id=bound)) if bound == name:
                    found.append(node.target)  # its value is another at each step: written nowhere
                case ast.For() | ast.AsyncFor() | ast.comprehension() if name in _named_in([node.target]):
                    found.append(node.iter)
        return found

    def given_to(self, called: str) -> list[Any]:
        """The plain values written out in this file as an argument of a call to ``called``, or as a default of the
        function of that name, a credential's left out."""
        found: list[ast.expr] = []
        for node in ast.walk(self.tree):
            match node:
                case ast.Call(func=func, args=args, keywords=keywords) if _last_name(func) == called:
                    found += [*args, *(each.value for each in keywords if not _CREDENTIAL.search(each.arg or ""))]
                case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) if name == called:
                    found += [value for given, value in _bound_in(node.args) if not _CREDENTIAL.search(given)]
        return [value for each in found for value in self.written(each)]


class _Reader:
    """One function's code, read piece by piece into :attr:`pieces`."""

    def __init__(self) -> None:
        self.pieces: dict[str, str] = {}
        self._seen: set[int | tuple[int, str]] = set()
        self._files: dict[str, _File | None] = {}

    def _put(self, name: str, content: object, *, built_with: bool = False) -> None:
        digest = f"{_BUILT_WITH if built_with else ''}{canonical_digest(content)[:16]}"
        given, number = name, 2
        while self.pieces.get(name, digest) != digest:
            name, number = f"{given} ({number})", number + 1
        self.pieces[name] = digest

    def function(self, name: str, given: object) -> None:
        """Read a callable under ``name``, and what it names and was built with."""
        if id(given) in self._seen:
            return
        self._seen.add(id(given))
        if (asked := asked_of(given)) is not None:
            self._put(name, asked)
        elif isinstance(given, functools.partial):
            self.function(name, given.func)
            if name in self.pieces:
                # Which arguments it fixes is written code, whether or not each one's value can be read.
                self.pieces[name] = canonical_digest([self.pieces[name], len(given.args), [*given.keywords]])[:16]
            written = [
                value
                for file in self._files_naming(getattr(given.func, "__name__", ""), given.func)
                for value in file.given_to("partial")
            ]
            for key, value in [*((f"argument {n}", v) for n, v in enumerate(given.args, 1)), *given.keywords.items()]:
                self._built_with(key, value, written)
        elif isinstance(given, MethodType):
            self._object(name, given.__self__)
            self.function(name, given.__func__)
        elif isinstance(given, FunctionType):
            self._written(name, given)
        elif (wrapped := getattr(given, "__wrapped__", None)) is not None:
            self.function(name, wrapped)
        else:
            self._object(name, given)

    def _file_of(self, thing: Any) -> _File | None:
        """The file a function, a class or a module was written in, parsed; ``None`` where there is none to read, or it
        cannot be parsed."""
        try:
            path = inspect.getsourcefile(thing) or inspect.getfile(thing)
            if path not in self._files:
                self._files[path] = _File(ast.parse("".join(inspect.findsource(thing)[0])))
        except OSError, TypeError, SyntaxError, ValueError, RecursionError:
            return None  # NOSILENT: with no source to read its code is recorded as not known, which the print says
        return self._files[path]

    def _files_naming(self, name: str, thing: object) -> list[_File]:
        """The file ``thing`` was written in, then each loaded module's that holds it as ``name``: where a call of it can
        be."""
        holding = [
            module for module in list(sys.modules.values()) if getattr(module, "__dict__", {}).get(name) is thing
        ]
        home = self._class_file(thing) if isinstance(thing, type) else self._file_of(thing)
        return list(dict.fromkeys(file for file in [home, *map(self._file_of, holding)] if file is not None))

    def _class_file(self, given: type) -> _File | None:
        """The file a class was written in: a method's, which knows its own, else its module's."""
        own = [
            each
            for each in vars(given).values()
            if isinstance(each, FunctionType) and each.__qualname__.startswith(f"{given.__qualname__}.")
        ]
        return next((file for file in map(self._file_of, own) if file is not None), None) or self._file_of(given)

    def _object(self, name: str, given: object) -> None:
        """An object with a method that is called: its class as written, and the texts it was built with, where they are
        written out in a call that builds one, and the models it holds. Its numbers are left out, since a run may count
        in them, and so is a text it came to hold as it ran."""
        kind = type(given)
        file = self._class_file(kind)
        nodes = [
            node
            for node in ([] if file is None else ast.walk(file.tree))
            if isinstance(node, ast.ClassDef)
            and node.name == kind.__name__
            and _opens_at(node) == getattr(kind, "__firstlineno__", None)
        ]
        if not nodes:
            return
        self._put(name, [_source(node) for node in nodes])
        written = [value for each in self._files_naming(kind.__name__, kind) for value in each.given_to(kind.__name__)]
        for key, value in getattr(given, "__dict__", {}).items():
            if isinstance(value, str) or asked_of(value) is not None:
                self._built_with(key, value, written)

    def _built_with(self, name: str, value: object, written: Sequence[Any]) -> None:
        """A value a function or an object was built with: a function, a model, or a plain value among the ``written``."""
        if asked_of(value) is not None:
            self._put(name, asked_of(value), built_with=True)
        elif isinstance(value, FunctionType | MethodType | functools.partial):
            self.function(name, value)
        elif _plain(value) and not _CREDENTIAL.search(name) and _among(value, written):
            self._put(name, repr(value), built_with=True)

    def _written(self, name: str, function: FunctionType) -> None:
        """A function written in Python: its source, each name of its file it uses, and what it closes over."""
        code = function.__code__
        file = self._file_of(function) or _File(ast.Module([], []))
        nodes = [
            node
            for node in ast.walk(file.tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda)
            and getattr(node, "name", "<lambda>") == code.co_name
            and _opens_at(node) == code.co_firstlineno
        ]
        if nodes:
            # Two lambdas on one line are not told apart, so a change to either is one to both.
            self._put(name, [_source(node) for node in nodes])
        rebound = {n for node in nodes for sub in ast.walk(node) if isinstance(sub, ast.Nonlocal) for n in sub.names}
        # The function it was defined in, whose calls give it what it closes over.
        within = function.__qualname__.rpartition(".<locals>.")[0].rpartition(".")[2]
        factory = function.__globals__.get(within)
        calling = self._files_naming(within, factory) if within and callable(factory) else []
        given = [value for each in dict.fromkeys([file, *calling]) for value in each.given_to(within)] if within else []
        for key, cell in zip(code.co_freevars, function.__closure__ or (), strict=True):
            try:
                held = cell.cell_contents
            except ValueError:
                continue  # NOSILENT: a name its enclosing function has not bound yet holds nothing to read
            if key not in rebound:
                self._built_with(key, held, [*given, *file.written(ast.Name(key))])
        if within:
            defaults = [
                value for node in nodes for _, default in _bound_in(node.args) for value in file.written(default)
            ]
            for parameter in inspect.signature(function, follow_wrapped=False).parameters.values():
                if parameter.default is not inspect.Parameter.empty:
                    self._built_with(parameter.name, parameter.default, defaults)
        for node in nodes:
            body = node.body if isinstance(node.body, list) else [node.body]
            outside = [node.args, *getattr(node, "decorator_list", [])]
            for named in _named_in(outside) + [n for n in _named_in(body) if n not in code.co_varnames]:
                self._of_the_file(named, function.__globals__, file)

    def _of_the_file(self, name: str, held: Mapping[str, Any], file: _File) -> None:
        """A name of the function's own file: a helper or a model as itself, and anything else by the statements that bind
        it, with the names those use, never by its value, which another process may hold otherwise. An import is another
        file's."""
        if name not in held or (id(held), name) in self._seen:
            return
        self._seen.add((id(held), name))
        value = held[name]
        if asked_of(value) is not None or (isinstance(value, FunctionType) and value.__globals__ is held):
            self.function(name, value)
        elif binding := file.binding(name):
            self._put(name, [_source(statement) for statement in binding])
            for used in _named_in(binding):
                self._of_the_file(used, held, file)


#: What each part of what a ``Model.prompt`` runner sends is called where it changed.
_ASKED_WORDS = {
    "template": "prompt",
    "system": "system message",
    "schema": "answer schema",
    "model": "model",
    "settings": "model settings",
}


def what_moved(then: Mapping[str, Any], now: Mapping[str, Any]) -> str | None:
    """What of a runner, or of a judge's model, moved between two records of it, in words, where the package holds what it is; ``None`` where
    nothing did, or where both are a function's code (:func:`pieces_moved`). What a judge is shown moved where the code
    that writes it did."""
    if then == now or ("code" in then and "code" in now):
        return None
    if "shown" in then and "shown" in now:
        known = then["shown"] is not None and now["shown"] is not None
        return "code" if known and pieces_moved(then["shown"], now["shown"]) else None
    if "asked" in then and "asked" in now:
        was, is_now = then["asked"], now["asked"]
        return listed([word for part, word in _ASKED_WORDS.items() if was.get(part) != is_now.get(part)] or ["prompt"])
    return "logged outputs" if "logged" in then and "logged" in now else "runner"


def pieces_moved(then: Mapping[str, str], now: Mapping[str, str]) -> list[str]:
    """The pieces of a function's code that changed, appeared or went between two readings, by name. A value it was built
    with that only one of them could read is no change."""
    return [
        name
        for name in dict.fromkeys([*now, *then])
        if (was := then.get(name)) != (is_now := now.get(name))
        and not (was is None and is_now is not None and is_now.startswith(_BUILT_WITH))
        and not (is_now is None and was is not None and was.startswith(_BUILT_WITH))
    ]


def listed(words: Sequence[str]) -> str:
    """``a``, ``a and b``, ``a, b and c``."""
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


__all__ = [
    "ITSELF",
    "asked_of",
    "listed",
    "log_record",
    "pieces_moved",
    "ran_of",
    "ran_payload",
    "record_of",
    "shown_record",
    "what_moved",
]
