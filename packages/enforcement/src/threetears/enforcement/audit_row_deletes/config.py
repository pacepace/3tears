"""configuration dataclass for audit-row-delete enforcement.

erasure anonymizes audit rows and never deletes them: the trail must survive a person's erasure
with their personal details masked. The one delete of audit rows is the age-based retention
prune, and the config names it, by ``<repo-relative path>:<qualname>``, so a second delete is a
change to this config a reviewer sees rather than a line nobody reads.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

__all__ = ["DEFAULT_DELETE_HELPERS", "AuditRowDeletesConfig", "is_delete_shaped"]

#: what a callee's name must hold for the walker to keep its call's arguments
_DELETE_SHAPED = re.compile(r"delete|truncate|purge|prune", re.IGNORECASE)

#: the keyed write helpers (``threetears.core.keyed``) that delete a table's rows; a call to one
#: naming an audit table, by literal or by a module-level constant, is a delete of audit rows.
DEFAULT_DELETE_HELPERS: frozenset[str] = frozenset(
    {"delete_before", "delete_keyed", "delete_oldest", "delete_matching"}
)


@dataclass(frozen=True)
class AuditRowDeletesConfig:
    """per-repo config for the audit-row-delete enforcement domain.

    :ivar repo_root: absolute path to the repo's root; every path below is relative to it.
    :ivar src_roots: the ``src`` trees to scan. Empty is itself a violation -- a shell that scans
        nothing has silently stopped enforcing anything.
    :ivar audit_tables: the tables that hold audit rows, by bare (unqualified) name.
    :ivar allowed_deleters: the functions that may delete audit rows, each
        ``<repo-relative path>:<qualname>``. Each must be found, and must hold a delete the walker
        sees: an allowance the walker cannot match is stale, and fails.
    :ivar prune_names: the names of the retention prune; a function on an erasure path that
        refers to one fails.
    :ivar erasure_modules: repo-relative paths of the modules whose every function is an erasure
        path.
    :ivar erasure_functions: further erasure entry points, each ``<repo-relative path>:<qualname>``.
    :ivar delete_helpers: the helper calls that delete a named table's rows. Each name must say
        it deletes (:func:`is_delete_shaped`): the walker keeps the arguments of such calls only,
        so a helper named otherwise would never be read, and the config refuses it.
    :ivar mode_env_var: environment variable controlling strict vs report mode.
    """

    repo_root: Path
    src_roots: tuple[Path, ...]
    audit_tables: frozenset[str]
    allowed_deleters: frozenset[str]
    prune_names: frozenset[str]
    erasure_modules: tuple[str, ...]
    erasure_functions: tuple[str, ...] = ()
    delete_helpers: frozenset[str] = DEFAULT_DELETE_HELPERS
    mode_env_var: str = "THREETEARS_AUDIT_ROW_DELETES_ENFORCEMENT_MODE"

    def __post_init__(self) -> None:
        """refuse a delete helper the walker could never read.

        :raises ValueError: when a ``delete_helpers`` name is not delete-shaped
        """
        unread = sorted(helper for helper in self.delete_helpers if not is_delete_shaped(helper))
        if unread:
            raise ValueError(
                f"audit_row_deletes: delete_helpers {unread} do not match {_DELETE_SHAPED.pattern!r}; the walker keeps "
                "the arguments of calls so named only, so a call to these would never be read as a delete"
            )


def is_delete_shaped(callee: str) -> bool:
    """whether a callee's name says it deletes, truncates, purges or prunes: the calls whose arguments the walker reads.

    :param callee: the called name (a bare name, or an attribute's last part)
    :ptype callee: str
    :return: ``True`` when the walker keeps the call's arguments
    :rtype: bool
    """
    return _DELETE_SHAPED.search(callee) is not None
