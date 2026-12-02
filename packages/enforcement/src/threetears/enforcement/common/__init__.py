"""Shared scaffolding for 3tears-enforcement domain scanners.

Public API re-exports the helpers that domain modules depend on so a
domain can ``from threetears.enforcement.common import ...`` without
reaching into submodule paths.
"""

from threetears.enforcement.common.ast_helpers import (
    clear_parse_cache,
    iter_python_files,
    nodes_by_type,
    note_unscanned,
    parse_python_file,
    parse_python_path,
    relative_posix_path,
    remembered_walks,
    walk_tree,
    is_private_name,
    kept_for,
    is_logger_call,
    is_suppress_call,
    dotted,
    callee_names,
    receiver,
    argument_spellings,
)
from threetears.enforcement.common.collection_registry import (
    CLIENT_KEYWORDS,
    CLIENT_SPELLINGS,
    L2_BINDER_METHODS,
    REGISTRY_CTOR,
    constructed_registries,
    constructed_registry_lines,
    l2_live_registries,
    names_a_live_client,
)
from threetears.enforcement.common.repo_layout import (
    find_repo_root,
    find_local_src_roots,
    find_local_test_roots,
)
from threetears.enforcement.common.pyproject_discovery import (
    discover_src_roots,
    PyprojectError,
)
from threetears.enforcement.common.git_layout import (
    find_worktree_root,
    repo_identity,
)
from threetears.enforcement.common.inheritance import (
    ClassBaseGraph,
    collect_class_base_graph,
    extract_base_names,
    transitively_subclasses_any,
)
from threetears.enforcement.common.exemptions import (
    Exemption,
    parse_exemptions_with_rationale,
    apply_exemptions,
    ExemptionError,
)
from threetears.enforcement.common.modes import (
    MODE_REPORT,
    MODE_STRICT,
    resolve_mode,
    ModeError,
)
from threetears.enforcement.common.source_modules import (
    import_bindings,
    import_entries,
    module_name,
    module_string_constants,
)
from threetears.enforcement.common.violations import (
    Violation,
)
from threetears.enforcement.common.reports import (
    emit_report,
)

__all__ = [
    "CLIENT_KEYWORDS",
    "CLIENT_SPELLINGS",
    "ClassBaseGraph",
    "Exemption",
    "ExemptionError",
    "L2_BINDER_METHODS",
    "MODE_REPORT",
    "MODE_STRICT",
    "ModeError",
    "PyprojectError",
    "REGISTRY_CTOR",
    "Violation",
    "apply_exemptions",
    "argument_spellings",
    "callee_names",
    "clear_parse_cache",
    "collect_class_base_graph",
    "constructed_registries",
    "constructed_registry_lines",
    "discover_src_roots",
    "dotted",
    "emit_report",
    "extract_base_names",
    "find_local_src_roots",
    "find_local_test_roots",
    "find_repo_root",
    "find_worktree_root",
    "import_bindings",
    "import_entries",
    "is_logger_call",
    "is_private_name",
    "kept_for",
    "is_suppress_call",
    "iter_python_files",
    "l2_live_registries",
    "module_name",
    "module_string_constants",
    "names_a_live_client",
    "nodes_by_type",
    "note_unscanned",
    "parse_exemptions_with_rationale",
    "parse_python_file",
    "parse_python_path",
    "receiver",
    "relative_posix_path",
    "remembered_walks",
    "walk_tree",
    "repo_identity",
    "resolve_mode",
    "transitively_subclasses_any",
]
