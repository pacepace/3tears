"""What a runner's or a grader's code is, read from its files as written and never from what a process holds.

:class:`Reading` records two things of a function, to which :mod:`.continuation` holds a later run:

- **its pieces**, an edit to which is certain to be one to it: its definition (for a function made inside another, that
  one; for an object, its class), and each statement of the same file that it reaches by name;
- **the files it may depend on past those**: for what another call built (a closure, a partial, an object, a wrapper),
  its own, the one its eval is written in, and what those import; for any other function, what the statements it reaches
  import, and those of its file, and of the one its eval is written in, that may change what it reads.

No value is followed, which files count is read from import statements, never from what is loaded, and installed code is
not followed. A comment moves nothing. A text under a credential's name is left out: a weak one's digest gives it away.
"""

from __future__ import annotations

import ast
import copy
import functools
import inspect
import io
import os
import re
import symtable
import sys
import sysconfig
import tokenize
from collections.abc import Iterable, Iterator, Sequence, Set
from pathlib import Path
from types import CodeType, FunctionType, MethodType
from typing import Any

from threetears.evals.schema.hashing import canonical_digest

#: The piece of a function's code that is the function itself, among the names it uses.
ITSELF = ""

#: How a name ends that says the text bound to it is a credential; and how one does that is a model's, and is none.
_CREDENTIALS = ("password", "passwd", "passphrase", "secret", "credential", "credentials", "authorization", "token")
_KEYS = tuple(kind + key for kind in ("api", "access", "secret", "private", "auth") for key in ("key", "_key"))
_NO_CREDENTIALS = tuple(f"{kind}_token" for kind in ("stop", "start", "end", "bos", "eos", "pad", "sep"))

#: Where installed code is: the standard library, the installed packages and their commands, and this package.
_FOLDERS = [sysconfig.get_path(kind) for kind in ("stdlib", "platstdlib", "purelib", "platlib", "scripts")]
_FOLDERS += sys.modules["threetears.evals"].__path__
_INSTALLED = ("<frozen", *_FOLDERS, *(str(Path(each).resolve()) for each in _FOLDERS))

#: A statement that is the whole of what it binds: a definition, an import of one name, or a value put in a name. A
#: block may hold other statements, ``T["v1"] = ...`` is a part of ``T``, and every ``import a.b`` shares ``a``.
_WHOLE = re.compile(r"@|(async )?def |class |import ([^.\s]+|\S+ as \w+)$|from .* import [^*]+$|\w+(: .+?)? \W?\W?= ")

_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_IMPORTS = (ast.Import, ast.ImportFrom)
_NO_WORDS = (tokenize.COMMENT, tokenize.NL)
_TEXTS = (tokenize.STRING, tokenize.FSTRING_MIDDLE, tokenize.TSTRING_MIDDLE)

type _Bindings = dict[str, list[ast.stmt]]


def written_in() -> tuple[str, ...]:
    """The caller's own files that the call now running comes from, by name alone, out to the module being run: where an
    eval is written, and so where what it is given was built or imported. None where one is no file, as at a prompt."""
    files: list[str] = []
    frame, name = inspect.currentframe(), ""
    while frame is not None and name != "<module>":
        if not _installed(path := frame.f_code.co_filename):
            files, name = [*files, os.path.abspath(path)], frame.f_code.co_name
        frame = frame.f_back
    return tuple(dict.fromkeys(files)) if all(map(os.path.isfile, files)) else ()


def _installed(path: str) -> bool:
    return path.startswith(_INSTALLED) or "site-packages" in path


def _tokens(text: str) -> list[tuple[int, str]]:
    """A text's words, each after its kind, comments and blank lines left out."""
    return [each[:2] for each in tokenize.generate_tokens(io.StringIO(text).readline) if each[0] not in _NO_WORDS]


def _digest(tokens: Sequence[tuple[int, str]]) -> str:
    """A digest of some code's words, each text bound to a credential's name left out."""
    words = [word for _, word in tokens]
    for at, word in enumerate(words):
        if word == "=" or word == ":":
            name = words[at - 2 if words[at - 1] == "]" else at - 1].strip("\"'").lower()  # headers["authorization"] =
            if name.endswith((*_CREDENTIALS, *_KEYS)) and not name.endswith(_NO_CREDENTIALS):
                depth = 0
                for on in range(at + 1, len(words)):
                    depth += (words[on] in "([{") - (words[on] in ")]}")
                    if depth < 0 or tokens[on][0] == tokenize.NEWLINE or (depth == 0 and words[on] == ","):
                        break
                    if tokens[on][0] in _TEXTS:
                        words[on] = "a credential"
    return canonical_digest("\0".join(words))[:16]


def _digest_of(nodes: Iterable[ast.AST]) -> str:
    return _digest(_tokens("\n".join(ast.unparse(each) for each in nodes)))


@functools.lru_cache(maxsize=4096)
def _skimmed(text: str) -> tuple[str, tuple[ast.stmt, ...]]:
    """A file's digest, and its import statements, wherever in it they stand."""
    tokens = _tokens(text)
    code = " ".join([word for kind, word in tokens if kind not in _TEXTS])
    statements = map(str.lstrip, code.replace(" : ", "\n").replace(" ; ", "\n").split("\n"))
    imports = [each for each in statements if each.startswith(("from ", "import "))]
    return _digest(tokens), tuple(ast.parse("\n".join(imports)).body)


@functools.lru_cache(maxsize=4096)
def _names(node: ast.AST) -> tuple[frozenset[str], tuple[str, ...]]:
    """The names some code takes from the module it is in, by Python's own rules of scope; and those it binds there,
    declares ``global``, or, where it is no definition, sets an item or an attribute of."""

    def taken(table: symtable.SymbolTable) -> set[str]:
        in_function = table.get_type() == "function"
        read = [each for each in table.get_symbols() if each.is_referenced() and (each.is_global() or not in_function)]
        return {each.get_name() for each in read}.union(*map(taken, table.get_children()))

    # It is read on its own, where no function encloses it for ``nonlocal`` to name or ``await`` to stand in.
    text = re.sub(r"(?m)^( *)nonlocal [\w, ]+$", r"\1pass", re.sub(r"\b(?:await|async) ", "", ast.unparse(node)))
    table = symtable.symtable(text, "", "exec")
    binds = (symtable.Symbol.is_assigned, symtable.Symbol.is_imported, symtable.Symbol.is_declared_global)
    bound = [each.get_name() for each in table.get_symbols() if any(bind(each) for bind in binds)]
    for each in () if isinstance(node, _DEFINITIONS) else ast.walk(node):
        if isinstance(each, ast.Attribute | ast.Subscript) and not isinstance(each.ctx, ast.Load):
            bound.append(_root(each))
    return frozenset(taken(table)), tuple(dict.fromkeys(filter(None, bound)))


def _root(node: ast.AST) -> str:
    """The name an expression starts from: ``a`` for ``await a.b["c"].d()``; else empty."""
    while isinstance(node, ast.Attribute | ast.Subscript | ast.Call | ast.Await):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node.id if isinstance(node, ast.Name) else ""


def _by_name(statements: Iterable[ast.stmt]) -> dict[str, str]:
    """A digest of the statements that bind each name, in the order they are written; those that bind none, as one."""
    named: dict[str, list[ast.stmt]] = {}
    for each in statements:
        for name in _names(each)[1] or ("",):
            named.setdefault(name, []).append(each)
    return {name: _digest_of(held) for name, held in named.items()}


def _reached(names: Iterable[str], *bindings: _Bindings) -> dict[str, list[ast.stmt]]:
    """The statements that bind each of ``names``, and each name those use, and so on."""
    found: dict[str, list[ast.stmt]] = {}
    waiting = [*names]
    while waiting:
        if (name := waiting.pop()) not in found:
            found[name] = [each for binding in bindings for each in binding.get(name, ())]
            waiting += [used for each in found[name] for used in _names(each)[0]]
    return {name: found[name] for name in sorted(found) if found[name]}


def _bindings(body: Iterable[ast.stmt]) -> tuple[_Bindings, _Bindings]:
    """Some statements by the names each binds, an import by each name alone, since one imported beside it is no edit to
    it: first those that are the whole of what they bind, then those an edit to which may be none to the name."""
    whole: _Bindings = {}
    others: _Bindings = {}
    for each in body:
        for part in [copy.replace(each, names=[one]) for one in each.names] if isinstance(each, _IMPORTS) else [each]:
            text = ast.unparse(part)
            for name in _names(part)[1] or (("*",) if text.endswith(" import *") else ()):
                is_whole = _WHOLE.match(text) and getattr(part, "name", name) == name
                (whole if is_whole else others).setdefault(name, []).append(part)
    return whole, others


@functools.lru_cache(maxsize=64)
def _parsed(text: str) -> tuple[list[ast.stmt], _Bindings, _Bindings]:
    """A file's statements, and those that bind its names (:func:`_bindings`): one cache, so each is one object."""
    body = ast.parse(text).body
    return body, *_bindings(body)


def _sets_up(node: ast.AST) -> bool:
    """Whether a statement imports what a program may set something up on: anything past Python's own library, or ``os``."""
    if not isinstance(node, _IMPORTS):
        return False
    whole = (node.module or "") if isinstance(node, ast.ImportFrom) else node.names[0].name
    level = node.level if isinstance(node, ast.ImportFrom) else 0
    return bool(level) or (top := whole.partition(".")[0]) == "os" or top not in sys.stdlib_module_names


def _effects(
    body: Iterable[ast.stmt], values: Set[str], far: bool, launched: ast.AST, *bound: _Bindings
) -> Iterator[ast.stmt]:
    """What a file runs that may change what the function in ``launched`` reads, with what it uses: what calls something
    and names one of ``values``; and, for a function that reads anything ``far``, a call for no result and a value set
    that reach an import past Python's own library, ``os`` aside, whose environment is a setting: to shuffle the cases,
    check them or set up a log reaches no function. What starts an eval is looked through, to the functions it calls, else a case added would edit all.
    """
    met: set[ast.AST] = set()
    for statements, names in (queue := [(body, bound)]):
        for each in statements:
            decorators = getattr(each, "decorator_list", None)
            if decorators == []:  # a definition alone, which runs nothing
                continue
            code = ast.Expr(ast.List([ast.Call(one, [], []) for one in decorators])) if decorators else each
            nodes, (used, sets) = [*ast.walk(code)], _names(code)
            calls = {_root(node.func) for node in nodes if isinstance(node, ast.Call)}
            behind = _reached(used, *names)
            held = dict.fromkeys(node for found in behind.values() for node in found)
            named = values and calls and values & {*used, *_reached(calls, *names)}
            taken = [f"{getattr(one, 'module', '')}.{one.names[0].name}" for one in held if isinstance(one, _IMPORTS)]
            ours = "threetears.evals" in " ".join(taken)
            if ours or (launched in held and not named):
                called = [node for name in calls for node in behind.get(name, ()) if isinstance(node, _DEFINITIONS)]
                inside = [node for node in ast.iter_child_nodes(code) if isinstance(node, ast.stmt)]
                inside += [ast.Expr(item.context_expr) for item in getattr(code, "items", ())]
                inside += [node for one in called if one not in met for node in one.body]
                met.update(called)
                queue.append((inside, (*names, *_bindings(inside))))
                continue
            done = [node.value for node in nodes if isinstance(node, ast.Expr)]
            done += [node.context_expr for node in nodes if isinstance(node, ast.withitem)]
            on = {*sets, *map(_root, done)}
            if any(isinstance(node, _IMPORTS) for name in on for node in behind.get(name, ())):
                on |= calls  # asyncio.run(start()) calls start
            if named or (far and any(_sets_up(node) for held in _reached(on, *names).values() for node in held)):
                yield from (each, *held)


def _definition(function: Any) -> tuple[str, int, str, CodeType | None, bool]:
    """Where a runner is written, its file, its first line, its name there and its code, and whether a call built it: it
    is a partial, an object, a wrapper (``functools.wraps``) or a function made inside another."""
    built = False
    while not isinstance(function, type | FunctionType) or "__wrapped__" in vars(function):
        if isinstance(function, MethodType):
            owner = function.__self__  # a class, whose own method no call built, or an object
            function, built = (owner, built) if isinstance(owner, type) else (type(owner), True)
        else:
            wrapped = inspect.getattr_static(function, "__wrapped__", None)
            inner = function.func if isinstance(function, functools.partial) else wrapped
            function, built = inner if callable(inner) else type(function), True
    if code := getattr(function, "__code__", None):
        path, line, name = code.co_filename, code.co_firstlineno, code.co_qualname
    else:
        path = getattr(sys.modules.get(function.__module__), "__file__", None) or ""
        line, name = vars(function).get("__firstlineno__", 0), function.__qualname__
    return path, line, name, code, built or "<locals>" in name


def _on_its_line(found: Sequence[ast.AST], code: CodeType | None) -> Sequence[ast.AST]:
    """Which of the lambdas of one line ``code`` is, by the columns it runs from: the innermost whose body holds them all.
    Every one of them where Python was told to keep no columns."""
    ran = []
    for line, end, at, to in code.co_positions() if code else ():
        if line is not None and end is not None and at is not None and to is not None and (line, at) != (end, to):
            ran.append(((line, at), (end, to)))

    def holds(body: ast.expr) -> bool:
        first, last = (body.lineno, body.col_offset), (body.end_lineno or 0, body.end_col_offset or 0)
        return all(first <= start and stop <= last for start, stop in ran)

    held = [each for each in found if isinstance(each, ast.Lambda) and holds(each.body)]
    return held[-1:] if ran and held else found


@functools.lru_cache(maxsize=4096)
def _label(path: str) -> str:
    """What a file is called on any machine: its path from the outermost package it is in."""
    top = next(each for each in Path(path).parents if not (each / "__init__.py").is_file())
    return Path(path).relative_to(top).as_posix()


class Reading:
    """One run's look at the code of its runners and graders, for an eval ``written_in`` those files
    (:func:`written_in`): each file is read once, and parsed only where this process has not parsed that text before."""

    def __init__(self, written_in: Sequence[str] = ()) -> None:
        self._written_in = written_in
        self._text = functools.cache(lambda path: Path(path).read_text("utf-8-sig", "replace") + "\n")
        self._found = functools.cache(self._find)

    def of(self, function: object) -> dict[str, dict[str, Any]] | None:
        """What is recorded of ``function``'s code: a digest of each of its ``pieces`` by name, :data:`ITSELF` the
        function, and of each of the ``files`` it may depend on past those, by the names it binds where told apart.

        :return: The record; ``None`` where the definition, or for what a call built the file of its eval, is not found.
        :raises OSError: A file that is not there, as at a prompt. One that no longer parses raises as its parser does.
        """
        path, line, name, code, built = _definition(function)
        if built and not self._written_in:
            return None
        if _installed(path):
            return {"pieces": {}, "files": self._followed(self._written_in if built else [])}
        text = self._text(path := os.path.abspath(path))
        top = next((each for each in _parsed(text)[0] if line <= (each.end_lineno or 0)), ast.Pass())
        found: Sequence[ast.AST] = [
            node
            for node in ast.walk(top)
            if isinstance(node, (*_DEFINITIONS, ast.Lambda))
            if getattr(node, "name", "<lambda>") == name.rpartition(".")[2]
            if line == min(part.lineno for part in (node, *getattr(node, "decorator_list", ())))
        ]
        if not found:
            return None
        found = _on_its_line(found, code) if len(found) > 1 else found
        # Two lambdas that nothing tells apart are neither certain to be the one edited, nor said to be.
        itself = found[0] if len(found) == 1 else ast.Pass()
        names = _names(itself)[0]
        if "<locals>" in name:  # what the functions around it bind is not the module's
            named = [each for each in ast.walk(top) if not isinstance(getattr(each, "ctx", None), ast.Load)]
            names -= {getattr(each, part, None) for each in named for part in ("arg", "id", "name", "asname")}
        certain = {name: held for name, held in _reached(names, _parsed(text)[1]).items() if held != [itself]}
        pieces = {name: _digest_of(held) for name, held in certain.items()}
        pieces |= {ITSELF: _digest_of([itself])} if len(found) == 1 else {}
        if built or len(found) > 1:
            return {"pieces": pieces, "files": self._followed([path, *self._written_in])}
        known = {itself, *(each for held in certain.values() for each in held)}
        return {"pieces": pieces, "files": self._past(path, names, top, known)}

    def _past(self, path: str, names: Iterable[str], itself: ast.AST, known: Set[ast.AST]) -> dict[str, dict[str, str]]:
        """What a function no call built may depend on past the statements ``known`` to be its own: the files these
        import; in its own, what else binds a name it uses and what may change what it reads (:func:`_effects`); and in
        the one its eval stands in, what sets something up there: a setting it reads may be made beside the eval. The
        files that launch that one are left out, since a script and a test that start one eval are no edit to it."""
        body, *bound = _parsed(self._text(path))
        reached = [(name, each) for name, held in _reached([*names, "*"], *bound).items() for each in held]
        values = {  # what may be changed where it is: no text, number, definition or installed import
            name
            for name, each in reached
            if self._files_of(each, path) or not isinstance(each, (*_IMPORTS, *_DEFINITIONS))
            if not isinstance(getattr(each, "value", None), ast.Constant | ast.JoinedStr)
        }
        far = any(isinstance(each, _IMPORTS) or getattr(each, "name", name) != name for name, each in reached)
        read = dict.fromkeys([*(each for _, each in reached), *_effects(body, values, far, itself, *bound)])
        own = {path: [each for each in read if each not in known]}
        far = bool(reached) or any(isinstance(node, _IMPORTS) for each in known for node in ast.walk(each))
        for other in self._written_in[:1] if far else ():
            if other != path:
                body, *bound = _parsed(self._text(other))
                own[other] = [*dict.fromkeys(_effects(body, frozenset(), far, itself, *bound))]
        statements = [(each, path) for each in known] + [(each, file) for file, held in own.items() for each in held]
        nodes = [(node, file) for each, file in statements for node in ast.walk(each) if isinstance(node, _IMPORTS)]
        files = self._followed([], [found for node, file in nodes for found in self._files_of(node, file)])
        for file, held in own.items():
            files[_label(file)] = files.get(_label(file), {}) | _by_name(held)
        return files

    def _followed(self, whole: Sequence[str], others: Sequence[str] = ()) -> dict[str, dict[str, str]]:
        """A digest of each of ``whole`` by the names it binds, of each of ``others``, and of all that those import."""
        files: dict[str, dict[str, str]] = {}
        met = dict.fromkeys([*whole, *others])
        for path in (queue := [*met]):  # grows as it is read
            digest, imports = _skimmed(self._text(path))
            held = files.setdefault(_label(path), {})
            for name, each in (_by_name(_parsed(self._text(path))[0]) if path in whole else {ITSELF: digest}).items():
                # Two files of one name are one entry, which an edit to either moves.
                held[name] = each if held.get(name, each) == each else canonical_digest([held[name], each])[:16]
            more = dict.fromkeys(file for each in imports for file in self._files_of(each, path) if file not in met)
            queue += more
            met |= more
        return files

    def _files_of(self, node: ast.AST, path: str) -> list[str]:
        """The caller's own files that an import statement of the file at ``path`` runs; none for any other node."""
        if not isinstance(node, _IMPORTS):
            return []
        module = f"{node.module or ''}." if isinstance(node, ast.ImportFrom) else ""
        here = str(Path(path).parents[node.level - 1]) if isinstance(node, ast.ImportFrom) and node.level else ""
        wanted = [tuple(f"{module}{alias.name}".strip(".").split(".")) for alias in node.names]
        return [file for names in wanted for file in self._found(names, here)[0] if not _installed(file)]

    def _find(self, names: tuple[str, ...], here: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """The files that importing a dotted name runs, each package's on the way and the module's, and the folders of
        the last where it is a package: from the folder ``here``, or for none as Python finds it, importing nothing."""
        if not names:
            return tuple(filter(os.path.isfile, [os.path.join(here, "__init__.py")])), (here,)
        if not here and len(names) == 1:
            spec = next((spec for each in sys.meta_path if (spec := each.find_spec(names[0], None))), None)
            file = (spec.origin,) if spec and spec.origin and spec.origin.endswith(".py") else ()
            return file, tuple(spec.submodule_search_locations or ()) if spec else ()
        files, folders = self._found(names[:-1], here)
        inside = [os.path.join(folder, names[-1]) for folder in folders]
        for each in inside:
            if os.path.isfile(package := os.path.join(each, "__init__.py")):
                return (*files, package), (each,)
            if os.path.isfile(module := f"{each}.py"):
                return (*files, module), ()
        return files, tuple(filter(os.path.isdir, inside))


__all__ = ["ITSELF", "Reading", "written_in"]
