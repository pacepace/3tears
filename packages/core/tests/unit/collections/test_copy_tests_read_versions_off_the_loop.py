"""No async test or helper of the copy's unit tests reads a version on its event loop: each read of a version's
files (its mapping, its manifest, its parts) in an async function runs on a thread (``asyncio.to_thread``), directly
or through a sync helper handed to one. Why: :mod:`loop_reads`."""

from __future__ import annotations

import ast
from pathlib import Path

from packages.core.tests.unit.collections.loop_reads import loop_reads, module_readers


def _imported(tree: ast.Module, support: dict[str, frozenset[str]]) -> frozenset[str]:
    """the names ``tree`` imports from this directory's support modules that read a version."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            readers = support.get(node.module.rsplit(".", 1)[-1], frozenset())
            found |= {alias.asname or alias.name for alias in node.names if alias.name in readers}
    return frozenset(found)


def test_no_copy_test_reads_a_version_on_its_loop() -> None:
    """Flips if an async function of any module of this directory reads a version on its loop: a direct call of a
    version reader, or of a sync helper over one (its own, or a support module's imported by name)."""
    trees = {
        path.stem: ast.parse(path.read_text(encoding="utf-8")) for path in sorted(Path(__file__).parent.glob("*.py"))
    }
    support = {name: module_readers(tree) for name, tree in trees.items() if not name.startswith("test_")}
    found = {
        name: reads for name, tree in trees.items() if (reads := loop_reads(tree, imported=_imported(tree, support)))
    }
    assert found == {}, found


def test_the_walker_finds_a_read_put_back_on_a_loop() -> None:
    """Flips if the walker misses a reader called on a loop directly, through a sync helper, through a method or
    through a support module's helper, or flags one handed to a thread: so the check above cannot pass by seeing
    nothing."""
    planted = ast.parse(
        "def _whole(store):\n"
        "    return held_parts(store.root, store.current.name, 'results')\n"
        "def _over_whole(store):\n"
        "    return _whole(store)\n"
        "class World:\n"
        "    def votes(self):\n"
        "        with read_version(self.root, 'v') as mapped:\n"
        "            return mapped.tables\n"
        "async def directly(store):\n"
        "    return keyed_version_rows(store.root, 'v', None, None)\n"
        "async def through_helpers(store):\n"
        "    return _over_whole(store)\n"
        "async def through_a_method(world):\n"
        "    return world.votes()\n"
        "async def through_support(world):\n"
        "    return record_entries(world, None)\n"
        "async def on_a_thread(store, world):\n"
        "    await asyncio.to_thread(_over_whole, store)\n"
        "    await asyncio.to_thread(world.votes)\n"
        "    return await asyncio.to_thread(lambda: held_parts(store.root, 'v', 'results'))\n"
    )
    found = loop_reads(planted, imported=frozenset({"record_entries"}))
    assert {name.split(":")[0]: reads for name, reads in found.items()} == {
        "directly": ["keyed_version_rows"],
        "through_helpers": ["_over_whole"],
        "through_a_method": ["votes"],
        "through_support": ["record_entries"],
    }
