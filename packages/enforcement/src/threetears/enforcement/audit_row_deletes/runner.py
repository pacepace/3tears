"""pytest-friendly orchestration for audit-row-delete enforcement.

A single :func:`run_audit_row_deletes_enforcement` entry point lets each consumer's thin shell
invoke the walker over its own source roots. The runner is the policy point: it runs the
walker, emits the standardised report, and either fails or returns according to the
configured mode.

This domain takes no exemptions file. The one allowed delete is named in the config, so a
second one is a change to the norm a reviewer reads, not a line in a ledger.
"""

from __future__ import annotations

import sys

import pytest

from threetears.enforcement.common import MODE_REPORT, MODE_STRICT, emit_report, resolve_mode

from threetears.enforcement.audit_row_deletes.config import AuditRowDeletesConfig
from threetears.enforcement.audit_row_deletes.walkers import find_audit_row_delete_violations

__all__ = ["run_audit_row_deletes_enforcement"]


def run_audit_row_deletes_enforcement(config: AuditRowDeletesConfig) -> None:
    """run the walker, emit the report, fail in strict mode.

    :param config: per-repo enforcement config
    :ptype config: AuditRowDeletesConfig
    :raises pytest.fail.Exception: in strict mode with violations
    """
    violations = find_audit_row_delete_violations(config)
    mode = resolve_mode(config.mode_env_var, default=MODE_STRICT)
    report = emit_report(violations, config.src_roots, [], mode, config.repo_root, domain="audit_row_deletes.all")
    print(report, file=sys.stderr)

    if mode == MODE_REPORT:
        return
    if violations:
        pytest.fail(f"audit-row-delete enforcement found {len(violations)} violation(s):\n{report}")
