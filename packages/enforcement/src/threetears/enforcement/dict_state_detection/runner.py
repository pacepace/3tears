"""pytest-friendly orchestration for dict-state-detection enforcement.

a single :func:`run_dict_state_enforcement` entry point lets each
consumer's thin shell invoke either of the two walkers (detection /
allowlist-integrity) or both. the runner is the policy point: it
resolves src roots, applies the in-code allowlist + known-violations
filtering, runs the stale-entry meta-walker, optionally applies a
file-based exemption list, emits the standardised report, and either
raises :func:`pytest.fail` or returns silently according to the
configured mode.

accepted ``walker`` values:

- ``"detect"``: only the dict-state detector runs; stale-entry check
  is skipped.
- ``"allowlist_integrity"``: only the stale-entry meta-walker runs;
  detection violations are not surfaced (used by repos that want a
  separate hygiene test, but in practice the same single entry point
  with ``"all"`` is enough).
- ``"all"`` (default): both walkers run; their violations share the
  same report.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from threetears.enforcement.common import (
    Exemption,
    MODE_REPORT,
    MODE_STRICT,
    Violation,
    apply_exemptions,
    discover_src_roots,
    emit_report,
    iter_python_files,
    parse_exemptions_with_rationale,
    parse_python_file,
    resolve_mode,
)
from threetears.enforcement.dict_state_detection.call_scope import call_scoped_classes

from threetears.enforcement.dict_state_detection.config import (
    DictStateConfig,
)
from threetears.enforcement.dict_state_detection.mutation import (
    find_mutated_state_violations,
    find_stale_immutable_debts,
    is_non_serving,
    without_call_scoped,
)
from threetears.enforcement.dict_state_detection.walkers import (
    filter_against_allowlist,
    find_dict_state_violations,
    find_stale_allowlist_entries,
)

__all__ = ["run_dict_state_enforcement"]


_VALID_WALKERS: frozenset[str] = frozenset(
    {
        "detect",
        "allowlist_integrity",
        "all",
    }
)


def run_dict_state_enforcement(
    config: DictStateConfig,
    walker: str = "all",
) -> None:
    """run the configured walker(s), apply allowlist/exemptions, fail if strict.

    :param config: per-repo enforcement config
    :ptype config: DictStateConfig
    :param walker: which walker(s) to invoke; one of ``"detect"``,
        ``"allowlist_integrity"``, ``"all"``
    :ptype walker: str
    :raises ValueError: ``walker`` is not in the accepted set
    :raises pytest.fail.Exception: in strict mode with violations
    """
    if walker not in _VALID_WALKERS:
        raise ValueError(f"walker must be one of {sorted(_VALID_WALKERS)}, got {walker!r}")

    src_roots = _resolve_src_roots(config)
    aggregated: list[Violation] = []

    if walker in {"detect", "all"}:
        # the detection walks read the same workspace: each module is parsed once for all of them, and the call-scoped
        # classes of a set of roots (a cross-module analysis, the dearest part of the run) are decided once
        walk = _Walk()
        detection = find_dict_state_violations(
            src_roots, config.repo_root, modules=walk.modules(tuple(root for root in src_roots if not root.is_file()))
        )
        detection = [
            violation for violation in detection if not is_non_serving(violation.file, config.non_serving_roots)
        ]
        true_violations, _allowed = filter_against_allowlist(
            detection,
            config.allowlist,
            config.known_violations,
            config.repo_root,
        )
        if config.immutable_widened and true_violations:
            # decision 46: an object that lives and dies inside one call is no persistent state
            true_violations = without_call_scoped(true_violations, src_roots, scoped=walk.scoped(src_roots))
        aggregated.extend(true_violations)
        if config.immutable_roots:
            mutated = find_mutated_state_violations(
                config.immutable_roots,
                config.repo_root,
                widened=config.immutable_widened,
                non_serving=config.non_serving_roots,
                modules=walk.modules(config.immutable_roots),
                scoped=walk.scoped(config.immutable_roots) if config.immutable_widened else None,
            )
            changed, _tracked = filter_against_allowlist(
                mutated, (), config.immutable_known_violations, config.repo_root
            )
            aggregated.extend(changed)

    if walker in {"allowlist_integrity", "all"}:
        aggregated.extend(
            find_stale_immutable_debts(
                config.immutable_roots,
                config.immutable_known_violations,
                config.repo_root,
                widened=config.immutable_widened,
                non_serving=config.non_serving_roots,
            )
        )
        aggregated.extend(
            find_stale_allowlist_entries(
                src_roots,
                config.allowlist,
                config.known_violations,
                config.repo_root,
            )
        )

    exemptions = _load_exemptions(config.exemptions_path)
    filtered = apply_exemptions(aggregated, exemptions, config.repo_root)

    mode = resolve_mode(config.mode_env_var, default=MODE_STRICT)

    report = emit_report(
        filtered,
        src_roots,
        exemptions,
        mode,
        config.repo_root,
        domain=f"dict_state_detection.{walker}",
    )
    print(report, file=sys.stderr)

    if mode == MODE_REPORT:
        return
    if filtered:
        pytest.fail(f"dict-state-detection enforcement found {len(filtered)} violation(s):\n{report}")


class _Walk:
    """one run's parse of the workspace: each root's modules parsed once, and the call-scoped classes of a set of
    roots decided once, for every detection walk of the run (dropped with the run)."""

    def __init__(self) -> None:
        self._by_root: dict[Path, list[tuple[Path, ast.Module]]] = {}
        self._scoped: dict[tuple[Path, ...], frozenset[str]] = {}

    def modules(self, roots: tuple[Path, ...]) -> list[tuple[Path, ast.Module]]:
        """every module under ``roots`` (a root that is a file is its own module), parsed, in walk order.

        :param roots: the trees (directories or single modules)
        :ptype roots: tuple[Path, ...]
        :return: each module's path and tree; one that does not parse is left out
        :rtype: list[tuple[Path, ast.Module]]
        """
        found: list[tuple[Path, ast.Module]] = []
        for root in roots:
            if root not in self._by_root:
                paths = [root] if root.is_file() else list(iter_python_files(root))
                self._by_root[root] = [
                    (module_path, tree) for module_path in paths if (tree := parse_python_file(module_path)) is not None
                ]
            found.extend(self._by_root[root])
        return found

    def scoped(self, roots: tuple[Path, ...]) -> frozenset[str]:
        """the call-scoped classes of the modules under ``roots`` (:func:`call_scoped_classes`).

        :param roots: the trees a class's uses are looked for in
        :ptype roots: tuple[Path, ...]
        :return: their names
        :rtype: frozenset[str]
        """
        if roots not in self._scoped:
            self._scoped[roots] = call_scoped_classes(tree for _, tree in self.modules(roots))
        return self._scoped[roots]


def _resolve_src_roots(config: DictStateConfig) -> tuple[Path, ...]:
    """pick the src roots to scan.

    explicit ``config.src_roots`` wins; otherwise we walk the path-dep
    graph so the walker sees siblings declared as workspace members
    or path-deps. this is the option-B behaviour described in the
    task plan.

    :param config: per-repo enforcement config
    :ptype config: DictStateConfig
    :return: src roots to scan
    :rtype: tuple[Path, ...]
    """
    if config.src_roots is not None:
        return config.src_roots
    return discover_src_roots(config.repo_root)


def _load_exemptions(path: Path | None) -> list[Exemption]:
    """load exemptions from ``path``, or return ``[]`` when ``path`` is None.

    :param path: exemption file path, or ``None`` to skip loading
    :ptype path: Path | None
    :return: parsed exemption entries (empty when ``path`` is None)
    :rtype: list[Exemption]
    :raises FileNotFoundError: ``path`` is set but does not exist
    """
    if path is None:
        return []
    return parse_exemptions_with_rationale(path)
