"""Enforcement: every test that reads this checkout's release tags is marked ``release_tags``, and only the pool's
``release`` suite ships tags.

A tag set joins a testament suite's environment key: each new release tag starts that suite's cache over, and two
machines whose tags differ share no results. So ``.testament.toml`` ships no tags at the project level; its
``release`` suite alone ships them (``[suites.release.git]``) and runs the ``release_tags`` tests, and every other
suite's command deselects the marker. A tag reader left unmarked runs in a suite whose checkout has no tags, where it
fails or, worse, reads "no tag" and passes. So:

- every test that reaches a tag reader carries the mark (on itself, its class or its module);
- no read happens at import, where it would run in every suite's collection;
- the ``release`` suite's ``default_selection`` is exactly the files that mark a test ``release_tags``;
- a ``release_tags`` test carries no mark that another suite owns (``integration``, ``loop_timing``, ``docker``,
  ``secrets``), which the ``release`` suite deselects and so would run it nowhere.

**What counts as a tag reader.** Computed, not listed, from the three places that list tags:

- a function of ``packages/evals/scripts`` that reaches ``public_surface._git`` (every git call there reads a tag or
  a tagged tree of this checkout, whatever its arguments);
- a function of ``scripts/check_changelog.py`` that reaches ``version_tags``, and one of
  ``threetears.enforcement.release`` that reaches ``release_tags``. These take the repository's root, so a call
  counts only when an argument derives from ``__file__``: written inline, or through a name a plain assignment
  (``x = ...``, ``x: T = ...``) binds from it, at module level or in the function making the call. Their own tests
  read scratch repos under ``tmp_path``, which ship nothing.

A test module reaches a script through a name bound to it: ``load_script("<script>.py")``, an import, or a loader of
its own whose call, body or the constants it names spell ``<script>.py``. A test reaches a reader through its own
body, a function or method of its module it calls, or a fixture of its module it requests.

**What it does not follow**, so a reader reached only that way goes unseen: a fixture from a conftest; a root bound
other than by a plain assignment (a ``for`` target, ``with ... as``, ``:=``, a function's parameter or default); a
module bound other than the ways above; a relative import in a walked module, which fails the walk by name instead.
Within what it follows the read is static and errs wide: a test that stubs the git call out still counts, and the
mark costs it only its place in the unit suite.
"""

from __future__ import annotations

import ast
import functools
import importlib.util
import tomllib
from collections.abc import Iterable
from pathlib import Path
from types import ModuleType

from threetears.enforcement.common.scan_cache import file_facts

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MANIFEST = _REPO_ROOT / ".testament.toml"
_EVALS_SCRIPTS = _REPO_ROOT / "packages" / "evals" / "scripts"
_CHANGELOG_SCRIPT = _REPO_ROOT / "scripts" / "check_changelog.py"
_RELEASE_SOURCE = _REPO_ROOT / "packages" / "enforcement" / "src" / "threetears" / "enforcement" / "release"
_RELEASE_PACKAGE = "threetears.enforcement.release"
_MARK = "release_tags"
#: the marks another suite runs and the ``release`` suite deselects
_OTHER_SUITES_MARKS = frozenset({"integration", "loop_timing", "docker", "secrets"})

_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)


def _mark_reader() -> ModuleType:
    """``scripts/integration_marks.py``, the mark reader ``scripts/test.sh`` runs too, so both agree."""
    spec = importlib.util.spec_from_file_location("integration_marks", _REPO_ROOT / "scripts" / "integration_marks.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MARK_READER = _mark_reader()


# --- the readers ------------------------------------------------------------------------------------------------


def _from_imports(module: str, tree: ast.Module) -> dict[str, tuple[str, str]]:
    """each name a module binds with ``from x import y``, at its top or in a function: local name -> (module, name).

    No walked module imports relatively, so the walk resolves none: one that starts to fails here by name, rather than
    leaving its imported readers unseen.
    """
    bound: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not node.level, (
                f"{module} imports relatively (line {node.lineno}): teach _from_imports to resolve it, or import it "
                "absolutely as the other walked modules do"
            )
            for alias in node.names:
                bound[alias.asname or alias.name] = (node.module or "", alias.name)
    return bound


def _reaching(modules: dict[str, ast.Module], seed: tuple[str, str]) -> set[tuple[str, str]]:
    """every (module, function) of ``modules`` that calls ``seed``, directly or through another that does.

    A call resolves to a function of its own module, a name it imported from another, or ``self.<method>``.
    """
    edges: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for module, tree in modules.items():
        imported = _from_imports(module, tree)
        local = {node.name for node in ast.walk(tree) if isinstance(node, _FUNCTION)}
        for function in (node for node in ast.walk(tree) if isinstance(node, _FUNCTION)):
            targets = edges.setdefault((module, function.name), set())
            for call in (node for node in ast.walk(function) if isinstance(node, ast.Call)):
                callee = call.func
                if isinstance(callee, ast.Name) and callee.id in local:
                    targets.add((module, callee.id))
                elif isinstance(callee, ast.Name) and callee.id in imported:
                    targets.add(imported[callee.id])
                elif isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name):
                    if callee.value.id in ("self", "cls"):
                        targets.add((module, callee.attr))
    found = {seed}
    grew = True
    while grew:
        grew = False
        for caller, callees in edges.items():
            if caller not in found and callees & found:
                found.add(caller)
                grew = True
    return found


def _by_script(found: set[tuple[str, str]]) -> dict[str, frozenset[str]]:
    by_script: dict[str, set[str]] = {}
    for script, name in found:
        by_script.setdefault(script, set()).add(name)
    return {script: frozenset(names) for script, names in by_script.items()}


def _evals_readers() -> dict[str, frozenset[str]]:
    """each evals dev script's stem -> its functions that read a tag of this checkout, whatever their arguments."""
    modules = {path.stem: ast.parse(path.read_text(encoding="utf-8")) for path in sorted(_EVALS_SCRIPTS.glob("*.py"))}
    return _by_script(_reaching(modules, ("public_surface", "_git")))


def _changelog_readers() -> dict[str, frozenset[str]]:
    """``check_changelog``'s functions that read the release tags of the repository whose root they are handed."""
    stem = _CHANGELOG_SCRIPT.stem
    return _by_script(
        _reaching({stem: ast.parse(_CHANGELOG_SCRIPT.read_text(encoding="utf-8"))}, (stem, "version_tags"))
    )


def _release_readers() -> frozenset[str]:
    """the names of ``threetears.enforcement.release``'s functions that read a repository's release tags."""
    modules = {
        _RELEASE_PACKAGE if path.stem == "__init__" else f"{_RELEASE_PACKAGE}.{path.stem}": ast.parse(
            path.read_text(encoding="utf-8")
        )
        for path in sorted(_RELEASE_SOURCE.glob("*.py"))
    }
    return frozenset(name for _, name in _reaching(modules, (f"{_RELEASE_PACKAGE}.versions", "release_tags")))


class _Readers:
    """the tag readers a test module can reach.

    :ivar bound: script stem -> readers of this checkout's tags whatever their arguments
    :ivar rooted: script stem -> readers of the tags of the repository whose root they are handed
    :ivar release: the release tool's readers by name, each handed a root
    """

    def __init__(
        self, bound: dict[str, frozenset[str]], rooted: dict[str, frozenset[str]], release: frozenset[str]
    ) -> None:
        self.bound = bound
        self.rooted = rooted
        self.release = release

    @property
    def scripts(self) -> frozenset[str]:
        """every script stem holding a reader."""
        return frozenset({*self.bound, *self.rooted})

    def mentioned_in(self, text: str) -> bool:
        """whether a module's text names a module holding a reader: the only files worth parsing."""
        return _RELEASE_PACKAGE in text or any(stem in text for stem in self.scripts)


@functools.cache
def _readers() -> _Readers:
    return _Readers(_evals_readers(), _changelog_readers(), _release_readers())


# --- a test module's reads --------------------------------------------------------------------------------------


def _checkout_names(statements: Iterable[ast.AST], known: frozenset[str] = frozenset({"__file__"})) -> frozenset[str]:
    """``known`` and every name ``statements`` assign a value deriving from one of them: from ``__file__``, the
    checkout's root and what is built from it (``_REPO_ROOT``, a config naming it, a function's local alias)."""
    assigned = [node for node in statements if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None]
    found = set(known)
    grew = True
    while grew:
        grew = False
        for node in assigned:
            assert node.value is not None
            if not {name.id for name in ast.walk(node.value) if isinstance(name, ast.Name)} & found:
                continue
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name) and target.id not in found:
                    found.add(target.id)
                    grew = True
    return frozenset(found)


def _module_definitions(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """the module's functions by name and its classes' methods as ``Class::method``."""
    found: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for node in tree.body:
        if isinstance(node, _FUNCTION):
            found[node.name] = node
        elif isinstance(node, ast.ClassDef):
            for member in node.body:
                if isinstance(member, _FUNCTION):
                    found[f"{node.name}::{member.name}"] = member
    return found


def _uses(key: str, function: ast.FunctionDef | ast.AsyncFunctionDef, defined: Iterable[str]) -> set[str]:
    """the module's own definitions ``function`` calls or requests: calls, ``self.<method>``, fixtures by parameter
    name, and ``usefixtures("<name>")``."""
    names = set(defined)
    owner = key.partition("::")[0] if "::" in key else None
    found: set[str] = set()
    for node in [*ast.walk(function), *(sub for decorator in function.decorator_list for sub in ast.walk(decorator))]:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in names:
            found.add(node.func.id)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "self"
            and owner is not None
        ):
            found.add(f"{owner}::{node.func.attr}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in names:
            found.add(node.value)
    found.update(arg.arg for arg in [*function.args.args, *function.args.kwonlyargs] if arg.arg in names)
    return found


def _strings(node: ast.AST) -> set[str]:
    return {sub.value for sub in ast.walk(node) if isinstance(sub, ast.Constant) and isinstance(sub.value, str)}


def _script_loaded_by(call: ast.Call, tree: ast.Module, scripts: Iterable[str]) -> str | None:
    """the reader script a module-level call loads, when the call spells ``<script>.py``: in its arguments, or in the
    body of the module's own loader it calls and the module-level constants that body names."""
    spelled = _strings(call)
    if isinstance(call.func, ast.Name):
        loader = next((n for n in tree.body if isinstance(n, _FUNCTION) and n.name == call.func.id), None)
        if loader is not None:
            spelled |= _strings(loader)
            named = {n.id for n in ast.walk(loader) if isinstance(n, ast.Name)}
            for node in tree.body:
                if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id in named for t in node.targets
                ):
                    spelled |= _strings(node.value)
    return next((script for script in sorted(scripts) if any(s.endswith(f"{script}.py") for s in spelled)), None)


def _tag_reads(tree: ast.Module, readers: _Readers) -> tuple[set[str], list[int]]:
    """the tests of a module that reach a tag reader (``test_x`` or ``TestY::test_z``, the ones pytest collects), and
    the lines of any read made at import."""
    aliases: dict[str, str] = {}  # a name bound to a reader script -> its stem
    bare: dict[str, str] = {}  # a reader imported by name -> "bound" | "rooted"
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            script = _script_loaded_by(node.value, tree, readers.scripts)
            if script is not None:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        aliases[target.id] = script
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.name in readers.bound.get(node.module, ()):
                    bare[alias.asname or alias.name] = "bound"
                elif alias.name in readers.rooted.get(node.module, ()):
                    bare[alias.asname or alias.name] = "rooted"
                elif node.module.startswith(_RELEASE_PACKAGE) and alias.name in readers.release:
                    bare[alias.asname or alias.name] = "rooted"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in readers.scripts:
                    aliases[alias.asname or alias.name] = alias.name
    if not aliases and not bare:
        return set(), []
    checkout = _checkout_names(tree.body)

    def reads(call: ast.Call, names: frozenset[str]) -> bool:
        callee = call.func
        family = None
        if isinstance(callee, ast.Name):
            family = bare.get(callee.id)
        elif isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name) and callee.value.id in aliases:
            script = aliases[callee.value.id]
            if callee.attr in readers.bound.get(script, ()):
                family = "bound"
            elif callee.attr in readers.rooted.get(script, ()):
                family = "rooted"
        if family != "rooted":
            return family == "bound"
        arguments = [*call.args, *(keyword.value for keyword in call.keywords)]
        return any(isinstance(n, ast.Name) and n.id in names for argument in arguments for n in ast.walk(argument))

    def reads_in(node: ast.AST) -> bool:
        # inside a function, a local bound from the checkout's names names the checkout too
        names = _checkout_names(ast.walk(node), checkout) if isinstance(node, _FUNCTION) else checkout
        return any(isinstance(sub, ast.Call) and reads(sub, names) for sub in ast.walk(node))

    at_import = sorted(
        node.lineno for node in tree.body if not isinstance(node, (*_FUNCTION, ast.ClassDef)) and reads_in(node)
    )
    defined = _module_definitions(tree)
    uses = {key: _uses(key, function, defined) for key, function in defined.items()}
    reaching = {key for key, function in defined.items() if reads_in(function)}
    grew = True
    while grew:
        grew = False
        for key, used in uses.items():
            if key not in reaching and used & reaching:
                reaching.add(key)
                grew = True
    return {key for key in reaching if _collected(key)}, at_import


def _collected(key: str) -> bool:
    """whether pytest collects the definition: a ``test*`` function, or a ``test*`` method of a ``Test*`` class."""
    owner, _, name = key.rpartition("::")
    return name.startswith("test") and (not owner or owner.startswith("Test"))


# --- the tree ---------------------------------------------------------------------------------------------------


def _test_files() -> list[Path]:
    """every ``test_*.py`` under a workspace package's ``tests`` tree or the repo's ``tests/``."""
    found = [*(_REPO_ROOT / "packages").glob("**/tests/**/test_*.py"), *(_REPO_ROOT / "tests").glob("**/test_*.py")]
    return sorted(path for path in found if "__pycache__" not in path.parts)


def _marks_of_each_test(path: Path, tree: ast.Module) -> dict[str, frozenset[str]]:
    """each test's marks, its class's and module's included, as the mark reader reads them."""
    del path
    return {test: frozenset(marks) for test, marks in _MARK_READER.marks_by_test(tree).items()}


@functools.cache
def _marks_by_file() -> dict[str, dict[str, frozenset[str]]]:
    """each test file's tests and their marks, repo-relative, kept on disk by the file's bytes."""
    facts = file_facts(_marks_of_each_test, _test_files(), root=_REPO_ROOT)
    return {path.relative_to(_REPO_ROOT).as_posix(): marks for path, marks in facts.items()}


@functools.cache
def _reads_by_file() -> dict[str, tuple[set[str], list[int]]]:
    """each test file that reads a tag: its reading tests and any read at import, repo-relative.

    Not kept on disk by the file's bytes: what reads depends on the readers' modules too. Walked once a process, for
    every test here that reads it.
    """
    readers = _readers()
    found: dict[str, tuple[set[str], list[int]]] = {}
    for path in _test_files():
        text = path.read_text(encoding="utf-8")
        if not readers.mentioned_in(text):
            continue
        tests, at_import = _tag_reads(ast.parse(text), readers)
        if tests or at_import:
            found[path.relative_to(_REPO_ROOT).as_posix()] = (tests, at_import)
    return found


def _suites() -> dict[str, dict[str, object]]:
    suites: dict[str, dict[str, object]] = tomllib.loads(_MANIFEST.read_text(encoding="utf-8"))["suites"]
    return suites


def _marker_expression(suite: dict[str, object]) -> list[str]:
    command = suite["command"]
    assert isinstance(command, list)
    return [term.strip() for term in str(command[command.index("-m") + 1]).split(" and ")]


# --- the walk's own controls ------------------------------------------------------------------------------------


def test_the_walk_finds_the_readers_it_must_and_not_the_release_tool_s_scratch_repos() -> None:
    """the control: tests known to read a tag are found, through a fixture and a module helper too, and the release
    tool's own tests, which read scratch repos, are not, so neither an empty walk nor a blanket one can pass."""
    reads = _reads_by_file()
    assert (
        "TestApiGrowthRequiresAMinorBump::test_the_workspace_declares_an_honest_version"
        in (reads["tests/enforcement/test_api_growth_requires_a_minor_bump.py"][0])
    )
    # through the module-scoped `scan` fixture
    assert (
        "TestPublicApiHasACaller::test_the_scan_covers_the_workspace"
        in (reads["tests/enforcement/test_public_api_has_a_caller.py"][0])
    )
    # through the module's own helper, `released_judge_identities`
    assert (
        "test_the_released_table_is_the_one_the_release_shipped"
        in (reads["packages/evals/tests/test_judge_identity_pins.py"][0])
    )
    assert (
        "test_a_corpus_a_tagged_tree_holds_is_refused_by_name"
        in (reads["packages/evals/tests/test_regenerate_core_fixtures.py"][0])
    )
    # through check_changelog, loaded by the module's own loader, handed this checkout's root
    assert (
        "TestTheGate::test_the_check_reads_the_ledger_the_caller_gate_reads"
        in (reads["tests/enforcement/test_changelog_names_consumer_changes.py"][0])
    )
    # the same module's scratch-repo tests are not
    assert len(reads["tests/enforcement/test_changelog_names_consumer_changes.py"][0]) == 1
    assert not any(path.startswith("packages/enforcement/tests/release/") for path in reads), sorted(reads)


_UNMARKED_READER = """
import pytest
from threetears.enforcement.release import release_tags
surface = load_script("public_surface.py")
_ROOT = Path(__file__).resolve().parent


@pytest.fixture
def newest() -> str:
    return max(release_tags(_ROOT))


def _shipped(tag: str) -> bool:
    return surface.package_at(tag)


def test_through_a_fixture(newest: str) -> None:
    assert newest


@pytest.mark.release_tags
def test_through_a_helper() -> None:
    assert _shipped("v1.0.0")


def test_a_scratch_repo(tmp_path: Path) -> None:
    assert release_tags(tmp_path) == {}


def test_no_tag() -> None:
    assert surface.newest_release_tag(["v1.0.0"], "1.0.0") == "v1.0.0"


_SCRIPT = _ROOT / "scripts" / "check_changelog.py"


def _load():
    return load_from(_SCRIPT)


_CHECK = _load()


def test_through_its_own_loader() -> None:
    assert _CHECK.version_tags(_ROOT)


def test_a_changelog_scratch_repo(tmp_path: Path) -> None:
    assert not _CHECK.version_tags(tmp_path)


class _Helper:
    def test_not_collected(self) -> None:
        assert release_tags(_ROOT)


def test_with_file_inline() -> None:
    assert release_tags(Path(__file__).resolve().parents[2])


def test_through_a_local_alias() -> None:
    root = _ROOT.parent
    assert release_tags(root)


def test_a_local_scratch_root(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    assert not release_tags(root)
"""


def test_an_unmarked_reader_trips_the_walk() -> None:
    """the input that must trip the gate: a test reaching a reader with no mark. A scratch repo's tags and a pure
    function of the same script do not count."""
    source = ast.parse(_UNMARKED_READER)
    tests, at_import = _tag_reads(source, _readers())
    assert tests == {
        "test_through_a_fixture",
        "test_through_a_helper",
        "test_through_its_own_loader",
        "test_with_file_inline",
        "test_through_a_local_alias",
    }
    assert at_import == []
    marks = _MARK_READER.marks_by_test(source)
    unmarked = sorted(test for test in tests if _MARK not in marks[test])
    assert unmarked == [
        "test_through_a_fixture",
        "test_through_a_local_alias",
        "test_through_its_own_loader",
        "test_with_file_inline",
    ]


def test_a_read_at_import_is_found() -> None:
    source = ast.parse('surface = load_script("public_surface.py")\nNEWEST = surface.newest_tag()\n')
    assert _tag_reads(source, _readers()) == (set(), [2])


# --- the gate ---------------------------------------------------------------------------------------------------


def test_every_test_that_reads_a_release_tag_is_marked() -> None:
    marks = _marks_by_file()
    unmarked = sorted(
        f"{path}::{test}"
        for path, (tests, _) in _reads_by_file().items()
        for test in tests
        if _MARK not in marks[path][test]
    )
    assert not unmarked, (
        f"tests that read this checkout's release tags without the `{_MARK}` mark: {unmarked}. Only .testament.toml's "
        f"`release` suite ships tags and every other suite deselects the mark: add `@pytest.mark.{_MARK}` to each."
    )


def test_no_test_module_reads_a_tag_at_import() -> None:
    at_import = sorted(f"{path}:{line}" for path, (_, lines) in _reads_by_file().items() for line in lines)
    assert not at_import, (
        f"release tags read at import, so in every suite's collection, where no tag ships: {at_import}. Read them in "
        "the test or a fixture it requests, and mark the test."
    )


def test_the_release_suite_selects_exactly_the_files_that_mark_a_test() -> None:
    marked = sorted(path for path, tests in _marks_by_file().items() if any(_MARK in m for m in tests.values()))
    selection = _suites()["release"]["default_selection"]
    assert isinstance(selection, list)
    assert sorted(selection) == marked, (
        f".testament.toml's [suites.release] default_selection must list exactly the files marking a test `{_MARK}`."
        f"\n  marked: {marked}\n  listed: {sorted(selection)}"
    )


def test_a_release_tags_test_carries_no_other_suite_s_mark() -> None:
    both = sorted(
        f"{path}::{test}: {sorted(marks & _OTHER_SUITES_MARKS)}"
        for path, tests in _marks_by_file().items()
        for test, marks in tests.items()
        if _MARK in marks and marks & _OTHER_SUITES_MARKS
    )
    assert not both, f"`{_MARK}` tests the `release` suite deselects for another mark, so no suite runs them: {both}"


def test_only_the_release_suite_ships_tags_and_every_other_deselects_its_mark() -> None:
    manifest = tomllib.loads(_MANIFEST.read_text(encoding="utf-8"))
    assert "git" not in manifest, (
        "the project-level [git] joins every suite's key; only [suites.release.git] ships tags"
    )
    suites = _suites()
    release = suites["release"]
    assert release["git"] == {"tags": ["v[0-9]*"]}
    assert _MARK in _marker_expression(release)
    shipping = sorted(name for name, suite in suites.items() if name != "release" and "git" in suite)
    assert not shipping, f"suites other than `release` that ship tags: {shipping}"
    keeping = sorted(
        name for name, suite in suites.items() if name != "release" and f"not {_MARK}" not in _marker_expression(suite)
    )
    assert not keeping, f"suites whose -m does not deselect `{_MARK}`, which run with no tags: {keeping}"
