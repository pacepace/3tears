"""audit-row-delete enforcement domain -- erasure anonymizes audit rows and never deletes them.

The only delete of audit rows is the age-based retention prune. This domain fails when any
scanned ``src`` function other than the allowed deleters deletes from an audit table (by SQL
text or through a keyed delete helper), and when a function on an erasure path -- the erasure
modules, the functions they call, and their callers -- refers to the prune. What the walker
reads and what it cannot see is documented on :mod:`.walkers`.

Per-repo configuration goes through :class:`AuditRowDeletesConfig`;
:func:`run_audit_row_deletes_enforcement` is the pytest-friendly entry point.
"""

from threetears.enforcement.audit_row_deletes.config import (
    DEFAULT_DELETE_HELPERS,
    AuditRowDeletesConfig,
    is_delete_shaped,
)
from threetears.enforcement.audit_row_deletes.runner import run_audit_row_deletes_enforcement
from threetears.enforcement.audit_row_deletes.walkers import (
    AuditRowDelete,
    AuditRowDeleteScan,
    collect_audit_row_deletes,
    find_audit_row_delete_violations,
)

__all__ = [
    "DEFAULT_DELETE_HELPERS",
    "AuditRowDelete",
    "AuditRowDeleteScan",
    "AuditRowDeletesConfig",
    "collect_audit_row_deletes",
    "find_audit_row_delete_violations",
    "is_delete_shaped",
    "run_audit_row_deletes_enforcement",
]
