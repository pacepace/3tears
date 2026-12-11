"""enforcement: every error class of a package that runs pool jobs crosses a process boundary as itself.

**Why.** A worker pool sends a job's error back pickled, and Python rebuilds an exception by calling ``type(*args)``.
An error whose ``__init__`` takes its facts and hands ``super().__init__`` only the message it builds from them
(``keyed_parts.MisshapenTableError(rule, found)``) cannot be rebuilt: the serving process's result thread raises, and
the whole pool is broken (``BrokenProcessPool``) and replaced for one job's typed refusal. The fix is
``threetears.interfaces.errors.PicklesWhole``; this gate holds every class to it.

**Which classes.** Every exception class defined at module top in the packages whose code runs jobs in a pool: core
(both pools live there) and each package whose source names ``SharedArrowPool`` or ``ProcessWorkers``, found by reading
``packages/*/src``, so a package that starts running pool jobs joins the gate by itself.

**How each is built.** By its own ``__init__``, never around it: a class taking only a message gets one; a class whose
required parameters are plain (text, numbers, sequences, an error) gets them filled from their annotations; the rest
are built by :data:`_BUILDS`. A class none of these can build fails here, naming itself: add its build. Each is then
pickled and unpickled and must come back as its own type with the same text and ``args``.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import pickle
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from uuid import UUID

import pytest

_REPO_ROOT: Final = Path(__file__).resolve().parents[2]

#: what names a package as running pool jobs
_POOL_NAMES: Final = ("SharedArrowPool", "ProcessWorkers")

#: a plain required parameter's value, by its annotation as written
_PLAIN: Final[dict[str, Any]] = {
    "str": "a fact",
    "str | None": "a fact",
    "int": 3,
    "int | None": 3,
    "float": 1.5,
    "float | None": 1.5,
    "bool": True,
    "bytes": b"a body",
    "object": "a fact",
    "Any": "a fact",
    "BaseException": ValueError("the cause"),
    "Exception": ValueError("the cause"),
    "ValueError": ValueError("the cause"),
    "TimeoutError": TimeoutError("the deadline"),
}

#: the sequence annotations a required parameter is filled with two texts for
_SEQUENCES: Final = ("tuple[str, ...]", "Sequence[str]", "Iterable[str]", "list[str]")


#: a build: given the class the walk found (by its qualified name in :data:`_BUILDS`), an instance of it, built by
#: calling that class. The class comes from the walk, never named again here, so a private one
#: (``threetears.search.standalone._Exhausted``) is built without reading its name out of its module
_Build = Callable[[Any], BaseException]


def _search_failure(kind: Any) -> BaseException:
    errors = importlib.import_module("threetears.search.contracts.errors")
    built: BaseException = kind("a refusal", spend=errors.Spend())
    return built


def _exhausted(kind: Any) -> BaseException:
    errors = importlib.import_module("threetears.search.contracts.errors")
    built: BaseException = kind(errors.TimedOut("a refusal", spend=errors.Spend()), attempts=2, upstream_fault=True)
    return built


def _lock_lost(kind: Any) -> BaseException:
    lock = importlib.import_module("threetears.core.coordination.distributed_lock")
    built: BaseException = kind("a key", lock.LockLossReason.TAKEN)
    return built


def _misshapen(kind: Any) -> BaseException:
    keyed_parts = importlib.import_module("threetears.core.collections.keyed_parts")
    rule = keyed_parts.PartRule(table="t", key=("state", "id"), scope_column="state")
    built: BaseException = kind(rule, "no locator part")
    return built


def _prefix_not_leading(kind: Any) -> BaseException:
    built: BaseException = kind("t", {"state": "VT"})
    return built


def _change_conflict(kind: Any) -> BaseException:
    errors = importlib.import_module("threetears.core.backends.git.errors")
    built: BaseException = kind([errors.ConflictedRow("t", {"id": "1"}, "changed")])
    return built


def _index_duplicates(kind: Any) -> BaseException:
    health = importlib.import_module("threetears.core.ddl.index_health")
    index = health.UnusableIndex("s", "t", "t_key", True, "CREATE UNIQUE INDEX t_key ON s.t (id)", None, ("id",))
    built: BaseException = kind(index, [(("a",), 2)])
    return built


def _purge_incomplete(kind: Any) -> BaseException:
    checkpoint = importlib.import_module("threetears.langgraph.checkpoint")
    failure = checkpoint.CheckpointCacheError("L2 delete failed")
    built: BaseException = kind("a thread's checkpoints", [failure])
    return built


def _partly_staged(kind: Any) -> BaseException:
    built: BaseException = kind(ValueError("the cause"), None)
    return built


def _advance_not_listed(kind: Any) -> BaseException:
    cut_claims = importlib.import_module("threetears.core.collections.cut_claims")
    built: BaseException = kind(cut_claims.CutKey("a set", "a cut"), {"t": "7"}, None)
    return built


def _cut_failure(kind: Any) -> BaseException:
    cut_claims = importlib.import_module("threetears.core.collections.cut_claims")
    built: BaseException = kind(cut_claims.FailedBy.CUT_WORK, ValueError("the cause"))
    return built


def _full_below_set(kind: Any) -> BaseException:
    cut_claims = importlib.import_module("threetears.core.collections.cut_claims")
    built: BaseException = kind(cut_claims.CutKey("a set", "a cut"), {"t": "inc:7"}, {"t": "inc:9"})
    return built


def _version_listed_otherwise(kind: Any) -> BaseException:
    built: BaseException = kind(
        "a set",
        "a cut",
        4,
        5,
        {"t": "inc:7"},
        {"t": "inc:9"},
        "the version listed was written by a version's changes, not a full",
    )
    return built


def _epoch_held(kind: Any) -> BaseException:
    built: BaseException = kind("a message", table="t", entry=None)
    return built


def _count_mismatch(kind: Any) -> BaseException:
    built: BaseException = kind("a message", declared=(2, 3), committed=(2, 1), rows=3)
    return built


#: the classes whose required parameters are not plain, each with how it is built
_BUILDS: Final[dict[str, _Build]] = {
    "threetears.core.collections.keyed_parts.MisshapenTableError": _misshapen,
    "threetears.core.coordination.distributed_lock.LockLost": _lock_lost,
    "threetears.core.collections.base.PrefixNotLeadingError": _prefix_not_leading,
    "threetears.core.backends.git.errors.ChangeConflictError": _change_conflict,
    "threetears.core.ddl.index_health.IndexDuplicateKeysError": _index_duplicates,
    "threetears.search.standalone._Exhausted": _exhausted,
    "threetears.langgraph.checkpoint.CheckpointPurgeIncompleteError": _purge_incomplete,
    "threetears.core.collections.copy_follower._PartlyStaged": _partly_staged,
    "threetears.core.collections.cut_claims.AdvanceNotListedError": _advance_not_listed,
    "threetears.core.collections.cut_claims.CutFailure": _cut_failure,
    "threetears.core.collections.cut_updates.FullBelowSetError": _full_below_set,
    "threetears.core.collections.file_set_files.VersionListedOtherwiseError": _version_listed_otherwise,
    "threetears.core.exceptions.CommittedEpochHeldError": _epoch_held,
    "threetears.core.exceptions.LoadCountMismatchError": _count_mismatch,
    **{
        f"threetears.search.contracts.errors.{name}": _search_failure
        for name in (
            "SearchFailure",
            "RateLimited",
            "QuotaExhausted",
            "AuthFailed",
            "TimedOut",
            "TransportFailed",
            "MalformedResponse",
            "LocalCapExceeded",
        )
    },
}


def _plain(annotation: str) -> Any:
    """a plain required parameter's value by its annotation; LookupError for one that is not plain."""
    if annotation in _PLAIN:
        return _PLAIN[annotation]
    if annotation in _SEQUENCES:
        return ("first", "second")
    if annotation == "UUID":
        return UUID(int=7)
    if annotation == "datetime":
        return datetime(2026, 12, 2, tzinfo=UTC)
    raise LookupError(annotation)


def _pool_packages() -> list[Path]:
    """each package's ``src`` whose code runs pool jobs: core, and each naming a pool."""
    found = []
    for src in sorted(_REPO_ROOT.glob("packages/*/src")):
        if src.parent.name == "core" or any(
            name in path.read_text() for path in src.rglob("*.py") for name in _POOL_NAMES
        ):
            found.append(src)
    return found


def _error_modules(src: Path) -> Iterator[str]:
    """each module under ``src`` that defines a class at module top."""
    for path in sorted(src.rglob("*.py")):
        tree = ast.parse(path.read_text())
        if not any(isinstance(node, ast.ClassDef) for node in tree.body):
            continue
        parts = path.relative_to(src).with_suffix("").parts
        yield ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _error_classes() -> list[type[BaseException]]:
    found: dict[str, type[BaseException]] = {}
    for src in _pool_packages():
        for name in _error_modules(src):
            module = importlib.import_module(name)
            for held in vars(module).values():
                if inspect.isclass(held) and issubclass(held, BaseException) and held.__module__ == name:
                    found[f"{name}.{held.__qualname__}"] = held
    return [found[name] for name in sorted(found)]


_CLASSES: Final = _error_classes()


def _qualified(kind: type[BaseException]) -> str:
    return f"{kind.__module__}.{kind.__qualname__}"


def _built(kind: type[BaseException]) -> BaseException:
    """an instance of ``kind``, by its own ``__init__``."""
    build = _BUILDS.get(_qualified(kind))
    if build is not None:
        return build(kind)
    if not inspect.isfunction(kind.__init__):
        return kind("a message")
    args: list[Any] = []
    kwargs: dict[str, Any] = {}
    for name, param in inspect.signature(kind).parameters.items():
        if param.kind is param.VAR_POSITIONAL:
            if not args:
                args.append("a message")
            continue
        if param.kind is param.VAR_KEYWORD or param.default is not param.empty:
            continue
        annotation = "str" if param.annotation is param.empty else str(param.annotation)
        try:
            value = _plain(annotation)
        except LookupError:
            pytest.fail(
                f"{_qualified(kind)}: parameter {name!r} is {annotation!r}, not plain: add its build to _BUILDS"
            )
        if param.kind is param.KEYWORD_ONLY:
            kwargs[name] = value
        else:
            args.append(value)
    return kind(*args, **kwargs)


def test_the_gate_finds_the_pool_packages() -> None:
    """the walk reaches core and each package running pool jobs, and finds the errors a pool job is known to raise."""
    names = {src.parent.name for src in _pool_packages()}
    assert {"core", "geo"} <= names
    qualified = {_qualified(kind) for kind in _CLASSES}
    assert "threetears.core.collections.keyed_parts.MisshapenTableError" in qualified
    assert "threetears.core.arrow_keys.PartNotInKeyOrderError" in qualified


def test_every_build_names_a_class_the_gate_finds() -> None:
    """a build for a class that is gone, or outside the walk, is stale."""
    qualified = {_qualified(kind) for kind in _CLASSES}
    assert sorted(set(_BUILDS) - qualified) == []


@pytest.mark.parametrize("kind", _CLASSES, ids=_qualified)
def test_an_error_round_trips_as_itself(kind: type[BaseException]) -> None:
    """pickled and unpickled, as a pool's worker sends it back, the error is its own type with its text and args."""
    error = _built(kind)
    try:
        rebuilt = pickle.loads(pickle.dumps(error))
    except Exception as exc:  # prawduct:allow prawduct/broad-except -- the failure is the finding, named
        pytest.fail(f"{_qualified(kind)} does not round trip: {type(exc).__name__}: {exc}; mix in PicklesWhole")
    assert type(rebuilt) is kind
    assert str(rebuilt) == str(error)
    assert rebuilt.args == error.args
