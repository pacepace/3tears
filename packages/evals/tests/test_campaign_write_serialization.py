"""Every writer of an existing campaign goes through the one conditional write — derived from the code, not listed.

Two writers that both read a campaign before either saves lose the first one's change unless the save is conditional on
what was read. ``rewrite_campaign`` (``threetears.evals.kernel.campaign_writes``) is the one read-modify-write that is,
and a list of the writers using it fails by omission: a new archive, rename or membership path that saves a campaign
itself brings the lost update back with nothing going red. So the population here is every function in the package
source that calls ``save_campaign`` — the act that makes it a writer — and it may be only ``rewrite_campaign`` or the
one path that writes a campaign no other writer can yet hold.
"""

from __future__ import annotations

import ast
import functools
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[1] / "src"
_SAVE = "save_campaign"
_REWRITE = "rewrite_campaign"

#: The one read-modify-write of an existing campaign.
_REWRITES: frozenset[tuple[str, str]] = frozenset({("threetears/evals/kernel/campaign_writes.py", _REWRITE)})

# A writer that saves a campaign that does not exist yet: nothing else can have read it, so there
# is no read-modify-write to lose. Keyed by (path, qualified name) so a same-named function elsewhere
# is not excused by it.
_CREATES: frozenset[tuple[str, str]] = frozenset({("threetears/evals/analysis/campaigns.py", "create_campaign")})


def _calls(fn: ast.FunctionDef | ast.AsyncFunctionDef, name: str) -> bool:
    """Whether ``fn``'s own body names the function or method ``name`` — a nested function's use is its own.

    Named rather than called, so a writer handing the method to an executor is still one.
    """
    pending: list[ast.AST] = list(fn.body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if isinstance(node, ast.Attribute) and node.attr == name or isinstance(node, ast.Name) and node.id == name:
            return True
        pending.extend(ast.iter_child_nodes(node))
    return False


def _visit(node: ast.AST, name: str, prefix: str, rel: str, found: set[tuple[str, str]]) -> None:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef):
            _visit(child, name, f"{prefix}{child.name}.", rel, found)
        elif isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            qualname = f"{prefix}{child.name}"
            if child.name != name and _calls(child, name):
                found.add((rel, qualname))
            _visit(child, name, f"{qualname}.", rel, found)


@functools.cache
def _callers(name: str) -> frozenset[tuple[str, str]]:
    """Every function in the package source that uses ``name``, by path and qualified name.

    A definition of ``name`` itself (a storage backend's ``save_campaign``, a protocol declaring it) is the write, not
    a writer, and is left out. Nested functions are reported under their enclosing chain, so a closure that saves is
    attributed to itself.
    """
    found: set[tuple[str, str]] = set()
    for path in sorted((_ROOT / "threetears").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        # A caller names the method in its source, so a file without the name holds none; skipping its
        # parse narrows no population and keeps the walk off the whole tree's AST.
        if name not in source:
            continue
        rel = path.relative_to(_ROOT).as_posix()
        _visit(ast.parse(source, filename=rel), name, "", rel, found)
    return frozenset(found)


def test_the_population_is_every_writer_known_today() -> None:
    """Positive control: the walk finds the writers known today, so a green below is not an empty set."""
    writers = _callers(_REWRITE)

    for expected in (
        ("threetears/evals/analysis/campaigns.py", "update_campaign"),
        ("threetears/evals/analysis/campaigns.py", "add_runs_to_campaign"),
        ("threetears/evals/analysis/campaigns.py", "remove_runs_from_campaign"),
        ("threetears/evals/analysis/campaigns.py", "set_campaign_control"),
        ("threetears/evals/analysis/service.py", "_save_call"),
        ("threetears/evals/analysis/service.py", "_save_disposition"),
        ("threetears/evals/run/curation.py", "set_campaign_archived"),
        ("threetears/evals/run/curation.py", "_detach_run_from_all_campaigns"),
    ):
        assert expected in writers, f"{expected} no longer writes through {_REWRITE}: {sorted(writers)}"


def test_only_the_conditional_write_and_the_create_save_a_campaign() -> None:
    savers = _callers(_SAVE)

    assert savers >= _REWRITES | _CREATES, f"the walk no longer finds the two that save: {sorted(savers)}"
    assert savers == _REWRITES | _CREATES, (
        "these save a campaign themselves, so a writer in another process can have changed what they read and one of "
        f"the two saves is lost — write through campaign_writes.{_REWRITE}: {sorted(savers - _REWRITES - _CREATES)}"
    )


def test_the_create_exemption_still_names_a_create() -> None:
    """An exemption whose function started editing an existing campaign would excuse exactly the race."""
    for rel, name in _CREATES:
        assert name.rsplit(".", 1)[-1].startswith("create_"), f"{rel}::{name} is exempted as a create path"
