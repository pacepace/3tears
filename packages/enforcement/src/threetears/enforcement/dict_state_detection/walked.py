"""the modules one run of the dict-state check walks, parsed once, and their call-scoped classes, decided once.

The runner hands one :class:`WalkedTrees` to every walk over the same roots. Before 2026-12-14 each walk parsed its
roots again (the shared parse cache keeps only the first 8 MiB of source, so most of 3tears was parsed three times a
run) and the call-scope proof ran twice over the same trees; the repo's own check took 262-369 s and passed 600 s on
a slower host.
"""

from __future__ import annotations

import ast
from functools import cached_property
from pathlib import Path

from threetears.enforcement.common import iter_python_files, parse_python_file

from threetears.enforcement.dict_state_detection.call_scope import call_scoped_classes

__all__ = ["WalkedTrees"]


class WalkedTrees:
    """every module under ``roots`` (a directory, or one module), parsed once, for one run of the check.

    Held by the run and dropped with it: nothing here outlives the walks that share it.

    :param roots: the trees to walk, in the order every walk reports them
    :ptype roots: tuple[Path, ...]
    """

    def __init__(self, roots: tuple[Path, ...]) -> None:
        self.roots = roots

    @cached_property
    def modules(self) -> tuple[tuple[Path, Path, ast.Module], ...]:
        """each module that parses, as ``(root, path, tree)``: root-major, then in :func:`iter_python_files` order.

        :return: the modules
        :rtype: tuple[tuple[Path, Path, ast.Module], ...]
        """
        found: list[tuple[Path, Path, ast.Module]] = []
        for root in self.roots:
            for module_path in [root] if root.is_file() else list(iter_python_files(root)):
                tree = parse_python_file(module_path)
                if tree is not None:
                    found.append((root, module_path, tree))
        return tuple(found)

    @cached_property
    def call_scoped(self) -> frozenset[str]:
        """the classes whose every instance lives and dies inside one call, across every module here.

        :return: the call-scoped class names
        :rtype: frozenset[str]
        """
        return call_scoped_classes(tree for _, _, tree in self.modules)
