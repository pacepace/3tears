"""configuration dataclass for no-silent-swallow enforcement.

the no-silent-swallow domain enforces a single contract: every
exception handler (and every ``contextlib.suppress(...)`` invocation)
in production code must either log, re-raise, or carry an explicit
``# NOSILENT: <reason>`` marker justifying silence. bare ``except:``
clauses (which catch ``SystemExit`` / ``KeyboardInterrupt`` and are
never correct in production) are flagged unconditionally.

the policy is universal — there is no per-repo override of the
contract itself — but logger conventions vary: most repos use ``log``
or ``logger`` as the receiver name, some use ``LOGGER``, some use
``_log`` / ``_logger``, and a future repo may use a different
convention entirely. the configurable ``logger_names`` /
``logger_methods`` knobs let a consumer extend the recogniser without
forking the walker.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["NoSilentSwallowConfig"]


_DEFAULT_LOGGER_NAMES: frozenset[str] = frozenset(
    {
        "log",
        "logger",
        "_log",
        "_logger",
        "LOGGER",
    }
)

_DEFAULT_LOGGER_METHODS: frozenset[str] = frozenset(
    {
        "debug",
        "info",
        "warning",
        "error",
        "critical",
        "exception",
    }
)

_DEFAULT_NOSILENT_MARKER: str = "# NOSILENT:"

_DEFAULT_CONTAIN_NAMES: frozenset[str] = frozenset({"contain"})

#: what a data path's slow form calls: values made Python one by one, rows written as dicts, a request as JSON
_DEFAULT_SLOW_CALLS: frozenset[str] = frozenset(
    {
        "to_pylist",
        "as_py",
        "to_pydict",
        "save_rows",
        "copy_records_to_table",
        "python_fields",
        "arrow_python_rows",
        "serialize_value",
        "dumps",
        "_converted",
        "_json_text",
        "_copy_payload",
    }
)

#: what counts a slow path (:func:`threetears.observe.slow_path`, and the shared-arrow serving fallback built on it)
_DEFAULT_SLOW_PATH_COUNTERS: frozenset[str] = frozenset({"slow_path", "serving_fallback_counted"})


@dataclass(frozen=True)
class NoSilentSwallowConfig:
    """per-repo config for the no-silent-swallow enforcement domain.

    :ivar repo_root: absolute path to the consumer repo's root (the
        directory containing its top-level ``pyproject.toml``).
    :ivar src_roots: optional explicit src-trees to scan. when
        ``None``, the runner calls
        :func:`threetears.enforcement.common.pyproject_discovery.discover_src_roots`
        so the walker sees every transitively-reachable path-dep src
        tree. set this to override discovery in tests or specialised
        harnesses.
    :ivar exemptions_path: path to
        ``_no_silent_swallow_exemptions.txt``; ``None`` means "no
        exemptions file" (used by tests).
    :ivar mode_env_var: environment variable controlling strict vs
        report mode. defaults to ``THREETEARS_NO_SILENT_SWALLOW_MODE``.
    :ivar logger_names: known receiver names for a logger reference
        (``log``, ``logger``, ``_log``, ``_logger``, ``LOGGER``). a
        bare-name receiver matching one of these counts as a logger
        call when paired with one of the configured methods.
    :ivar logger_methods: method names recognised on a logger. matches
        the python stdlib + ``exception`` (which is ``logging.Logger``
        idiomatic) by default.
    :ivar nosilent_marker: the comment-marker substring that justifies
        a silent handler / suppress. defaults to ``# NOSILENT:``. the
        text after the colon (the "reason") must be non-empty.
    :ivar contain_names: the names the containment helper is called by.
        a broad ``except Exception`` that calls one of them is a
        contained failure (:func:`threetears.observe.contain`).
    :ivar uncontained_pending: repo-relative directories (one per
        package, e.g. ``packages/nats``) whose broad and cancellation
        handlers are not checked yet. the list only shrinks: an entry
        whose directory has no such handler left is itself a
        violation, so a converted package leaves the list in the same
        change. a package not listed is checked, so a new one starts
        inside the gate.
    :ivar data_path_modules: repo-relative globs (``*`` crosses directories) naming the data-path modules, where a
        fallback to a slow path calls :func:`threetears.observe.slow_path` and a marker alone is refused
        (:mod:`threetears.enforcement.no_silent_swallow.slow_paths`). empty: not checked.
    :ivar slow_calls: the functions a slow path calls (``to_pylist``, ``save_rows``, ``dumps``, ...).
    :ivar slow_path_counters: the functions that count a slow path.
    :ivar slow_by_design: ``("path:qualname", reason)`` for each data path slow by design; a stale entry is
        reported.
    """

    repo_root: Path
    src_roots: tuple[Path, ...] | None = None
    exemptions_path: Path | None = None
    mode_env_var: str = "THREETEARS_NO_SILENT_SWALLOW_MODE"
    logger_names: frozenset[str] = field(
        default_factory=lambda: _DEFAULT_LOGGER_NAMES,
    )
    logger_methods: frozenset[str] = field(
        default_factory=lambda: _DEFAULT_LOGGER_METHODS,
    )
    nosilent_marker: str = _DEFAULT_NOSILENT_MARKER
    contain_names: frozenset[str] = field(
        default_factory=lambda: _DEFAULT_CONTAIN_NAMES,
    )
    uncontained_pending: tuple[str, ...] = ()
    data_path_modules: tuple[str, ...] = ()
    slow_calls: frozenset[str] = field(default_factory=lambda: _DEFAULT_SLOW_CALLS)
    slow_path_counters: frozenset[str] = field(default_factory=lambda: _DEFAULT_SLOW_PATH_COUNTERS)
    slow_by_design: tuple[tuple[str, str], ...] = ()
