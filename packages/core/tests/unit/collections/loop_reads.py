"""Which async functions of a test module read files on their event loop: the walker behind
``test_copy_tests_read_files_off_the_loop`` and ``test_shared_copy``'s own check.

**Why** (2026-12-25): an async test that maps a copy's version, lists its parts, or reads a part, a delta file, a
file set's file or a volume full in its own body holds the loop for as long as the pages take to fault in, and from a
cold page cache that is past the loop-stall guard's 0.25 s whatever the file's row count (a 5,000-row read failed a
test on a busy pool runner). The guard sees it only when the host is slow; this sees it every run."""

from __future__ import annotations

import ast
from collections.abc import Iterator

#: what maps a copy's version, reads its manifest or reads its parts, in this process
VERSION_READERS = frozenset(
    {"read_version", "held_parts", "keyed_version_rows", "record_version_entries", "version_files", "version_parts"}
)

#: what reads a file in this process: a version's, and any other a test reads (a delta file, a delta list's block, a
#: file set's file or ``live.json``, a volume full), whole (``read_bytes``, ``read_text``) or mapped (``memory_map``,
#: ``open_file``). An IPC file opened over bytes already read (``open_file(BufferReader(...))``) is named too: its
#: decode is the test's own work, kept off the loop with the read
FILE_READERS = VERSION_READERS | {"read_bytes", "read_text", "memory_map", "open_file"}


def _own_nodes(function: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[ast.AST]:
    """every node of ``function``'s own body: a nested function or lambda is not its body (it runs where it is
    handed, a thread in these tests)."""
    pending: list[ast.AST] = list(function.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def _calls(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[tuple[bool, str]]:
    """the calls ``function``'s own body makes: (called as an attribute, the name)."""
    found: set[tuple[bool, str]] = set()
    for node in _own_nodes(function):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                found.add((False, node.func.id))
            elif isinstance(node.func, ast.Attribute):
                found.add((True, node.func.attr))
    return found


def _reads(calls: set[tuple[bool, str]], readers: frozenset[str], functions: set[str], methods: set[str]) -> list[str]:
    return sorted(
        name for attribute, name in calls if name in readers or (name in methods if attribute else name in functions)
    )


def _sync_readers(tree: ast.Module, readers: frozenset[str], imported: frozenset[str]) -> tuple[set[str], set[str]]:
    """the sync functions and the methods of ``tree`` that call a reader, at any depth."""
    defined = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)]
    method_names = {
        item.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        for item in node.body
        if isinstance(item, ast.FunctionDef)
    }
    functions, methods = set(imported), set[str]()
    grew = True
    while grew:
        grew = False
        for node in defined:
            if node.name not in functions | methods and _reads(_calls(node), readers, functions, methods):
                (methods if node.name in method_names else functions).add(node.name)
                grew = True
    return functions, methods


def module_readers(tree: ast.Module, readers: frozenset[str] = FILE_READERS) -> frozenset[str]:
    """the sync functions of a support module that call a reader, so a test importing one by name is judged by it."""
    functions, _ = _sync_readers(tree, readers, frozenset())
    return frozenset(functions)


def loop_reads(
    tree: ast.Module, readers: frozenset[str] = FILE_READERS, imported: frozenset[str] = frozenset()
) -> dict[str, list[str]]:
    """each async function of ``tree`` whose own body calls a reader, and what it calls: a name in ``readers`` (by
    name or as an attribute), a sync function or method of ``tree`` that calls one at any depth, or one of
    ``imported`` (a support module's readers, imported by name). A call handed to ``asyncio.to_thread`` is an argument,
    not a call, so it is never one."""
    functions, methods = _sync_readers(tree, readers, imported)
    found: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            called = _reads(_calls(node), readers, functions, methods)
            if called:
                found[f"{node.name}:{node.lineno}"] = called
    return found
