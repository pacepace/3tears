"""The package root stays cheap: ``import threetears.evals`` loads none of the engine, and the quick path's names load
on first use. So do the schema, kernel and host-contract roots: each loads nothing below it, and one name from it loads
only what that name needs.

A host imports ``threetears.evals`` for ``PUBLIC_ROOTS`` or to reach a root (``from threetears.evals import ops``); the
quick path's ladder (``Eval``, ``Judge``, ``Model``, ...) is served by the root's module ``__getattr__`` from the
module defining each, so none of it is imported until a name is asked for. The job lease's numbers, which a host's
config reads to size its database pool, load nothing beyond ``schema``. Each probe runs in a fresh interpreter,
since a module another test imported first would read as loaded.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from importlib import import_module
from pathlib import Path

import pytest

import threetears.evals

#: The quick path's names at the package root, the ladder a newcomer climbs.
LADDER = ("Answer", "Eval", "Example", "Judge", "Log", "Model", "Result", "World", "grader")

#: The names the root holds beside the ladder: the package's own metadata (its roots, extras, version and tiers), not
#: rungs of it.
PACKAGE_METADATA = ("PUBLIC_ROOTS", "ROOT_EXTRAS", "RootExtra", "__version__", "declared_names", "surface_tier")

_PROBE = """\
import sys
import threetears.evals
loaded = sorted(m for m in sys.modules if m.startswith("threetears.evals."))
print(",".join(loaded))
"""


def _loaded_after(probe: str) -> list[str]:
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr
    return [name for name in done.stdout.strip().split(",") if name]


def test_importing_the_package_loads_none_of_the_engine() -> None:
    assert _loaded_after(_PROBE) == []


def test_a_root_reached_through_the_package_loads_no_quick_path() -> None:
    loaded = _loaded_after(_PROBE.replace("import threetears.evals\n", "from threetears.evals import schema\n"))

    assert not [name for name in loaded if name.startswith("threetears.evals.quick")]


def test_the_job_lease_numbers_load_no_engine_module_beyond_schema() -> None:
    """A host sizing its database pool reads the lease's numbers as its config loads, so they pull in no kernel."""
    loaded = _loaded_after(
        _PROBE.replace(
            "import threetears.evals\n",
            "from threetears.evals.schema import DEFAULT_JOB_LEASE_S, JOB_LEASE_RENEWAL_FRACTION, LEASE_POOL_WORKERS\n",
        )
    )

    assert "threetears.evals.schema.job_lease" in loaded, "the probe imported nothing, so this says nothing"
    assert [name for name in loaded if not name.startswith("threetears.evals.schema")] == []


#: The public roots below the package that serve every name of ``__all__`` from its defining module on first read.
LAZY_ROOTS = ("threetears.evals.schema", "threetears.evals.kernel", "threetears.evals.kernel.host")


@pytest.mark.parametrize("root", LAZY_ROOTS)
def test_importing_a_lazy_root_loads_nothing_below_it(root: str) -> None:
    """An import written back into a root's body, or into a package above it, loads its module here."""
    parents = [parent for parent in LAZY_ROOTS if root.startswith(f"{parent}.")]

    assert _loaded_after(_PROBE.replace("import threetears.evals\n", f"import {root}\n")) == [*parents, root]


@pytest.mark.parametrize(
    ("root", "name", "defined_in"),
    [
        ("threetears.evals.schema", "current_cell_identity", "threetears.evals.schema.traces"),
        ("threetears.evals.schema", "ExternalSpend", "threetears.evals.schema.external_spend"),
        ("threetears.evals.kernel", "running_job", "threetears.evals.kernel.job_context"),
        ("threetears.evals.kernel.host", "ApparatusError", "threetears.evals.kernel.host.apparatus"),
    ],
)
def test_a_small_name_loads_its_module_and_nothing_else(root: str, name: str, defined_in: str) -> None:
    """A host's tool layer imports one of these and pays for it alone: no stored model (``schema.models``), no kernel.

    ``ApparatusError`` crosses two roots, since Python runs ``kernel`` before ``kernel.host``: an eager import in
    either one loads more than is listed here.
    """
    parents = [parent for parent in LAZY_ROOTS if root.startswith(f"{parent}.")]
    loaded = _loaded_after(_PROBE.replace("import threetears.evals\n", f"from {root} import {name}\n"))

    assert loaded == [*parents, root, defined_in]


def _typed_imports(root: str) -> dict[str, str]:
    """Each name a root imports for the type checker alone, by the module it names as defining it."""
    path = import_module(root).__file__
    assert path is not None
    return {
        alias.name: node.module or ""
        for block in ast.parse(Path(path).read_text(encoding="utf-8")).body
        if isinstance(block, ast.If) and isinstance(block.test, ast.Name) and block.test.id == "TYPE_CHECKING"
        for node in block.body
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }


@pytest.mark.parametrize("root", LAZY_ROOTS)
def test_a_lazy_root_serves_every_declared_name_as_its_defining_module_holds_it(root: str) -> None:
    """What a host imports, what its type checker sees and what the defining module holds are one object, for every
    name of ``__all__``: a name dropped from the root's map, or mapped to a module holding something else, is named
    here. A map entry naming a module that only re-imports the name passes: it serves the same object, at the cost of
    loading one module more."""
    module = import_module(root)
    typed = _typed_imports(root)

    assert sorted(typed) == sorted(module.__all__)
    assert [name for name in module.__all__ if not hasattr(module, name)] == []
    assert [
        name for name in module.__all__ if getattr(module, name) is not getattr(import_module(typed[name]), name)
    ] == []


@pytest.mark.parametrize("root", LAZY_ROOTS)
def test_a_lazy_root_refuses_a_name_it_does_not_export(root: str) -> None:
    with pytest.raises(AttributeError, match="has no attribute 'NoSuchName'"):
        _ = import_module(root).NoSuchName


def test_asking_for_a_ladder_name_loads_the_quick_path() -> None:
    loaded = _loaded_after(_PROBE.replace("import threetears.evals\n", "from threetears.evals import Eval\n"))

    assert "threetears.evals.quick.contract" in loaded


@pytest.mark.parametrize("name", LADDER)
def test_each_ladder_name_is_served_from_the_module_defining_it(name: str) -> None:
    # The one Model is the completion client's (threetears.evals.providers); every other rung is the quick path's.
    home = "threetears.evals.providers." if name == "Model" else "threetears.evals.quick."
    assert getattr(threetears.evals, name).__module__.startswith(home)


def test_the_root_declares_the_ladder_and_no_more_than_ten_names_of_it() -> None:
    """The root's ``__all__`` is the ladder and at most ten names of it, and the root holds each.

    Each name is read by name: ``dir()`` lists a lazily served one only once read (a freeze's start reads every name
    ``dir()`` lists, ``tests/enforcement/test_lazy_names_unlisted.py``).
    """
    ladder = [name for name in threetears.evals.__all__ if name not in PACKAGE_METADATA]

    assert sorted(ladder) == sorted(LADDER)
    assert len(ladder) <= 10
    assert all(hasattr(threetears.evals, name) for name in LADDER)


def test_a_name_the_root_does_not_serve_is_refused_as_any_module_refuses_it() -> None:
    with pytest.raises(AttributeError, match="has no attribute 'run_eval'"):
        _ = threetears.evals.run_eval
