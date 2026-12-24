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
its code.
"""

from __future__ import annotations

import ast
import functools
import inspect
import textwrap
from collections.abc import Iterable, Mapping, Sequence
from types import FunctionType, MethodType
from typing import Any

from threetears.evals.quick.answer import Answer
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.schema.models import EvalRun

#: Where a run carries what its arm ran and what graded it, on its ``host_payload``.
RAN_KEY = "ran"

#: The piece of a function's code that is the function itself, among the constants and helpers it names.
ITSELF = ""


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
    """A digest of each piece of ``function``'s code the package can read, by name; ``None`` where its own source cannot be read.

    Read: the function's own source (:data:`ITSELF`), the constants, classes and helpers of its own file it names, at any
    depth, and the plain values and functions it was built with (a factory's arguments, a ``functools.partial``'s). A
    source is digested as parsed, so a comment or a reformatting moves nothing, while a docstring, which a runner may
    send, does. Not read: another module's code, a file it opens, or a list, a dict or an object it was built with,
    which a run may itself change.
    """
    reader = _Reader()
    reader.function(ITSELF, function)
    return reader.pieces if ITSELF in reader.pieces else None


def _plain(value: object) -> bool:
    """Whether a value is one nothing can change in place: a text, a number, or a tuple of them."""
    return (
        all(map(_plain, value))
        if isinstance(value, tuple)
        else value is None or isinstance(value, str | bytes | int | float)
    )


def _named_in(nodes: Iterable[ast.AST]) -> list[str]:
    return list(dict.fromkeys(n.id for node in nodes for n in ast.walk(node) if isinstance(n, ast.Name)))


class _Reader:
    """One function's code, read piece by piece into :attr:`pieces`."""

    def __init__(self) -> None:
        self.pieces: dict[str, str] = {}
        self._seen: set[int | tuple[int, str]] = set()

    def _put(self, name: str, content: object) -> None:
        digest = canonical_digest(content)[:16]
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
            for key, value in [*((f"argument {n}", v) for n, v in enumerate(given.args, 1)), *given.keywords.items()]:
                self._built_with(key, value)
        elif isinstance(given, MethodType):
            self._object(name, given.__self__)
            self.function(name, given.__func__)
        elif isinstance(given, FunctionType):
            self._written(name, given)
        elif (wrapped := getattr(given, "__wrapped__", None)) is not None:
            self.function(name, wrapped)
        else:
            self._object(name, given)

    def _object(self, name: str, given: object) -> None:
        """An object with a method that is called: its class as written, and the texts and models it holds. Its numbers
        are left out, since a run may count in them."""
        try:
            source = inspect.getsource(type(given))
        except OSError, TypeError:
            return  # NOSILENT: with no source of its own its code is recorded as not known, which the print says
        self._put(name, ast.unparse(ast.parse(textwrap.dedent(source))))
        for key, value in getattr(given, "__dict__", {}).items():
            if isinstance(value, str) or asked_of(value) is not None:
                self._built_with(key, value)

    def _built_with(self, name: str, value: object) -> None:
        """A value a function was built with: read where it is plain, a function, or a model."""
        if _plain(value):
            self._put(name, repr(value))
        elif isinstance(value, FunctionType | MethodType | functools.partial) or asked_of(value) is not None:
            self.function(name, value)

    def _written(self, name: str, function: FunctionType) -> None:
        """A function written in Python: its source, each name of its file it uses, and what it closes over."""
        code = function.__code__
        try:
            tree = ast.parse("".join(inspect.findsource(function)[0]))
        except OSError, TypeError, SyntaxError:
            tree = ast.Module([], [])
        nodes = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda)
            and getattr(node, "name", "<lambda>") == code.co_name
            and min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))]) == code.co_firstlineno
        ]
        if nodes:
            # Two lambdas on one line are not told apart, so a change to either is one to both.
            self._put(name, [ast.unparse(node) for node in nodes])
        rebound = {n for node in nodes for sub in ast.walk(node) if isinstance(sub, ast.Nonlocal) for n in sub.names}
        for key, cell in zip(code.co_freevars, function.__closure__ or (), strict=True):
            try:
                held = cell.cell_contents
            except ValueError:
                continue  # NOSILENT: a name its enclosing function has not bound yet holds nothing to read
            if key not in rebound:
                self._built_with(key, held)
        if function.__closure__ or "<locals>" in function.__qualname__:
            parameters = inspect.signature(function).parameters.values()
            for parameter in parameters:
                if parameter.default is not inspect.Parameter.empty:
                    self._built_with(parameter.name, parameter.default)
        for node in nodes:
            body = node.body if isinstance(node.body, list) else [node.body]
            around = [node.args, *getattr(node, "decorator_list", [])]
            for named in _named_in(around) + [n for n in _named_in(body) if n not in code.co_varnames]:
                self._of_the_file(named, function.__globals__, tree)

    def _of_the_file(self, name: str, held: Mapping[str, Any], tree: ast.Module) -> None:
        """A name of the function's own file: a text by its value, a helper or a model as itself, and anything else by
        the statement that binds it, with the names that statement uses. An import is another file's."""
        if name not in held or (id(held), name) in self._seen:
            return
        self._seen.add((id(held), name))
        value = held[name]
        if isinstance(value, str):
            self._put(name, value)
        elif asked_of(value) is not None or (isinstance(value, FunctionType) and value.__globals__ is held):
            self.function(name, value)
        else:
            for statement in tree.body:
                targets: Sequence[ast.AST] = (
                    statement.targets
                    if isinstance(statement, ast.Assign)
                    else [statement.target]
                    if isinstance(statement, ast.AnnAssign)
                    else []
                )
                if name in _named_in(targets) or getattr(statement, "name", None) == name:
                    self._put(name, ast.unparse(statement))
                    for used in _named_in([statement]):
                        self._of_the_file(used, held, tree)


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
    nothing did, or where both are a function's code (:func:`pieces_moved`)."""
    if then == now or ("code" in then and "code" in now):
        return None
    if "asked" in then and "asked" in now:
        was, is_now = then["asked"], now["asked"]
        return listed([word for part, word in _ASKED_WORDS.items() if was.get(part) != is_now.get(part)] or ["prompt"])
    return "logged outputs" if "logged" in then and "logged" in now else "runner"


def pieces_moved(then: Mapping[str, str], now: Mapping[str, str]) -> list[str]:
    """The pieces of a function's code that changed, appeared or went between two readings, by name."""
    return [name for name in dict.fromkeys([*now, *then]) if then.get(name) != now.get(name)]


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
    "what_moved",
]
