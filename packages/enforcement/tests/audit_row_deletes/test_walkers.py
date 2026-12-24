"""The audit-row-delete walker, driven by synthesised source trees.

Each planted violation is a shape a new erasure path could take: a raw ``DELETE``, a keyed delete helper, a table
spelled through a constant, a ``TRUNCATE``, a call to the retention prune from erasure code or from a caller of it.
The positive control comes first: without it, every case below could pass on a walker that reports everything.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from threetears.enforcement.audit_row_deletes import (
    AuditRowDeletesConfig,
    collect_audit_row_deletes,
    find_audit_row_delete_violations,
    run_audit_row_deletes_enforcement,
)

_PERSIST = "src/pkg/audit/persist.py"
_ERASURE = "src/pkg/audit/erasure.py"

_CLEAN_PERSIST = """
    from pkg.keyed import delete_before

    async def prune_audit_events(db, *, cutoff):
        swept = await delete_before("audit_events", key=("id",), column="timestamp", before=cutoff, conn=db)
        return swept.deleted

    async def anonymize_audit_rows(db, *, ids):
        await db.execute("UPDATE audit_events SET details = $1 WHERE actor = ANY($2)", "{}", ids)

    async def forget_cache(db):
        await db.execute("DELETE FROM cache_rows WHERE stale")
"""

_CLEAN_ERASURE = '''
    """erasure: a docstring that says DELETE FROM audit_events is prose, not SQL."""

    from pkg.audit.persist import anonymize_audit_rows

    async def erase_person(db, person):
        await anonymize_audit_rows(db, ids=[person])
'''


def _tree(tmp_path: Path, **files: str) -> AuditRowDeletesConfig:
    sources = {_PERSIST: _CLEAN_PERSIST, _ERASURE: _CLEAN_ERASURE}
    sources.update({name.replace("__", "/") + ".py": body for name, body in files.items()})
    for relative, body in sources.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body))
    return AuditRowDeletesConfig(
        repo_root=tmp_path,
        src_roots=(tmp_path / "src",),
        audit_tables=frozenset({"audit_events"}),
        allowed_deleters=frozenset({f"{_PERSIST}:prune_audit_events"}),
        prune_names=frozenset({"prune_audit_events"}),
        erasure_modules=(_ERASURE,),
        erasure_functions=(f"{_PERSIST}:anonymize_audit_rows",),
    )


def _found(config: AuditRowDeletesConfig) -> set[tuple[str, str]]:
    return {(v.category.rsplit(".", 1)[1], v.symbol) for v in find_audit_row_delete_violations(config)}


def test_the_retention_prune_alone_passes(tmp_path: Path) -> None:
    """the prune's delete is allowed by name; an update of audit rows and a delete of another table are not deletes."""
    config = _tree(tmp_path)
    assert find_audit_row_delete_violations(config) == []
    scan = collect_audit_row_deletes(config)
    assert [(d.site, d.table, d.how) for d in scan.deletes] == [
        (f"{_PERSIST}:prune_audit_events", "audit_events", "delete_before")
    ]
    assert f"{_ERASURE}:erase_person" in scan.erasure_paths
    assert f"{_PERSIST}:anonymize_audit_rows" in scan.erasure_paths


@pytest.mark.parametrize(
    "body",
    [
        pytest.param('await db.execute("DELETE FROM audit_events WHERE actor = $1", person)', id="raw-sql"),
        pytest.param(
            'await db.execute("delete from platform.\\"audit_events\\" where actor = $1", person)', id="qualified"
        ),
        pytest.param('await db.execute(f"DELETE FROM {AUDIT_TABLE} WHERE actor = $1", person)', id="f-string-constant"),
        pytest.param('await db.execute("DELETE FROM " + AUDIT_TABLE + " WHERE x", person)', id="concatenated"),
        pytest.param('await db.execute("DELETE FROM %s WHERE x" % AUDIT_TABLE, person)', id="percent-format"),
        pytest.param(
            'await db.execute("DELETE FROM %s WHERE %s = $1" % (AUDIT_TABLE, "actor"), person)',
            id="percent-format-tuple",
        ),
        pytest.param('await db.execute("TRUNCATE TABLE cache_rows, audit_events")', id="truncate"),
        pytest.param('await delete_keyed(db, "audit_events", by={"actor": person})', id="keyed-helper"),
        pytest.param("await keyed.delete_before(AUDIT_TABLE, before=person, conn=db)", id="helper-through-constant"),
    ],
)
def test_an_erasure_path_that_deletes_audit_rows_fails_naming_the_site(tmp_path: Path, body: str) -> None:
    """a planted delete in erasure code fails, and the failure names the file, line and function."""
    source = f"""
        from pkg import keyed
        from pkg.keyed import delete_keyed

        AUDIT_TABLE = "audit_events"

        async def erase_person(db, person):
            {body}
    """
    config = _tree(tmp_path, src__pkg__audit__erasure=source)
    violations = find_audit_row_delete_violations(config)
    assert [(v.category, v.symbol, v.line) for v in violations] == [
        ("audit_row_deletes.delete_outside_prune", "erase_person", 8)
    ]
    assert violations[0].file == tmp_path / _ERASURE
    assert "prune_audit_events" in violations[0].reason


def test_a_delete_off_every_erasure_path_still_fails(tmp_path: Path) -> None:
    """the prune is the only delete: a second one anywhere is not allowed, erasure path or not."""
    source = """
        class Janitor:
            async def sweep(self, db):
                await db.execute("DELETE FROM audit_events WHERE true")
    """
    assert _found(_tree(tmp_path, src__pkg__ops__janitor=source)) == {("delete_outside_prune", "Janitor.sweep")}


def test_an_erasure_function_calling_the_prune_fails(tmp_path: Path) -> None:
    """erasure that "anonymizes" by pruning is the defect the norm names."""
    source = """
        from pkg.audit.persist import prune_audit_events

        async def erase_person(db, person):
            await prune_audit_events(db, cutoff=person)
    """
    assert _found(_tree(tmp_path, src__pkg__audit__erasure=source)) == {
        ("erasure_reaches_prune", "<module>"),
        ("erasure_reaches_prune", "erase_person"),
    }


def test_a_caller_of_erasure_that_runs_the_prune_fails(tmp_path: Path) -> None:
    """a host's erasure flow that calls the erasure entry point and then the prune is an erasure path too."""
    source = """
        from pkg.audit.erasure import erase_person
        from pkg.audit import persist

        async def handle_erasure_request(db, person):
            await erase_person(db, person)
            await persist.prune_audit_events(db, cutoff=None)

        async def nightly(db):
            await persist.prune_audit_events(db, cutoff=None)
    """
    assert _found(_tree(tmp_path, src__host__flows=source)) == {("erasure_reaches_prune", "handle_erasure_request")}


def test_a_helper_a_caller_of_erasure_calls_is_an_erasure_path(tmp_path: Path) -> None:
    """a host's erasure flow that runs the prune through a helper of its own fails at the helper.

    the helper is not itself a caller of erasure: only the walk down from the caller reaches it. a scheduler that
    runs the same helper but never erasure stays clean, since nothing walks up from the helper to its other callers.
    """
    source = """
        from pkg.audit.erasure import erase_person
        from pkg.audit import persist

        async def cleanup(db):
            await persist.prune_audit_events(db, cutoff=None)

        async def handle_erasure_request(db, person):
            await erase_person(db, person)
            await cleanup(db)

        async def nightly(db):
            await cleanup(db)
    """
    config = _tree(tmp_path, src__host__flows=source)
    assert _found(config) == {("erasure_reaches_prune", "cleanup")}
    assert "src/host/flows.py:nightly" not in collect_audit_row_deletes(config).erasure_paths


def test_a_private_helper_a_seed_calls_is_an_erasure_path_without_being_named(tmp_path: Path) -> None:
    """a seed's own private helper, called by bare name, is on the erasure path: a config names only entry points."""
    persist = """
        from pkg.keyed import delete_before

        async def prune_audit_events(db, *, cutoff):
            swept = await delete_before("audit_events", key=("id",), column="timestamp", before=cutoff, conn=db)
            return swept.deleted

        async def anonymize_audit_rows(db, *, ids):
            await _rewrite_stored(db, ids)

        async def _rewrite_stored(db, ids):
            await db.execute("UPDATE audit_events SET details = $1 WHERE actor = ANY($2)", "{}", ids)
            await prune_audit_events(db, cutoff=None)
    """
    config = _tree(tmp_path, src__pkg__audit__persist=persist)
    assert f"{_PERSIST}:_rewrite_stored" in collect_audit_row_deletes(config).erasure_paths
    assert _found(config) == {("erasure_reaches_prune", "_rewrite_stored")}


def test_a_helper_an_erasure_function_calls_by_name_is_an_erasure_path(tmp_path: Path) -> None:
    """the prune one call down from erasure code still fails."""
    erasure = """
        from pkg.audit.cleanup import tidy

        async def erase_person(db, person):
            await tidy(db)
    """
    cleanup = """
        from pkg.audit.persist import prune_audit_events

        async def tidy(db):
            await prune_audit_events(db, cutoff=None)
    """
    found = _found(_tree(tmp_path, src__pkg__audit__erasure=erasure, src__pkg__audit__cleanup=cleanup))
    assert found == {("erasure_reaches_prune", "tidy")}


def test_a_stale_allowance_fails(tmp_path: Path) -> None:
    """a prune the walker can no longer see delete is an allowance nobody checks: it fails rather than passing."""
    persist = """
        async def prune_audit_events(db, *, cutoff):
            return await db.sweep(cutoff)

        async def anonymize_audit_rows(db, *, ids):
            return None
    """
    assert _found(_tree(tmp_path, src__pkg__audit__persist=persist)) == {("allowance_unseen", "prune_audit_events")}


def test_a_missing_erasure_seed_fails(tmp_path: Path) -> None:
    """an erasure module or entry point the scan cannot find leaves its paths unchecked, and fails."""
    config = _tree(tmp_path)
    moved = AuditRowDeletesConfig(
        repo_root=config.repo_root,
        src_roots=config.src_roots,
        audit_tables=config.audit_tables,
        allowed_deleters=config.allowed_deleters,
        prune_names=config.prune_names,
        erasure_modules=("src/pkg/audit/gone.py",),
        erasure_functions=(f"{_PERSIST}:renamed",),
    )
    categories = {v.category for v in find_audit_row_delete_violations(moved)}
    assert categories == {"audit_row_deletes.erasure_module_missing", "audit_row_deletes.erasure_function_missing"}


@pytest.mark.parametrize("helper", ["remove_rows", "sweep", "drop_partition"])
def test_a_delete_helper_the_walker_cannot_record_is_refused_when_the_config_is_built(
    tmp_path: Path, helper: str
) -> None:
    """the walker keeps the arguments of delete-shaped calls only, so a helper named otherwise would never match."""
    config = _tree(tmp_path)
    with pytest.raises(ValueError, match=rf"delete_helpers.*{helper}.*delete\|truncate\|purge\|prune"):
        AuditRowDeletesConfig(
            repo_root=config.repo_root,
            src_roots=config.src_roots,
            audit_tables=config.audit_tables,
            allowed_deleters=config.allowed_deleters,
            prune_names=config.prune_names,
            erasure_modules=config.erasure_modules,
            delete_helpers=frozenset({"delete_keyed", helper}),
        )


def test_a_delete_shaped_helper_of_the_consumers_own_is_accepted_and_read(tmp_path: Path) -> None:
    """a helper whose name the walker records is a valid entry, and a call to it naming the table fails."""
    source = """
        async def erase_person(db, person):
            await purge_rows(db, "audit_events")
    """
    config = _tree(tmp_path, src__pkg__audit__erasure=source)
    custom = AuditRowDeletesConfig(
        repo_root=config.repo_root,
        src_roots=config.src_roots,
        audit_tables=config.audit_tables,
        allowed_deleters=config.allowed_deleters,
        prune_names=config.prune_names,
        erasure_modules=config.erasure_modules,
        delete_helpers=frozenset({"delete_before", "purge_rows"}),
    )
    assert _found(custom) == {("delete_outside_prune", "erase_person")}


def test_no_src_roots_fails(tmp_path: Path) -> None:
    """a shell that scans nothing is not enforcing anything."""
    config = _tree(tmp_path)
    empty = AuditRowDeletesConfig(
        repo_root=config.repo_root,
        src_roots=(),
        audit_tables=config.audit_tables,
        allowed_deleters=config.allowed_deleters,
        prune_names=config.prune_names,
        erasure_modules=config.erasure_modules,
    )
    assert [v.category for v in find_audit_row_delete_violations(empty)] == ["audit_row_deletes.no_src_roots"]


def test_the_runner_fails_on_a_planted_violation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """strict mode, the default, turns a violation into a test failure naming the site."""
    monkeypatch.delenv("THREETEARS_AUDIT_ROW_DELETES_ENFORCEMENT_MODE", raising=False)
    source = """
        async def erase_person(db, person):
            await db.execute("DELETE FROM audit_events WHERE actor = $1", person)
    """
    with pytest.raises(pytest.fail.Exception, match=r"src/pkg/audit/erasure\.py:3:erase_person"):
        run_audit_row_deletes_enforcement(_tree(tmp_path, src__pkg__audit__erasure=source))
