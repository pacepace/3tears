"""enforcement: every setting 3tears reads from the environment is named ``THREETEARS_...``.

Owner ruling, 2026-12-23 (relayed): 3tears defines its settings and reads them only under ``THREETEARS_`` names. A
setting with a foreign or missing prefix is a 3tears setting with the wrong name, and it gets a clean rename with no
fallback to the old name. The variables 3tears reads that belong to someone else (a library, a tool, the OS) are in
:data:`THIRD_PARTY`, each with why it is not 3tears'.

**What is walked.** Every python file under the repository, from the filesystem, so a new tree is walked by default:
every package's ``src`` and ``tests``, ``packages/scrape/sidecar``, ``scripts``, ``docker``, ``docs``, the examples.
Left out, each named in :data:`_UNWALKED` with why: directories whose name starts with ``.`` (tool state: worktrees,
caches) and the build and cache directories every enforcement walk skips. Not ``git ls-files``, because a test pool
runs on a shipped tree that has no ``.git``. A file is a test file when a directory on its path is ``tests``, or it is
``conftest.py`` or ``test_*.py``; every other file is held to the ``src`` rules below.

**What counts as a read:**

- ``os.environ.get(N)``, ``os.environ[N]``, ``os.environ.setdefault(N)``, ``N in os.environ`` and ``os.getenv(N)``,
  with ``os``, ``environ`` and ``getenv`` under any name an import gives them (``from os import getenv as g``);
- the same through a name bound to the environment or a copy of it, by an assignment, annotated or not
  (``source = os.environ if env is None else env``, ``env: Mapping[str, str] = os.environ``,
  ``merged = dict(os.environ)``), through a parameter named ``environ``, and through any parameter that a call in the
  same file hands the environment (``_int(source, "RETENTION_DAILY", 7)`` with ``source`` the environment);
- a call of a :data:`PASS_THROUGH_READERS` function (``resolve_mode``, which reads a gate's mode), by the name it is
  handed;
- in ``src`` files: the default of a parameter or class field whose name ends in ``env_var`` or ``_env`` (a gate's
  ``mode_env_var``, a hook's ``dsn_env``), an argument so named, and a module constant whose name ends in ``_ENV``,
  ``_ENV_VAR`` or ``_ENV_PREFIX``, since each is a variable's name a later read takes or a child is handed.

``N`` is resolved through string literals, module constants (in the file, or imported from a walked ``src`` module)
and f-strings; one whose leading text resolves to ``THREETEARS_`` passes whatever follows. A read in a ``src`` file
whose name cannot be resolved is a reader of a name it is handed: it is listed in :data:`PASS_THROUGH_READERS` with
the reason. A test may read a name it is handed without listing it.

**Known limits**, each beyond what one file's syntax can show: a parameter handed the environment only by a call in
another module is not seen as the environment (the module constant rule still catches a foreign prefix built in);
shell scripts, Dockerfiles, compose files and CI YAML are not walked, because nothing parses them as python;
removing a variable (``os.environ.pop``) and writing one into a child's environment are not reads.

:func:`test_the_walker_flags_every_shape_it_claims` holds the walker to each shape above.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from threetears.enforcement.common.ast_helpers import iter_python_files
from threetears.enforcement.common.scan_cache import file_facts

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PREFIX = "THREETEARS_"

#: what the walk leaves out beyond the build and cache directories ``iter_python_files`` skips, and why
_UNWALKED: dict[str, str] = {
    ".*": "a directory whose name starts with '.': tool state (.claude worktrees, .cache, .prawduct), never shipped",
}

#: variables 3tears reads or names that are not 3tears' settings, and why each is someone else's
THIRD_PARTY: dict[str, str] = {
    # the Claude CLI's and its SDK's own variables, read or set for the CLI the provider starts
    "CLAUDE_CODE_OAUTH_TOKEN": "the Claude CLI's subscription token, named by the CLI",
    "CLAUDE_CODE_EFFORT_LEVEL": "the Claude CLI's effort, set in the CLI's environment",
    "CLAUDE_CODE_MAX_RETRIES": "the Claude CLI's retry count, set in the CLI's environment",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "the Claude CLI's output cap, set in the CLI's environment",
    "MAX_STRUCTURED_OUTPUT_RETRIES": "the Claude CLI's structured-answer attempts, set in the CLI's environment",
    # what Claude Code tells the programs it starts, and where it keeps its own files
    "CLAUDE_CODE_ENTRYPOINT": "how the Claude Code session was started, set by Claude Code",
    "CLAUDE_CODE_SESSION_ID": "the Claude Code session's id, set by Claude Code",
    "CLAUDE_CONFIG_DIR": "where Claude Code keeps its settings and records, named by Claude Code",
    "CLAUDE_PID": "the Claude Code process a hook is of, set by Claude Code",
    "CLAUDE_PLUGIN_ROOT": "where the plugin that started the program lies, set by Claude Code",
    "CLAUDE_PROJECT_DIR": "the folder the Claude Code session is in, set by Claude Code",
    # libraries a pool worker bounds before they load
    "OPENBLAS_NUM_THREADS": "OpenBLAS's thread count",
    "OMP_NUM_THREADS": "OpenMP's thread count, which sizes Arrow's CPU pool",
    "ARROW_IO_THREADS": "Arrow's I/O pool size",
    # the network stack, the OS, the toolchain and CI
    "HTTPS_PROXY": "the HTTP proxy every HTTP client honours",
    "https_proxy": "the lower-case spelling of HTTPS_PROXY, honoured by the same clients",
    "OPENAI_PROXY": "langchain-openai's proxy for ChatOpenAI (from_env('OPENAI_PROXY')), read as ChatOpenAI reads it",
    "PGOPTIONS": "libpq's server options, merged into the restore tool's environment",
    "PATH": "the OS's executable search path",
    "PYTHONPATH": "the interpreter's module search path",
    "XDG_CACHE_HOME": "the XDG base directory for caches",
    "CI": "set by every CI provider (GitHub Actions among them) to say a run is in CI",
    "PYTEST_XDIST_WORKER": "set by pytest-xdist in each worker process",
    # provider API keys, each named by its provider
    "ANTHROPIC_API_KEY": "Anthropic's API key, named by Anthropic",
    "TAVILY_API_KEY": "Tavily's API key, named by Tavily",
}

#: functions in ``src`` that read a variable whose name they are handed, by ``(repo-relative file, function)``:
#: the parameter that carries the name, whose resolvable arguments are held to the rule (``None``: no caller hands
#: one by that name), and why the name is not one this file can spell
PASS_THROUGH_READERS: dict[tuple[str, str], tuple[str | None, str]] = {
    ("packages/enforcement/src/threetears/enforcement/common/modes.py", "resolve_mode"): (
        "env_var",
        "a gate's mode, under the name its config's mode_env_var gives",
    ),
    ("packages/agent/tools/src/threetears/agent/tools/config.py", "_env_float"): (
        "name",
        "a tool pod's numeric setting, under the name its caller gives",
    ),
    ("packages/agent/tools/src/threetears/agent/tools/config.py", "_env_positive_float"): (
        "name",
        "a tool pod's numeric setting, under the name its caller gives",
    ),
    ("packages/core/src/threetears/core/processes.py", "_at_most"): (
        "variable",
        "a native library's thread count, bounded in a pool worker",
    ),
    ("packages/core/src/threetears/core/security/secret_refs.py", "_resolve_env"): (
        None,
        "an env://NAME secret reference: the operator names the variable",
    ),
    ("packages/numbers/src/threetears/numbers/_token.py", "resolve_caller_token"): (
        None,
        "an env://NAME token reference: the operator names the variable",
    ),
    ("packages/core/src/threetears/core/testing/services.py", "_direct_to"): (
        None,
        "NO_PROXY and no_proxy, the proxy bypass list every HTTP client honours, by a loop over both",
    ),
    ("packages/mcp/src/threetears/mcp/auth.py", "identify"): (
        None,
        "the admin user id, under the user_id_env_var its constructor is given",
    ),
    ("packages/mcp/src/threetears/mcp/http_client.py", "from_env"): (
        None,
        "the API's address and admin login, under the *_env_var names it is given",
    ),
    ("packages/evals/src/threetears/evals/providers/model.py", "_keys_from_environment"): (
        None,
        "a provider's API key (ANTHROPIC_API_KEY, OPENROUTER_API_KEY), named by the provider, and its fallbacks",
    ),
    ("packages/evals/src/threetears/evals/providers/wire.py", "fallback_key_variables"): (
        None,
        "the fallback keys an operator lists by their variables' names",
    ),
    ("packages/evals/onramp/campaign.py", "live_refusal"): (
        None,
        "a key's fallback list, named by wire.fallback_list_variable, whose _FALLBACKS_ENV_PREFIX this walk holds",
    ),
    ("packages/evals/src/threetears/evals/harness/writer_turns.py", "at"): (
        None,
        "the provider's API key, <PROVIDER>_API_KEY, named by the provider",
    ),
    ("packages/evals/src/threetears/evals/harness/writer_turns.py", "_sessions"): (
        None,
        "the provider's API key, <PROVIDER>_API_KEY, named by the provider",
    ),
    ("packages/evals/scripts/generate_reference.py", "command_help"): (
        None,
        "COLUMNS, NO_COLOR, FORCE_COLOR and PYTHON_COLORS, the terminal's and the interpreter's, saved by a loop over them",
    ),
    ("packages/evals/src/threetears/evals/harness/writer_eval.py", "_recorded_before"): (
        None,
        "the routed provider's API key, named by the provider",
    ),
}


#: one piece of a name's spelling: ``("lit", text)``, ``("name", identifier)``, or ``("?", "")`` for a piece that
#: is neither (an attribute, a call, a subscript)
_Piece = tuple[str, str]
_Spelling = tuple[_Piece, ...]
_Function = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True, slots=True)
class Read:
    """One place a variable's name is read, handed to a reader or given as a name a later read takes."""

    path: str
    line: int
    what: str
    name: str | None
    """the name it resolves to, ``THREETEARS_EVALS_*`` when only its leading text does; ``None`` when nothing does"""
    function: str | None
    """the function it sits in, ``None`` at module level or for a given name"""


@dataclass(frozen=True, slots=True)
class _Site:
    """A :class:`Read` before its name is resolved: what one file alone can say."""

    line: int
    what: str
    spelling: _Spelling
    function: str | None


@dataclass(frozen=True, slots=True)
class _FileFacts:
    """One file's facts, kept in the scan cache by its bytes."""

    constants: tuple[tuple[str, str], ...]
    """its top-level names bound to a string"""
    imports: tuple[tuple[str, str, str], ...]
    """``(local name, module, name)`` for each ``from module import name``"""
    reads: tuple[_Site, ...]
    given: tuple[_Site, ...]
    """``*env_var`` / ``*_env`` defaults and arguments, and ``*_ENV`` constants"""
    handed: tuple[_Site, ...]
    """calls of a :data:`PASS_THROUGH_READERS` function, with the name each hands it"""


def _walked_files() -> list[Path]:
    """Every python file the walk reads: the whole tree, less :data:`_UNWALKED`."""
    return [
        path
        for path in iter_python_files(_REPO_ROOT)
        if not any(part.startswith(".") for part in path.relative_to(_REPO_ROOT).parts[:-1])
    ]


def _is_test_file(path: Path) -> bool:
    """Whether ``path`` is a test file: under a ``tests`` directory, or ``conftest.py`` / ``test_*.py``."""
    parts = path.relative_to(_REPO_ROOT).parts
    return "tests" in parts[:-1] or path.name == "conftest.py" or path.name.startswith("test_")


def _source_files() -> list[Path]:
    """Every walked file held to the ``src`` rules."""
    return [path for path in _walked_files() if not _is_test_file(path)]


def _test_files() -> list[Path]:
    """Every walked test file."""
    return [path for path in _walked_files() if _is_test_file(path)]


def _spelling(node: ast.expr) -> _Spelling:
    """How ``node`` spells a name, piece by piece: a literal, a bare name, an f-string or a ``+`` of them."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return (("lit", node.value),)
    if isinstance(node, ast.Name):
        return (("name", node.id),)
    if isinstance(node, ast.JoinedStr):
        return tuple(
            piece
            for part in node.values
            for piece in _spelling(part.value if isinstance(part, ast.FormattedValue) else part)
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _spelling(node.left) + _spelling(node.right)
    return (("?", ""),)


def _resolve(spelling: _Spelling, names: dict[str, str]) -> str | None:
    """The text a spelling resolves to under ``names``: whole, or its leading text and ``*`` where a piece does not
    resolve; ``None`` when no text leads."""
    text = ""
    for kind, value in spelling:
        if kind == "lit":
            text += value
        elif kind == "name" and value in names:
            text += names[value]
        else:
            return f"{text}*" if text else None
    return text


@dataclass(frozen=True, slots=True)
class _OsNames:
    """What one file calls ``os``'s environment and ``getenv``, under every name its imports give them."""

    environ: frozenset[str]
    """bare names bound to ``os.environ`` (``environ``, and an alias of it)"""
    getenv: frozenset[str]
    """bare names bound to ``os.getenv``"""

    @classmethod
    def of(cls, tree: ast.Module) -> _OsNames:
        environ, getenv = {"environ"}, {"getenv"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "os":
                for alias in node.names:
                    if alias.name == "environ":
                        environ.add(alias.asname or alias.name)
                    elif alias.name == "getenv":
                        getenv.add(alias.asname or alias.name)
        return cls(environ=frozenset(environ), getenv=frozenset(getenv))


def _is_os_environ(node: ast.expr) -> bool:
    """``<module>.environ``: ``os.environ`` under any name ``os`` is imported as."""
    return isinstance(node, ast.Attribute) and node.attr == "environ" and isinstance(node.value, ast.Name)


def _is_environ_value(node: ast.expr, environ: frozenset[str] = frozenset()) -> bool:
    """Whether ``node`` evaluates to the environment, or a copy of it: ``os.environ``, a name bound to it, a choice
    between it and something else (``os.environ if env is None else env``), ``dict(...)`` or ``.copy()`` of one, or
    a dict spreading one."""
    if _is_os_environ(node):
        return True
    if isinstance(node, ast.Name):
        return node.id in environ
    if isinstance(node, ast.IfExp):
        return _is_environ_value(node.body, environ) or _is_environ_value(node.orelse, environ)
    if isinstance(node, ast.BoolOp):
        return any(_is_environ_value(value, environ) for value in node.values)
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id == "dict" and node.args:
            return _is_environ_value(node.args[0], environ)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "copy" and not node.args:
            return _is_environ_value(node.func.value, environ)
    if isinstance(node, ast.Dict):
        return any(key is None and _is_environ_value(value, environ) for key, value in zip(node.keys, node.values))
    return False


def _scope_nodes(body: list[ast.stmt]) -> Iterator[ast.AST]:
    """Every node of one scope's body, never entering a nested function, lambda or class."""
    pending: list[ast.AST] = list(body)
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            pending.extend(ast.iter_child_nodes(node))


def _params(function: _Function) -> list[str]:
    """A function's parameter names, positional ones first, in order."""
    args = function.args
    return [arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)]


def _environ_names(body: list[ast.stmt], params: frozenset[str], environ: frozenset[str]) -> frozenset[str]:
    """The names one scope binds to the environment: a parameter named ``environ``, a parameter a call hands it
    (``params``), and a local assigned it or a copy of it, annotated or not."""
    names = set(environ) | set(params)
    for node in _scope_nodes(body):
        if isinstance(node, ast.Assign):
            targets, value = list(node.targets), node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if _is_environ_value(value, frozenset(names)):
            names.update(target.id for target in targets if isinstance(target, ast.Name))
    return frozenset(names)


def _scopes(tree: ast.Module) -> Iterator[tuple[_Function | None, list[ast.stmt]]]:
    """The module's body and every function's, each with the function it is (``None`` for the module)."""
    yield None, tree.body
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node, node.body


def _environ_params(tree: ast.Module, base: frozenset[str]) -> dict[str, frozenset[str]]:
    """Each function's parameters that a call in this file hands the environment, by function name, to a fixed point:
    ``_int(source, ...)`` where ``source`` is the environment makes ``_int``'s ``source`` the environment too."""
    functions: dict[str, list[_Function]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.setdefault(node.name, []).append(node)
    marked: dict[str, set[str]] = {}
    grew = True
    while grew:
        grew = False
        for function, body in _scopes(tree):
            own = frozenset(marked.get(function.name, ())) if function is not None else frozenset()
            if function is not None:
                own |= frozenset(_params(function)) & {"environ"}
            environ = _environ_names(body, own, base)
            for call in _scope_nodes(body):
                if not isinstance(call, ast.Call):
                    continue
                name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", None)
                for target in functions.get(name or "", []):
                    positional = [arg.arg for arg in (*target.args.posonlyargs, *target.args.args)]
                    if isinstance(call.func, ast.Attribute) and positional[:1] in (["self"], ["cls"]):
                        positional = positional[1:]
                    handed = [
                        *(param for param, arg in zip(positional, call.args) if _is_environ_value(arg, environ)),
                        *(kw.arg for kw in call.keywords if kw.arg and _is_environ_value(kw.value, environ)),
                    ]
                    for param in handed:
                        if param not in marked.setdefault(target.name, set()):
                            marked[target.name].add(param)
                            grew = True
    return {name: frozenset(params) for name, params in marked.items()}


@dataclass(frozen=True, slots=True)
class _Reader:
    """Finds the reads in one file."""

    os_names: _OsNames
    environ_params: dict[str, frozenset[str]]

    def read_of(self, node: ast.AST, environ: frozenset[str]) -> tuple[str, ast.expr] | None:
        """``(what, the name's expression)`` when ``node`` reads a variable."""
        if isinstance(node, ast.Call) and node.args:
            func = node.func
            if (isinstance(func, ast.Attribute) and func.attr == "getenv") or (
                isinstance(func, ast.Name) and func.id in self.os_names.getenv
            ):
                return "getenv", node.args[0]
            if isinstance(func, ast.Attribute) and func.attr in {"get", "setdefault"}:
                if _is_environ_value(func.value, environ):
                    return f"environ.{func.attr}", node.args[0]
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Load)
            and _is_environ_value(node.value, environ)
        ):
            return "environ[]", node.slice
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            if _is_environ_value(node.comparators[0], environ):
                return "in environ", node.left
        return None

    def reads_in(self, body: list[ast.stmt], function: str | None, environ: frozenset[str]) -> Iterator[_Site]:
        """The reads in one scope's body, and in every function nested in it."""
        environ = _environ_names(body, frozenset(), environ)
        pending: list[ast.AST] = list(body)
        while pending:
            node = pending.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                params = frozenset(_params(node))
                pending.extend((*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)))
                handed = (params & {"environ"}) | self.environ_params.get(node.name, frozenset())
                yield from self.reads_in(node.body, node.name, environ | handed)
                continue
            read = self.read_of(node, environ)
            if read is not None:
                yield _Site(getattr(node, "lineno", 0), read[0], _spelling(read[1]), function)
            pending.extend(ast.iter_child_nodes(node))


def _names_a_variable(name: str) -> bool:
    """Whether a parameter, field or keyword so named carries a variable's name: ``*env_var`` or ``*_env``."""
    return name.endswith(("env_var", "_env"))


def _given_in(tree: ast.Module) -> Iterator[_Site]:
    """Names a later read takes or a child is handed: ``*env_var`` / ``*_env`` defaults and arguments, and ``*_ENV``
    constants."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            positional = [*args.posonlyargs, *args.args]
            pairs = [
                *zip(positional[len(positional) - len(args.defaults) :], args.defaults, strict=True),
                *zip(args.kwonlyargs, args.kw_defaults, strict=True),
            ]
            for arg, default in pairs:
                if default is not None and _names_a_variable(arg.arg):
                    yield _Site(default.lineno, f"default of {node.name}({arg.arg})", _spelling(default), None)
        elif isinstance(node, ast.ClassDef):
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                    if _names_a_variable(stmt.target.id):
                        what = f"default of {node.name}.{stmt.target.id}"
                        yield _Site(stmt.value.lineno, what, _spelling(stmt.value), None)
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg is not None and _names_a_variable(keyword.arg):
                    yield _Site(keyword.value.lineno, f"argument {keyword.arg}=", _spelling(keyword.value), None)
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            names, value = [target.id for target in stmt.targets if isinstance(target, ast.Name)], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            names, value = [stmt.target.id], stmt.value
        else:
            continue
        if isinstance(value, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.Name)):
            for name in names:
                if name.upper().endswith(("_ENV", "_ENV_VAR", "_ENV_PREFIX")):
                    yield _Site(value.lineno, f"constant {name}", _spelling(value), None)


def _handed_in(tree: ast.Module) -> Iterator[_Site]:
    """Calls of a :data:`PASS_THROUGH_READERS` function that hand it a name."""
    by_name = {
        function: parameter for (_path, function), (parameter, _why) in PASS_THROUGH_READERS.items() if parameter
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
        if called in by_name:
            given = [kw.value for kw in node.keywords if kw.arg == by_name[called]] or node.args[:1]
            yield from (_Site(node.lineno, f"{called}()", _spelling(arg), None) for arg in given)


def _file_facts(path: Path, tree: ast.Module) -> _FileFacts:
    """One file's facts: its constants and imports, and every read, given name and handed name in it."""
    constants: dict[str, str] = {}
    imports: list[tuple[str, str, str]] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = [t.id for t in node.targets if isinstance(t, ast.Name)], node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            targets, value = [node.target.id], node.value
        else:
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imports.extend((alias.asname or alias.name, node.module, alias.name) for alias in node.names)
            continue
        # a string, or one spelled from the constants above it (``f"{_ENV_PREFIX}PASSPHRASE"``), resolved whole
        text = (
            _resolve(_spelling(value), constants)
            if isinstance(value, (ast.Constant, ast.JoinedStr, ast.BinOp))
            else None
        )
        if text is not None and not text.endswith("*"):
            constants.update(dict.fromkeys(targets, text))
    os_names = _OsNames.of(tree)
    reader = _Reader(os_names=os_names, environ_params=_environ_params(tree, os_names.environ))
    return _FileFacts(
        constants=tuple(constants.items()),
        imports=tuple(imports),
        reads=tuple(reader.reads_in(tree.body, None, os_names.environ)),
        given=tuple(_given_in(tree)),
        handed=tuple(_handed_in(tree)),
    )


def _module_name(path: Path) -> str | None:
    """The dotted module a ``src`` file is (``threetears.core.x``), or ``None`` outside a ``src`` tree."""
    parts = path.relative_to(_REPO_ROOT).with_suffix("").parts
    if "src" not in parts:
        return None
    inner = list(parts[parts.index("src") + 1 :])
    if inner[-1] == "__init__":
        inner.pop()
    return ".".join(inner)


def _resolved(
    relative: str, fact: _FileFacts, sites: tuple[_Site, ...], exported: dict[str, dict[str, str]]
) -> list[Read]:
    """One file's sites with their names resolved through its constants and those it imports from ``exported``."""
    names = {local: exported[module][name] for local, module, name in fact.imports if name in exported.get(module, {})}
    names.update(fact.constants)
    return [Read(relative, s.line, s.what, _resolve(s.spelling, names), s.function) for s in sites]


@dataclass(frozen=True, slots=True)
class _Found:
    """Every read, given name and handed name, resolved."""

    src_reads: tuple[Read, ...]
    test_reads: tuple[Read, ...]
    given: tuple[Read, ...]
    handed: tuple[Read, ...]


@cache
def _found() -> _Found:
    """The whole walk, resolved: each file's facts (from the scan cache), each name through its file's constants and
    the constants it imports from a walked ``src`` module."""
    sources, tests = _source_files(), _test_files()
    facts = file_facts(_file_facts, [*sources, *tests], root=_REPO_ROOT)
    exported = {module: dict(facts[path].constants) for path in sources if (module := _module_name(path)) is not None}

    def resolved(path: Path, sites: tuple[_Site, ...]) -> list[Read]:
        return _resolved(path.relative_to(_REPO_ROOT).as_posix(), facts[path], sites, exported)

    return _Found(
        src_reads=tuple(read for path in sources for read in resolved(path, facts[path].reads)),
        test_reads=tuple(read for path in tests for read in resolved(path, facts[path].reads)),
        given=tuple(read for path in sources for read in resolved(path, facts[path].given)),
        handed=tuple(read for path in (*sources, *tests) for read in resolved(path, facts[path].handed)),
    )


def _complies(name: str) -> bool:
    """A name resolved whole is ``THREETEARS_...`` or a :data:`THIRD_PARTY` one; one resolved in part leads with
    ``THREETEARS_``."""
    return name.startswith(_PREFIX) or name in THIRD_PARTY


def _offenders(reads: tuple[Read, ...] | list[Read], *, unresolved_needs_listing: bool) -> list[str]:
    offenders: list[str] = []
    for read in reads:
        where = f"{read.path}:{read.line} ({read.what})"
        if read.name is None:
            if unresolved_needs_listing and (read.path, read.function or "") not in PASS_THROUGH_READERS:
                offenders.append(f"{where}: a name that does not resolve, in {read.function or 'module level'}")
        elif not _complies(read.name):
            offenders.append(f"{where}: {read.name}")
    return offenders


def test_the_walk_finds_the_reads() -> None:
    """A walk that found almost nothing would pass every test below."""
    found = _found()
    walked = {path.relative_to(_REPO_ROOT).parts[0] for path in _walked_files()}
    assert {"packages", "scripts", "tests"} <= walked, walked
    assert any("sidecar" in path.parts for path in _source_files()), "the scrape sidecar is walked"
    assert len(_source_files()) > 1000, len(_source_files())
    assert len(found.src_reads) > 80, len(found.src_reads)
    assert len(found.test_reads) > 30, len(found.test_reads)
    assert len(found.given) > 30, len(found.given)
    assert len(found.handed) > 20, len(found.handed)


def test_every_setting_3tears_reads_is_named_threetears() -> None:
    """A variable 3tears reads, or names for a later read, is ``THREETEARS_...`` or a :data:`THIRD_PARTY` one."""
    found = _found()
    offenders = [
        *_offenders(found.src_reads, unresolved_needs_listing=True),
        *_offenders(found.given, unresolved_needs_listing=False),
        *_offenders(found.test_reads, unresolved_needs_listing=False),
    ]
    assert not offenders, (
        "these read a setting that is not named THREETEARS_..., or a name that cannot be resolved:\n  "
        + "\n  ".join(sorted(offenders))
        + "\n\nA setting 3tears defines is named THREETEARS_<AREA>_<NAME> (owner ruling, 2026-12-23): rename it, with "
        "no fallback to the old name. A variable that belongs to a library, a tool or the OS goes in THIRD_PARTY with "
        "why; a function that reads a name it is handed goes in PASS_THROUGH_READERS."
    )


def test_every_pass_through_reader_is_handed_a_threetears_name() -> None:
    """A name handed to a :data:`PASS_THROUGH_READERS` function, where it resolves, is held to the rule."""
    offenders = _offenders(_found().handed, unresolved_needs_listing=False)
    assert not offenders, "\n  ".join(["these hand a reader a setting not named THREETEARS_...:", *sorted(offenders)])


def test_every_third_party_name_is_still_read() -> None:
    """An entry nothing reads any more is a name the list keeps alive for nobody: it goes."""
    found = _found()
    read = {r.name for r in (*found.src_reads, *found.test_reads, *found.given, *found.handed) if r.name is not None}
    stale = sorted(set(THIRD_PARTY) - read)
    assert not stale, f"THIRD_PARTY names nothing reads any more: {stale}"


def test_every_pass_through_reader_exists() -> None:
    """A listed reader that was renamed or removed leaves its entry behind: the entry goes with it."""
    unresolved = {(r.path, r.function or "") for r in _found().src_reads if r.name is None or r.name.endswith("*")}
    stale = sorted(set(PASS_THROUGH_READERS) - unresolved)
    assert not stale, f"PASS_THROUGH_READERS entries that read nothing unresolved: {stale}"


#: one read of each shape the module docstring claims, each on a line marked ``# read``; ``{P}`` is the prefix the
#: names are spelled with, so the same source offends with ``""`` and passes with ``"THREETEARS_"``
_EVERY_SHAPE = """
import os
from collections.abc import Mapping
from os import environ as e
from os import getenv as g
from threetears.planted.names import IMPORTED

from threetears.enforcement.common.modes import resolve_mode

PREFIX_ENV = "{P}PREFIX_"  # read
WHOLE_ENV_VAR = "{P}WHOLE"  # read
CONSTANT = "{P}CONSTANT"


def read_every_shape(x: str, environ: Mapping[str, str]) -> None:
    os.environ.get("{P}GET")  # read
    os.environ["{P}SUBSCRIPT"]  # read
    os.environ.setdefault("{P}SETDEFAULT", "1")  # read
    "{P}IN" in os.environ  # read
    os.getenv("{P}GETENV")  # read
    g("{P}GETENV_ALIAS")  # read
    e.get("{P}ENVIRON_ALIAS")  # read
    environ.get("{P}PARAMETER")  # read
    chosen = os.environ if x else {{}}
    chosen.get("{P}LOCAL_ALIAS")  # read
    annotated: Mapping[str, str] = os.environ
    annotated.get("{P}ANNOTATED_ALIAS")  # read
    copied = dict(os.environ)
    copied.get("{P}COPY")  # read
    os.environ.get(f"{P}FSTRING_{{x}}")  # read
    os.environ.get(CONSTANT)  # read
    os.environ.get(IMPORTED)  # read
    resolve_mode("{P}HANDED")  # read
    read_through(os.environ, "SUFFIX")


def read_through(source: Mapping[str, str], suffix: str) -> str | None:
    return source.get(f"{P}THROUGH_{{suffix}}")  # read


def named_by_default(url_env_var: str = "{P}URL", dsn_env: str = "{P}DSN") -> None:  # read
    pass


class Config:
    mode_env_var: str = "{P}MODE"  # read
"""


def _planted(prefix: str, *, path: str = "packages/planted/src/threetears/planted/shapes.py") -> list[Read]:
    """Every read, given name and handed name the walker finds in :data:`_EVERY_SHAPE` spelled with ``prefix``."""
    tree = ast.parse(_EVERY_SHAPE.format(P=prefix))
    fact = _file_facts(_REPO_ROOT / path, tree)
    exported = {"threetears.planted.names": {"IMPORTED": f"{prefix}IMPORTED"}}
    return [read for sites in (fact.reads, fact.given, fact.handed) for read in _resolved(path, fact, sites, exported)]


def test_the_walker_flags_every_shape_it_claims() -> None:
    """Each shape the docstring lists is flagged when it names a foreign setting, and its THREETEARS_ twin passes: a
    walker that stopped seeing a shape, or a rule that stopped flagging, fails here rather than reading as a clean
    tree."""
    marked = {number for number, line in enumerate(_EVERY_SHAPE.splitlines(), start=1) if line.endswith("# read")}
    named_by_default = next(n for n, line in enumerate(_EVERY_SHAPE.splitlines(), 1) if "def named_by_default" in line)
    offending = _planted("")
    flagged = {read.line for read in offending if read.name is not None and not _complies(read.name)}
    missed = sorted(marked - flagged)
    assert not missed, [_EVERY_SHAPE.splitlines()[n - 1].strip() for n in missed]
    by_default = [read for read in offending if read.line == named_by_default]
    assert {read.name for read in by_default} == {"URL", "DSN"}, by_default
    twin = _planted(_PREFIX)
    assert not [read for read in twin if read.name is not None and not _complies(read.name)], twin
    assert {read.line for read in twin} >= marked, "the twin is walked the same"


def test_an_unresolvable_src_read_outside_the_pass_through_list_is_flagged() -> None:
    """A read whose name the walker cannot spell is refused in ``src`` unless its function is a listed reader."""
    path = "packages/planted/src/threetears/planted/unresolved.py"
    tree = ast.parse("import os\n\n\ndef read(name: str) -> str | None:\n    return os.environ.get(name)\n")
    fact = _file_facts(_REPO_ROOT / path, tree)
    reads = _resolved(path, fact, fact.reads, {})
    assert _offenders(reads, unresolved_needs_listing=True) == [
        f"{path}:5 (environ.get): a name that does not resolve, in read"
    ]
    assert _offenders(reads, unresolved_needs_listing=False) == []
