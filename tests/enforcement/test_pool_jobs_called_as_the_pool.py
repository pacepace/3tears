"""enforcement: a test calls a ``ProcessWorkers`` job through ``as_the_pool``, never bare.

A ``ProcessWorkers`` pool holds a job to plain data: its arguments and its answer are refused unless plain
(``process_workers.require_plain``). A test that calls the job directly skips that check, so a job handed an object
(a ``RecordSpec`` given to ``copy_key_work.merged_job``) passed every such test and raised on every pass of the
follower (2026-12-05). ``as_the_pool(job, *args)`` (``packages/core/tests/copy_workers_support.py``) calls it under the
pool's own check, in and out.

**The rule.** In any python file of a test tree, a job is never called (``job(...)``, ``module.job(...)``) and never
handed to another callable (``asyncio.to_thread(job, ...)``, ``functools.partial(job, ...)``), except as the first
argument of ``as_the_pool(...)`` or of a pool's ``run`` / ``run_costed`` / ``run_each`` / ``run_each_costed``.
Naming it otherwise (``job.__name__``, a comparison) is not a call and is left alone.

**The jobs are read from ``src``, never listed by hand.** A job is a module-level function of a package's ``src``
that is the first argument of a ``run`` / ``run_costed`` / ``run_each`` / ``run_each_costed`` call there, or that is
handed, one hop up, to a function or method that forwards one of its parameters as that first argument
(``delta_list._costed(workers, costs, job, ...)``, ``FileSets``' run of a set's job, ``search.extract._cpu``).
A ``SharedArrowPool`` job is left out: its first parameter is the pool's ``JobContext`` with no default (its arguments
are pickled by design, its tables go through shared memory: another contract). A function both pools run, given a
context only on one (``testing.change_costs.night_pass_job``, ``_context: JobContext | None = None``), counts.

**Heuristic boundary.** Each file is parsed alone. A job reached only through a mapping, a ``partial`` or a forwarder
more than one hop from the pool's ``run`` is not derived; a test's name for a job is resolved through its imports
(and one package re-export), so a job reached through a local alias of another name escapes. ``begin_delta_list_job``
is not a job: production calls it on a thread (``DeltaFolds`` start) and inside ``rebuild_round`` /
``recovery_round``, which are themselves jobs, and never hands it to a pool.

AST-based; each file's facts are kept in the gitignored scan cache by its bytes (``file_facts``).
"""

from __future__ import annotations

import ast
from pathlib import Path

from threetears.enforcement.common.scan_cache import file_facts
from threetears.enforcement.common.source_modules import import_bindings, import_entries, module_name


_REPO_ROOT = Path(__file__).resolve().parents[2]

#: a pool's methods that take the job as their first argument
_RUNS = frozenset({"run", "run_costed", "run_each", "run_each_costed"})

#: the one helper a test calls a job through
_THE_POOL = "as_the_pool"

#: ``(module, function)``
type _Ref = tuple[str, str]

#: an import statement's entry (``source_modules.import_entries``)
type _Entry = tuple[str, int, str, str | None]

#: one source file's facts (:func:`_src_facts`)
type _SrcFacts = tuple[
    str,
    bool,
    tuple[_Entry, ...],
    tuple[tuple[str, bool], ...],
    tuple[str, ...],
    tuple[tuple[str, int], ...],
    tuple[tuple[str, tuple[str | None, ...]], ...],
]

#: one use a test file makes of a name it imported (:func:`_test_uses`)
type _Use = tuple[int, str, str, str, bool]


def _src_files() -> list[Path]:
    """every python file under a package's ``src``.

    :return: the files
    :rtype: list[Path]
    """
    found = (_REPO_ROOT / "packages").glob("**/src/**/*.py")
    return sorted(path for path in found if ".venv" not in path.parts and "__pycache__" not in path.parts)


def _test_tree_files() -> list[Path]:
    """every python file of a package's ``tests`` tree and of the repo's ``tests/``.

    :return: the files
    :rtype: list[Path]
    """
    found = [*(_REPO_ROOT / "packages").glob("**/tests/**/*.py"), *(_REPO_ROOT / "tests").glob("**/*.py")]
    return sorted(path for path in found if ".venv" not in path.parts and "__pycache__" not in path.parts)


def _src_root(path: Path) -> Path:
    """the ``src`` directory a package source file sits under.

    :param path: the file
    :ptype path: Path
    :return: its ``src`` directory
    :rtype: Path
    """
    parts = path.parts
    return Path(*parts[: len(parts) - 1 - parts[::-1].index("src") + 1])


def _callee_name(call: ast.Call) -> str | None:
    """the bare name a call invokes: ``f`` for ``f(...)`` and ``x.f(...)``.

    :param call: the call
    :ptype call: ast.Call
    :return: the name, or None for any other callee
    :rtype: str | None
    """
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _is_run(call: ast.Call) -> bool:
    """whether ``call`` is a pool's ``run`` family call (``x.run(...)`` and its kin).

    :param call: the call
    :ptype call: ast.Call
    :return: whether it is
    :rtype: bool
    """
    return isinstance(call.func, ast.Attribute) and call.func.attr in _RUNS


def _context_job(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """whether a function is a ``SharedArrowPool`` job: its first parameter a ``JobContext`` with no default.

    :param node: the function
    :ptype node: ast.FunctionDef | ast.AsyncFunctionDef
    :return: whether it is
    :rtype: bool
    """
    positional = [*node.args.posonlyargs, *node.args.args]
    if not positional or positional[0].annotation is None:
        return False
    defaulted = len(node.args.defaults) >= len(positional)
    return "JobContext" in ast.unparse(positional[0].annotation) and not defaulted


def _forwarded(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int | None:
    """the positional place of the parameter a function hands to a pool's ``run`` as the job, if it does.

    :param node: the function
    :ptype node: ast.FunctionDef | ast.AsyncFunctionDef
    :return: the parameter's place among its callers' positional arguments (``self`` / ``cls`` not counted), or None
    :rtype: int | None
    """
    params = [param.arg for param in (*node.args.posonlyargs, *node.args.args)]
    if params and params[0] in {"self", "cls"}:
        params = params[1:]
    for inner in ast.walk(node):
        if isinstance(inner, ast.Call) and _is_run(inner) and inner.args:
            first = inner.args[0]
            if isinstance(first, ast.Name) and first.id in params:
                return params.index(first.id)
    return None


def _src_facts(path: Path, tree: ast.Module) -> _SrcFacts:
    """what one source file says about jobs.

    :param path: the file
    :ptype path: Path
    :param tree: its parsed module
    :ptype tree: ast.Module
    :return: ``(module, is_package, import entries, module-level functions as (name, is a context job), names handed
        to a run as its job, forwarders as (name, place), calls as (callee, positional names))``
    :rtype: _SrcFacts
    """
    module, is_package = module_name(path, _src_root(path))
    entries = tuple(
        entry for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom)) for entry in import_entries(node)
    )
    functions = tuple(
        (node.name, _context_job(node))
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    )
    handed: list[str] = []
    forwarders: list[tuple[str, int]] = []
    calls: list[tuple[str, tuple[str | None, ...]]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            place = _forwarded(node)
            if place is not None:
                forwarders.append((node.name, place))
        elif isinstance(node, ast.Call):
            if _is_run(node) and node.args and isinstance(node.args[0], ast.Name):
                handed.append(node.args[0].id)
            name = _callee_name(node)
            if name is not None and any(isinstance(arg, ast.Name) for arg in node.args):
                calls.append((name, tuple(arg.id if isinstance(arg, ast.Name) else None for arg in node.args)))
    return module, is_package, entries, functions, tuple(handed), tuple(forwarders), tuple(calls)


def _jobs(facts: list[_SrcFacts]) -> frozenset[_Ref]:
    """the ``ProcessWorkers`` jobs the sources hand to a pool, as ``(module, function)``.

    :param facts: each source file's :func:`_src_facts`
    :ptype facts: list[_SrcFacts]
    :return: the jobs
    :rtype: frozenset[_Ref]
    """
    forwarders = {name: place for fact in facts for name, place in fact[5]}
    defined = {(fact[0], name): context for fact in facts for name, context in fact[3]}
    found: set[_Ref] = set()
    for module, is_package, entries, functions, handed, _, calls in facts:
        bound = import_bindings(entries, importer=module, is_package=is_package)
        names = set(handed)
        for callee, args in calls:
            place = forwarders.get(callee)
            if place is not None and place < len(args) and args[place] is not None:
                names.add(str(args[place]))
        own = {name for name, _ in functions}
        for name in names:
            if name in own:
                ref: _Ref = (module, name)
            elif name in bound and bound[name][1] is not None:
                ref = (bound[name][0], str(bound[name][1]))
            else:
                continue
            if ref in defined and not defined[ref]:
                found.add(ref)
    return frozenset(found)


def _test_uses(path: Path, tree: ast.Module) -> tuple[_Use, ...]:
    """each place a test file calls or hands on a name it imported.

    :param path: the file
    :ptype path: Path
    :param tree: its parsed module
    :ptype tree: ast.Module
    :return: ``(line, module, name, how, allowed)`` per use: ``how`` ``"called"`` or ``"handed"``; ``allowed`` when
        it is the first argument of ``as_the_pool`` or a pool's ``run``, or the argument right after ``as_the_pool``
        handed on (``asyncio.to_thread(as_the_pool, job, ...)``: ``as_the_pool``'s first argument still). ``module``
        is where the name was imported from (for ``m.f``, ``m``'s module, or ``package.m`` when ``m`` was imported
        from its package)
    :rtype: tuple[_Use, ...]
    """
    importer = ".".join(path.relative_to(_REPO_ROOT).with_suffix("").parts)
    entries = [
        entry
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for entry in import_entries(node)
    ]
    bound = import_bindings(entries, importer=importer, is_package=False)

    def resolved(expr: ast.expr) -> tuple[str, str] | None:
        if isinstance(expr, ast.Name) and expr.id in bound and bound[expr.id][1] is not None:
            return bound[expr.id][0], str(bound[expr.id][1])
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name) and expr.value.id in bound:
            module, member = bound[expr.value.id]
            return (module if member is None else f"{module}.{member}"), expr.attr
        return None

    uses: list[_Use] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = resolved(node.func)
        if target is not None:
            uses.append((node.lineno, target[0], target[1], "called", False))
        allowed_first = _is_run(node) or (isinstance(node.func, ast.Name) and node.func.id == _THE_POOL)
        values = [*node.args, *(keyword.value for keyword in node.keywords)]
        for place, value in enumerate(values):
            handed = resolved(value)
            before = values[place - 1] if place > 0 else None
            after_the_pool = isinstance(before, ast.Name) and before.id == _THE_POOL
            if handed is not None:
                allowed = (allowed_first and place == 0) or (after_the_pool and place < len(node.args))
                uses.append((value.lineno, handed[0], handed[1], "handed", allowed))
    return tuple(uses)


def _reexported(facts: list[_SrcFacts]) -> dict[_Ref, _Ref]:
    """each name a source module binds by importing it from another, to where it comes from.

    :param facts: each source file's :func:`_src_facts`
    :ptype facts: list[_SrcFacts]
    :return: ``(module, name)`` -> ``(source module, name)``
    :rtype: dict[_Ref, _Ref]
    """
    found: dict[_Ref, _Ref] = {}
    for module, is_package, entries, *_ in facts:
        for local, (source, member) in import_bindings(entries, importer=module, is_package=is_package).items():
            if member is not None:
                found[(module, local)] = (source, member)
    return found


def _offenders(jobs: frozenset[_Ref], reexports: dict[_Ref, _Ref], uses: dict[str, tuple[_Use, ...]]) -> list[str]:
    """each use of a job a test makes outside ``as_the_pool`` and a pool's ``run``.

    :param jobs: the jobs (:func:`_jobs`)
    :ptype jobs: frozenset[_Ref]
    :param reexports: the sources' re-exports (:func:`_reexported`)
    :ptype reexports: dict[_Ref, _Ref]
    :param uses: each test file's :func:`_test_uses`, by its repo-relative path
    :ptype uses: dict[str, tuple[_Use, ...]]
    :return: ``path:line: how module.name``
    :rtype: list[str]
    """
    found: list[tuple[str, int, str]] = []
    for path, file_uses in uses.items():
        for line, module, name, how, allowed in file_uses:
            ref = reexports.get((module, name), (module, name))
            if ref in jobs and not allowed:
                found.append((path, line, f"{how} {ref[0]}.{ref[1]}"))
    return [f"{path}:{line}: {what}" for path, line, what in sorted(found)]


def _derived_jobs() -> tuple[frozenset[_Ref], dict[_Ref, _Ref]]:
    """the sources' jobs and re-exports, each file's facts kept on disk by its bytes.

    :return: ``(jobs, re-exports)``
    :rtype: tuple[frozenset[_Ref], dict[_Ref, _Ref]]
    """
    facts = list(file_facts(_src_facts, _src_files(), root=_REPO_ROOT).values())
    return _jobs(facts), _reexported(facts)


def test_no_test_calls_a_pool_job_but_as_the_pool() -> None:
    jobs, reexports = _derived_jobs()
    assert len(jobs) > 30, f"found too few pool jobs in src ({len(jobs)}); the derivation is not seeing them"
    assert ("threetears.core.collections.copy_key_work", "merged_job") in jobs
    files = _test_tree_files()
    uses = file_facts(_test_uses, files, root=_REPO_ROOT)
    offenders = _offenders(jobs, reexports, {str(path.relative_to(_REPO_ROOT)): found for path, found in uses.items()})
    assert offenders == [], (
        "these test lines call a ProcessWorkers job (or hand it to something other than the pool) bare, skipping the "
        "pool's plain-data check on its arguments and answer; call it as `as_the_pool(job, *args)` "
        f"(packages/core/tests/copy_workers_support.py): {offenders}"
    )


_SRC = """
from threetears.core.shared_arrow import JobContext
from threetears.core.thing import imported_job

def plain_job(a, b):
    return a

def context_job(context: JobContext, a):
    return a

def both_job(_context: JobContext | None = None):
    return 1

def forwarded_job(a):
    return a

async def _costed(workers, costs, job, *args):
    return await workers.run_costed(job, *args)

class Runner:
    async def go(self, job, *args):
        return await self._workers.run(job, *args)

async def main(workers, pool, runner):
    await workers.run(plain_job, 1, 2)
    await pool.run(context_job, 1)
    await workers.run_costed(both_job)
    await workers.run_each(imported_job, [(1,)])
    await _costed(workers, [], forwarded_job, 1)
    await runner.go(other_job)
    await subprocess_like.run("git", "status")

def other_job():
    return 2

def never_handed(a):
    return a
"""

_TEST = """
import asyncio
import threetears.core.planted as planted_module
from threetears.core import planted
from threetears.core.planted import plain_job, context_job, never_handed
from packages.core.tests.copy_workers_support import as_the_pool

def test_direct():
    plain_job(1, 2)
    planted_module.forwarded_job(1)
    planted.both_job()

async def test_handed_elsewhere():
    await asyncio.to_thread(plain_job, 1, 2)

async def test_as_the_pool(workers):
    as_the_pool(plain_job, 1, 2)
    await asyncio.to_thread(as_the_pool, plain_job, 1, 2)
    await workers.run(plain_job, 1, 2)
    assert plain_job.__name__ == "plain_job"
    context_job(None, 1)
    never_handed(1)
"""


def _planted() -> tuple[frozenset[_Ref], list[str]]:
    """the walker run over the planted source and test.

    :return: the jobs derived, and the test's offending lines
    :rtype: tuple[frozenset[_Ref], list[str]]
    """
    source = _src_facts(_REPO_ROOT / "packages/core/src/threetears/core/planted.py", ast.parse(_SRC))
    jobs = _jobs([source])
    uses = _test_uses(_REPO_ROOT / "packages/core/tests/test_planted.py", ast.parse(_TEST))
    return jobs, _offenders(jobs, _reexported([source]), {"test_planted.py": uses})


def test_the_walker_derives_the_pool_jobs_from_src() -> None:
    """a ProcessWorkers job is derived, directly handed or one forwarder up; a context job, a job of another module
    (resolved through its import only) and a function never handed are not."""
    jobs, _ = _planted()
    assert jobs == {
        ("threetears.core.planted", "plain_job"),
        ("threetears.core.planted", "both_job"),
        ("threetears.core.planted", "forwarded_job"),
        ("threetears.core.planted", "other_job"),
    }


def test_the_walker_fails_a_planted_direct_call() -> None:
    """the control: a bare call, a call through the module, a call through the package's submodule and a hand to
    ``to_thread`` each fail; ``as_the_pool`` (called, or handed on with the job after it), a pool's ``run`` and a name
    read are let be."""
    _, offenders = _planted()
    assert offenders == [
        "test_planted.py:9: called threetears.core.planted.plain_job",
        "test_planted.py:10: called threetears.core.planted.forwarded_job",
        "test_planted.py:11: called threetears.core.planted.both_job",
        "test_planted.py:14: handed threetears.core.planted.plain_job",
    ]
