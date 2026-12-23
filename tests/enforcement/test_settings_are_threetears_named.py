"""enforcement: every setting 3tears reads from the environment is named ``THREETEARS_...``.

Owner ruling, 2026-12-23 (relayed): 3tears defines its settings and reads them only under ``THREETEARS_`` names. A
setting with a foreign or missing prefix is a 3tears setting with the wrong name, and it gets a clean rename with no
fallback to the old name. The variables 3tears reads that belong to someone else (a library, a tool, the OS) are in
:data:`THIRD_PARTY`, each with why it is not 3tears'.

What counts as a read, walked statically over every package's ``src`` and every test tree:

- ``os.environ.get(N)``, ``os.environ[N]``, ``os.environ.setdefault(N)``, ``N in os.environ`` and ``os.getenv(N)``;
  the same through a bare ``environ``, a parameter named ``environ``, or a local bound to the environment or a copy
  of it (``source = os.environ if env is None else env``, ``merged = dict(os.environ)``);
- a call of a :data:`PASS_THROUGH_READERS` function (``resolve_mode``, which reads a gate's mode), by the name it is
  handed;
- in ``src`` only: the default of a parameter or class field whose name ends in ``env_var`` (a gate's
  ``mode_env_var``, a client's ``url_env_var``), an argument so named, and a module constant whose name ends in
  ``_ENV``, ``_ENV_VAR`` or ``_ENV_PREFIX``, since each is a variable's name a later read takes.

``N`` is resolved through string literals, module constants (in the file, or imported from a walked module) and
f-strings; one whose leading text resolves to ``THREETEARS_`` passes whatever follows. A read in ``src`` whose name
cannot be resolved is a reader of a name it is handed: it is listed in :data:`PASS_THROUGH_READERS` with the reason.
A test may read a name it is handed without listing it.

Removing a variable (``os.environ.pop``) and writing one into a child's environment are not reads and are not walked.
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
_SRC_GLOBS = ("packages/*/src", "packages/agent/*/src")
_TEST_GLOBS = ("packages/*/tests", "packages/agent/*/tests", "tests")

#: variables 3tears reads or names that are not 3tears' settings, and why each is someone else's
THIRD_PARTY: dict[str, str] = {
    # the Claude CLI's and its SDK's own variables, read or set for the CLI the provider starts
    "CLAUDE_CODE_OAUTH_TOKEN": "the Claude CLI's subscription token, named by the CLI",
    "CLAUDE_CODE_EFFORT_LEVEL": "the Claude CLI's effort, set in the CLI's environment",
    "CLAUDE_CODE_MAX_RETRIES": "the Claude CLI's retry count, set in the CLI's environment",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "the Claude CLI's output cap, set in the CLI's environment",
    "MAX_STRUCTURED_OUTPUT_RETRIES": "the Claude CLI's structured-answer attempts, set in the CLI's environment",
    "CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK": "the Claude Agent SDK's switch, named by the SDK",
    # libraries a pool worker bounds before they load
    "OPENBLAS_NUM_THREADS": "OpenBLAS's thread count",
    "OMP_NUM_THREADS": "OpenMP's thread count, which sizes Arrow's CPU pool",
    "ARROW_IO_THREADS": "Arrow's I/O pool size",
    # the network stack, the OS, the toolchain and CI
    "HTTPS_PROXY": "the HTTP proxy every HTTP client honours",
    "https_proxy": "the lower-case spelling of HTTPS_PROXY, honoured by the same clients",
    "PGOPTIONS": "libpq's server options, merged into the restore tool's environment",
    "PATH": "the OS's executable search path",
    "PYTHONPATH": "the interpreter's module search path",
    "XDG_CACHE_HOME": "the XDG base directory for caches",
    "CI": "set by every CI provider (GitHub Actions among them) to say a run is in CI",
    "PYTEST_XDIST_WORKER": "set by pytest-xdist in each worker process",
    # provider API keys, each named by its provider
    "ANTHROPIC_API_KEY": "Anthropic's API key, named by Anthropic",
    "TAVILY_API_KEY": "Tavily's API key, named by Tavily",
    # renamed on another branch (fix/nats-key-watch-renewal-handover); the entry goes when that merges
    "FOURTEENAIBOTS_NATS_USER_JWT_TTL_SECONDS": "renamed on fix/nats-key-watch-renewal-handover, not here",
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
    ("packages/evals/src/threetears/evals/harness/writer_turns.py", "at"): (
        None,
        "the provider's API key, <PROVIDER>_API_KEY, named by the provider",
    ),
    ("packages/evals/src/threetears/evals/harness/writer_turns.py", "_sessions"): (
        None,
        "the provider's API key, <PROVIDER>_API_KEY, named by the provider",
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
    """``*env_var`` defaults and arguments, and ``*_ENV`` constants"""
    handed: tuple[_Site, ...]
    """calls of a :data:`PASS_THROUGH_READERS` function, with the name each hands it"""


def _source_files() -> list[Path]:
    """Every python file under each package's ``src``."""
    return [path for glob in _SRC_GLOBS for root in sorted(_REPO_ROOT.glob(glob)) for path in iter_python_files(root)]


def _test_files() -> list[Path]:
    """Every python file under each test tree."""
    return [path for glob in _TEST_GLOBS for root in sorted(_REPO_ROOT.glob(glob)) for path in iter_python_files(root)]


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


def _is_os_environ(node: ast.expr) -> bool:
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


def _environ_names(body: list[ast.stmt], params: frozenset[str]) -> frozenset[str]:
    """The names one scope binds to the environment: a parameter named ``environ``, and a local assigned the
    environment or a copy of it."""
    names = set(params & {"environ"})
    for node in _scope_nodes(body):
        if isinstance(node, ast.Assign) and _is_environ_value(node.value):
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
    return frozenset(names)


def _read_of(node: ast.AST, environ: frozenset[str]) -> tuple[str, ast.expr] | None:
    """``(what, the name's expression)`` when ``node`` reads a variable."""
    if isinstance(node, ast.Call) and node.args:
        func = node.func
        if (isinstance(func, ast.Attribute) and func.attr == "getenv") or (
            isinstance(func, ast.Name) and func.id == "getenv"
        ):
            return "getenv", node.args[0]
        if isinstance(func, ast.Attribute) and func.attr in {"get", "setdefault"}:
            if _is_environ_value(func.value, environ):
                return f"environ.{func.attr}", node.args[0]
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and _is_environ_value(node.value, environ):
        return "environ[]", node.slice
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)):
        if _is_environ_value(node.comparators[0], environ):
            return "in environ", node.left
    return None


def _reads_in(body: list[ast.stmt], function: str | None, environ: frozenset[str]) -> Iterator[_Site]:
    """The reads in one scope's body, and in every function nested in it."""
    environ = environ | _environ_names(body, frozenset())
    pending: list[ast.AST] = list(body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            params = frozenset(arg.arg for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs))
            pending.extend((*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)))
            yield from _reads_in(node.body, node.name, environ | _environ_names([], params))
            continue
        read = _read_of(node, environ)
        if read is not None:
            yield _Site(getattr(node, "lineno", 0), read[0], _spelling(read[1]), function)
        pending.extend(ast.iter_child_nodes(node))


def _given_in(tree: ast.Module) -> Iterator[_Site]:
    """Names a later read takes: ``*env_var`` defaults and arguments, and ``*_ENV`` constants."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            positional = [*args.posonlyargs, *args.args]
            pairs = [
                *zip(positional[len(positional) - len(args.defaults) :], args.defaults, strict=True),
                *zip(args.kwonlyargs, args.kw_defaults, strict=True),
            ]
            for arg, default in pairs:
                if default is not None and arg.arg.endswith("env_var"):
                    yield _Site(default.lineno, f"default of {node.name}({arg.arg})", _spelling(default), None)
        elif isinstance(node, ast.ClassDef):
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                    if stmt.target.id.endswith("env_var"):
                        what = f"default of {node.name}.{stmt.target.id}"
                        yield _Site(stmt.value.lineno, what, _spelling(stmt.value), None)
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg is not None and keyword.arg.endswith("env_var"):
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
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            constants.update(dict.fromkeys((t.id for t in node.targets if isinstance(t, ast.Name)), node.value.value))
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            constants[node.target.id] = node.value.value
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imports.extend((alias.asname or alias.name, node.module, alias.name) for alias in node.names)
    return _FileFacts(
        constants=tuple(constants.items()),
        imports=tuple(imports),
        reads=tuple(_reads_in(tree.body, None, frozenset({"environ"}))),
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
        fact = facts[path]
        names = {
            local: exported[module][name] for local, module, name in fact.imports if name in exported.get(module, {})
        }
        names.update(fact.constants)
        relative = path.relative_to(_REPO_ROOT).as_posix()
        return [Read(relative, s.line, s.what, _resolve(s.spelling, names), s.function) for s in sites]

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


def _offenders(reads: tuple[Read, ...], *, unresolved_needs_listing: bool) -> list[str]:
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
