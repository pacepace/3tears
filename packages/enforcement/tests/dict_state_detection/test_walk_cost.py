"""the dict-state check's cost is bounded by the trees, never by how often a name is used in them.

Counted, never timed: a wall-clock budget flakes on a slow host, a count does not. Before 2026-12-14 every walk of a
run parsed its roots again and the call-scope proof re-walked a whole module for each reference to a class, so the
repo's own check took 262-369 s and passed its 600 s cap on slower hosts.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from threetears.enforcement.common import ast_helpers
from threetears.enforcement.dict_state_detection import (
    DictStateConfig,
    WalkedTrees,
    find_dict_state_violations,
    find_mutated_state_violations,
    run_dict_state_enforcement,
)

#: a call-scoped object that starts with a dict and changes it in place: both walkers see it, and the call-scope
#: proof clears it, so a run asks every question there is and still passes
_TALLY = """\
class Tally:
    def __init__(self):
        self.counts = {}


def count(words):
    tally = Tally()
    for word in words:
        tally.counts[word] = tally.counts.get(word, 0) + 1
    return len(tally.counts)
"""

#: one use of the tally from another module, repeated ``{n}`` times
_USE = """\
def use_{n}(word):
    tally = Tally()
    tally.counts[word] = 1
    return len(tally.counts)
"""


def _repo(tmp_path: Path, uses: int) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    root = repo / "src"
    (root / "pkg").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "synthetic"\n')
    (root / "pkg" / "tally.py").write_text(_TALLY)
    body = "".join(_USE.format(n=n) + "\n\n" for n in range(uses))
    (root / "pkg" / "users.py").write_text(f"from pkg.tally import Tally\n\n\n{body}")
    return repo, root


@pytest.fixture
def parses(monkeypatch: pytest.MonkeyPatch) -> Iterator[Counter[Path]]:
    """every request to parse a file, by path (cached or not: each walk asking again is the cost counted)."""
    asked: Counter[Path] = Counter()
    real: Callable[[Path], ast.Module] = ast_helpers.parse_python_path

    def counting(path: Path) -> ast.Module:
        asked[path] += 1
        return real(path)

    monkeypatch.setattr(ast_helpers, "parse_python_path", counting)
    yield asked


def test_a_run_parses_each_module_once(tmp_path: Path, parses: Counter[Path]) -> None:
    """the ``__init__`` walker, the call-scope proof, the change-in-place walk and both stale-entry checks share one
    parse of the roots."""
    repo, root = _repo(tmp_path, uses=2)
    config = DictStateConfig(repo_root=repo, src_roots=(root,), immutable_roots=(root,), immutable_widened=True)
    run_dict_state_enforcement(config, walker="all")
    assert sorted(parses) == sorted(root.rglob("*.py"))
    assert set(parses.values()) == {1}, parses


def _module_walks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uses: int) -> int:
    """the most times any one module is walked whole by one widened change-in-place walk."""
    repo, root = _repo(tmp_path / str(uses), uses)
    walks: Counter[int] = Counter()
    real = ast.walk

    def counting(node: ast.AST) -> Iterator[ast.AST]:
        if isinstance(node, ast.Module):
            walks[id(node)] += 1
        return real(node)

    with monkeypatch.context() as patched:
        patched.setattr(ast, "walk", counting)
        assert find_mutated_state_violations((root,), repo, widened=True) == []
    return max(walks.values())


def test_a_module_is_walked_as_often_however_many_times_a_class_is_used_in_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """each module is indexed once a run: twenty uses of a class cost no more whole-module walks than two."""
    assert _module_walks(tmp_path, monkeypatch, uses=20) == _module_walks(tmp_path, monkeypatch, uses=2)


def test_a_shared_parse_of_other_roots_is_refused(tmp_path: Path) -> None:
    """a walk handed another root set's parse would answer about the wrong trees: it refuses instead."""
    repo, root = _repo(tmp_path, uses=1)
    other = WalkedTrees((root / "pkg" / "tally.py",))
    with pytest.raises(ValueError, match="walked parses"):
        find_mutated_state_violations((root,), repo, widened=True, walked=other)
    with pytest.raises(ValueError, match="walked parses"):
        find_dict_state_violations((root,), repo, other)


def test_a_shared_parse_finds_what_a_walk_of_its_own_finds(tmp_path: Path) -> None:
    """sharing the parse changes the cost, never the findings, and a root naming one module is still no tree for the
    ``__init__`` walker."""
    repo, root = _repo(tmp_path, uses=1)
    (root / "pkg" / "cache.py").write_text(
        "class Cache:\n    def __init__(self):\n        self._held = {}\n\n    def put(self, key):\n"
        "        self._held[key] = 1\n"
    )
    roots = (root, root / "pkg" / "cache.py")
    shared = WalkedTrees(roots)
    assert find_dict_state_violations(roots, repo, shared) == find_dict_state_violations(roots, repo)
    assert find_mutated_state_violations(roots, repo, widened=True, walked=shared) == find_mutated_state_violations(
        roots, repo, widened=True
    )
    # the module is walked once for each root naming it, but the ``__init__`` walker only looks in directories
    assert [violation.symbol for violation in find_dict_state_violations(roots, repo, shared)] == ["Cache._held"]
    assert [violation.symbol for violation in find_mutated_state_violations(roots, repo, walked=shared)] == [
        "Cache._held",
        "Cache._held",
    ]
