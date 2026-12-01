"""
thin shell -- walker logic in :mod:`threetears.enforcement.audit_row_deletes`.

Norm (``security-model.md`` § Direction): erasure anonymizes audit rows and never deletes them; the only delete
of audit rows is the age-based retention prune, ``prune_audit_events``. Two rules hold it over every package's
``src``:

- no function but ``prune_audit_events`` deletes from ``audit_events``, by SQL text (``DELETE FROM``,
  ``TRUNCATE``) or through a keyed delete helper, the table spelled literally or through a module-level constant;
- no erasure path refers to ``prune_audit_events``: the erasure modules (``erasure.py``, ``anonymize.py``), the
  erasure entry point ``anonymize_audit_rows``, every caller of them, and every function any of those calls, resolved
  through imports (the private helpers an entry point runs are reached that way, never named here).

An exemption would read "this code deletes audit rows", which is the defect itself, so the domain takes none: a
second allowed delete is an edit to ``_ALLOWED_DELETERS`` below, which a reviewer reads as a change to the norm.
"""

from __future__ import annotations

from pathlib import Path

from threetears.enforcement.audit_row_deletes import (
    DEFAULT_DELETE_HELPERS,
    AuditRowDelete,
    AuditRowDeleteScan,
    AuditRowDeletesConfig,
    collect_audit_row_deletes,
    run_audit_row_deletes_enforcement,
)
from threetears.enforcement.common import find_local_src_roots

_REPO_ROOT = Path(__file__).resolve().parents[2]
_AUDIT = "packages/agent/audit/src/threetears/agent/audit"

#: the retention prune: the one function that may delete audit rows
_ALLOWED_DELETERS = frozenset({f"{_AUDIT}/persist.py:prune_audit_events"})

_CONFIG = AuditRowDeletesConfig(
    repo_root=_REPO_ROOT,
    src_roots=find_local_src_roots(_REPO_ROOT),
    audit_tables=frozenset({"audit_events"}),
    allowed_deleters=_ALLOWED_DELETERS,
    prune_names=frozenset({"prune_audit_events"}),
    erasure_modules=(f"{_AUDIT}/erasure.py", f"{_AUDIT}/anonymize.py"),
    erasure_functions=(f"{_AUDIT}/persist.py:anonymize_audit_rows",),
    delete_helpers=DEFAULT_DELETE_HELPERS,
)


class TestAuditRowsAreNeverDeletedByErasure:
    """the retention prune is the only delete of audit rows, and no erasure path runs it."""

    def test_no_erasure_path_deletes_audit_rows(self) -> None:
        """a delete outside the prune, or an erasure path naming the prune, fails here by file, line and function."""
        run_audit_row_deletes_enforcement(_CONFIG)

    def test_the_scan_sees_the_prune_and_the_erasure_paths(self) -> None:
        """a walker that found nothing would pass vacuously; pin that it sees the one delete and the erasure code."""
        scan: AuditRowDeleteScan = collect_audit_row_deletes(_CONFIG)
        assert scan.deletes == (
            AuditRowDelete(
                path=f"{_AUDIT}/persist.py",
                line=scan.deletes[0].line,
                owner="prune_audit_events",
                table="audit_events",
                how="delete_before",
            ),
        ), scan.deletes
        assert {
            f"{_AUDIT}/erasure.py:request_audit_anonymization",
            f"{_AUDIT}/anonymize.py:anonymize_details",
            f"{_AUDIT}/persist.py:anonymize_audit_rows",
        } <= scan.erasure_paths
