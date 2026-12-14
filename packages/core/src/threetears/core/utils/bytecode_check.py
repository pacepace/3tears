"""Refuse an image whose Python would compile modules at run time.

The images set ``PYTHONDONTWRITEBYTECODE``, so a module without its ``.pyc`` is compiled from source by every
process that imports it, and the result is thrown away. Measured 2026-11-28 before bytecode was compiled at build:
importing the ENR pod's serve module cost 34 CPU-seconds, and identity's healthcheck, run every 10 s, about 7
CPU-seconds a probe.

Run at the end of an image build with the modules its processes import::

    python -m threetears.core.utils.bytecode_check threetears.core aibots_reports.pod.serve

It imports each, then exits 1 naming every loaded module whose ``.pyc`` is missing.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys

__all__ = ["main"]


def _missing_bytecode(names: list[str]) -> list[str]:
    """import ``names``, then every loaded module whose source has no ``.pyc`` beside it.

    :param names: the modules to import
    :ptype names: list[str]
    :return: the source paths with no compiled bytecode, sorted
    :rtype: list[str]
    """
    for name in names:
        importlib.import_module(name)
    missing = []
    for module in list(sys.modules.values()):
        source = getattr(module, "__file__", None)
        if not source or not source.endswith(".py"):
            continue
        cached = importlib.util.cache_from_source(source)
        if not os.path.exists(cached):
            missing.append(source)
    return sorted(missing)


def main(argv: list[str]) -> int:
    """the check: 0 when every module the named imports load is compiled, else 1.

    :param argv: the modules to import
    :ptype argv: list[str]
    :return: the exit code
    :rtype: int
    """
    if not argv:
        sys.stderr.write("usage: python -m threetears.core.utils.bytecode_check <module> [<module> ...]\n")
        return 2
    missing = _missing_bytecode(argv)
    if missing:
        sys.stderr.write(
            f"{len(missing)} imported modules have no compiled bytecode, so every process compiles them at start:\n"
        )
        for source in missing[:20]:
            sys.stderr.write(f"  {source}\n")
        sys.stderr.write("compile at build: uv --compile-bytecode / UV_COMPILE_BYTECODE=1, python -m compileall\n")
        return 1
    sys.stdout.write(f"bytecode: every module {', '.join(argv)} loads is compiled\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
