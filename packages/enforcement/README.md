# 3tears-enforcement

Shared static-analysis enforcement scanners for the 3tears ecosystem.

## What this package does

Each module under `threetears.enforcement.<domain>` ships an AST-based scanner that enforces a single architectural invariant across a Python source tree. Consumer repos import the scanner, inject their per-repo configuration (allowlists, exemption files, src roots), and run it from a thin pytest test class.

This replaces a previous pattern in which the same enforcement test files were vendored verbatim across multiple repos with manual sync requirements. The shared package eliminates duplication and drift while keeping per-repo configuration where it belongs.

## Domains

> **Adopting `invalidation_listener` in a repo that already runs a local copy.**
> Three things change, and only the first is obvious.
>
> 1. **The exemption format.** The hub's pre-shared walker keyed by BARE MODULE
>    PATH (`src/aibots/gateway/acl.py`). The shared parser wants a
>    `path:line:symbol` triple and rejects anything else with `ExemptionError`, so
>    an unmigrated file does not degrade -- it aborts the domain. Rewrite each
>    entry as `<path>:*:<registry-spelling>`, keeping its `# rationale:` line. `*`
>    means "any line in that file", which is what you want: keying an exemption to
>    a line number silently stops matching when the line moves.
> 2. **`minimum_live_registries` is yours to supply**, and it is REQUIRED with no
>    default. Count the L2-live registries your repo actually wires and put that
>    number in the shell. It is the floor that makes a green report mean anything.
> 3. **Repo-specific shell assertions do not come across.** A local walker
>    typically carries checks the shared domain has no equivalent for -- which
>    processes must be in scope, that an L1-only registry is not dragged in,
>    detector positive/negative cases. Those are yours to keep: port them into the
>    thin shell rather than assuming the domain replaced them, because deleting the
>    local file deletes them silently.
>
> This note describes a one-time migration and should be deleted once every
> consumer has adopted the domain. Tracked as ENF-7WQ2 in the `14-eng-ai-bot`
> backlog, which is this family's backlog of record -- not this repo's, so do not
> go looking for it here.

| Module | Invariant enforced |
|---|---|
| `audit_details` | Every audit `details` key a producer publishes is classified (safe, family-safe, or personal) under `threetears.agent.audit`'s erasure rule, and every `details` argument is statically readable. Wrapper helpers are refused until declared in `forwarders`, then read at their call sites. Classification is injected, the predicate included: pass `safe_keys_for=safe_detail_keys_for, is_classified=is_classified_detail_key`. Family keys are credited only for statically resolved event types (literal, module constant local or imported, imported-module attribute, conditional over both branches, helper parameter through every caller, a forwarder's own inner construction when its call site names none), and only when safe for every resolved value. No exemptions file. |
| `audit_row_deletes` | Erasure anonymizes audit rows and never deletes them. No function but the configured `allowed_deleters` (the retention prune) deletes from an `audit_tables` table, by SQL text (`DELETE FROM`, `TRUNCATE`; literal, f-string, `+` or `%`, a table spelled through a module-level constant) or through a keyed delete helper (`DEFAULT_DELETE_HELPERS`, or the config's own `delete_helpers`, each refused unless `is_delete_shaped`); and no erasure path -- the `erasure_modules`, the `erasure_functions`, their callers, and what any of those refer to, resolved through each module's imports -- refers to a `prune_names` name. An allowance the walker cannot see delete, or an erasure seed it cannot find, fails. `run_audit_row_deletes_enforcement(AuditRowDeletesConfig(...))`; `collect_audit_row_deletes` for the shell's non-vacuity pins. No exemptions file. |
| `cache` | Every stateful data surface routes through `BaseCollection`; no bespoke SQLiteBackend wrappers; no direct pool access to Collection-backed tables; every migration-defined table has a Collection class. |
| `underscore_access` | Underscore prefix is a stability contract: no cross-module private import, no cross-class protected access, modules with public names have `__all__`, no subclass shadowing of base private attributes, no `__all__` listing private names. `slf001_policy_findings(repo_root, exemptions_path)` holds the suppression policy: no inline `noqa` for SLF001 anywhere, and a per-file SLF001 ignore only on a `src` module (one per third-party library whose private members it confines) that has exemptions-ledger entries. Enable it with the thin shell in `pragma_policy`'s module docstring, asserting floors on `scanned_python_files` and `slf001_ignored_files`. `scan_private_bindings(repo_root, exemptions_path)` holds the two spellings every other check passes, over src, tests and scripts: shape G, a private name or module bound by an import (a test importing `_helper` from the module under test or from a sibling test module, or importing through `pkg._internals`), and shape H, a private name bound by a string (`patch`, `patch.object`, `patch.multiple`, `patch.dict`, `monkeypatch.setattr`/`delattr`, `mocker.spy`, `import_module`). A `src` module may bind its own package's privates; a private module or package under a tests tree is a violation wherever it is imported from, its own tests tree included, because shared test support has a plain name (`conftest.py`, `__init__.py`, other dunders and data files are never findings); a recorded third-party confinement module may import its library's privates; nothing else is sanctioned, and patching a library's private from a test is a violation. The full rules are in `private_binding`'s module docstring. Enable it with the thin shell there: a floor on `files_scanned`, `imports_examined` and `binding_calls_examined`, the positive control `undetected_planted_controls(tmp_path)`, and an empty `private_binding_findings`. |
| `codebase_conventions` | No bare `print()`, no stdlib `logging.getLogger` (use `threetears.observe`), `from __future__ import annotations` required, return type annotations required. |
| `coercion_coverage` | Tool subclasses override `execute`, never `run`, preserving the `normalize_kwargs → execute` input-coercion path. |
| `dependency_alignment` | Declared dependencies match actual imports (no undeclared module-top sibling import, no declaration nothing imports); designated contracts packages import only stdlib, their own namespace, and configured extras; a package with a pinned `DependencyFloor` declares exactly the ruled hard-dependency list, no more and no fewer. |
| `import_floor` | Importing a base module on the base install loads only its floor: the stdlib, the declared third-party roots, the declared family packages and the namespace packages by exact name. An allowlist, not a denylist. Each module is probed in a fresh interpreter with the roots the base install leaves out refused (`refused_roots`), since an optional extra's module imports at its top under a guard naming the extra; a base module importing one unguarded fails the probe. The runtime half of `dependency_alignment`'s `DependencyFloor`, which pins the declared list. `run_import_floor_enforcement(ImportFloorConfig(...), module)`, one call per base module; the probe is `modules_loaded_by_importing(module, refused=...)`. No exemptions file. |
| `imports_declared` | A consumer repo's every non-stdlib, non-first-party import comes from a distribution its `pyproject.toml` declares, resolved at the full module path through the INSTALLED distributions' file lists (editable checkouts included), never a hand map. Both inputs carry a non-vacuity guard (`required_import_roots`, `required_owned_modules`), and imports nothing installed provides are reported apart. `run_imports_declared_enforcement(ImportsDeclaredConfig(...))`. No exemptions file. |
| `dict_state_detection` | No raw `dict`/`OrderedDict` persistent state in `__init__`; use `SQLiteBackend` (L1) or NATS KV for shared state. Under `immutable_roots`, no shared dict or set (widened: list, deque, class-body field, module-level name) is changed in place, nor a value read out of an object's `__dict__` / `vars(x)`: the owner assigns the next immutable value whole (`threetears.core.frozen_state`). |
| `await_race` | No async function writes a long-lived target (`self.x`, `state.loads`, a module holder's attribute, a declared global) back from a read of it taken before an `await`: the replace-whole shape's one lost update. Re-read after the await, compare-and-set, or keep the update with its one owner. Follows evaluation order and each path; an awaited method of another object answers for it and carries nothing. Same config shape as `dict_state_detection` (`src_roots`, `non_serving_roots`), no allowlist. `run_await_race_enforcement(AwaitRaceConfig(...))`. |
| `epoch_discipline` | Nothing bypasses 3tears epochs or degrades quietly, as five gates: `whole-drop` (no dropping, clearing or reloading a whole table, scope or L1 copy outside the whole-table epoch apply), `l2-swallow` (a KV / object-store / JetStream `except` re-raises or calls `degrade_l2`), `ttl-safety-net` (no expiry standing in for an epoch on a cache or bucket), `epoch-bypass` (no raw L3 write, backend bulk write or collection L2 put outside the collection write path, a `bypassing_write` block or an `announce_change`), `whole-reread` (no whole-table `SELECT`, no L3 read in a rebuild/recover/reload/warm function). `epoch_discipline_findings(EpochDisciplineConfig(...), rule)`, one test per rule; each rule's allowlist `_epoch_<rule>_allowlist.txt` reads `<path> :: <function> :: <symbol> :: <count> :: <fix>` and the waivers `_epoch_waivers.txt` add a leading `<rule>` and end in a reason. Both are pinned by count in both directions, so they only shrink. `epoch_violation_counts(config)` measures a repo before it adopts the gates. Non-vacuity floor `minimum_files_scanned`. |
| `no_whole_reads` | No load, cache or follower path reads a whole table. Static: every SQL statement against a data table carries a bound key (`whole-select`, `unbound-where`), no whole `COUNT`/`GROUP BY`/`DISTINCT`/fingerprint (`whole-aggregate`), no `TRUNCATE`/unqualified `DELETE`/`UPDATE`/`ANALYZE`, no pager called without a narrowing keyword or narrowed only by a loop over every key (`unkeyed-pager`, `may-read-whole`, `whole-by-loop`), no flag or set sending a table to be read whole (`whole-flag`, `marks-whole`), no whole/rebuild/warm call that reaches one (`whole-call`), and no call into a function that reads whole (`calls-whole-read`); in a repo's `verify_prefixes` a keyed count or fingerprint is a verification scan (`verify-aggregate`). `no_whole_reads_findings(NoWholeReadsConfig(...))`; the only way out is `_no_whole_reads_exemptions.txt`, `<path> :: <function> :: <hits> :: <cold-start\|schema-change> :: <tests/...py::test> :: <reason>`, whose test must name the function. Runtime half: `threetears.core.testing.plans.WholeScanGuard`. |
| `grep_q_pipefail` | No pipe (`\|` or `\|&`) into a quiet `grep`/`egrep`/`fgrep` (`-q` anywhere in its flags, `--quiet`, `--silent`) in a `*.sh` that sets `pipefail` or in a GitHub workflow (a `shell: bash` step runs with it; every workflow line is held to it): grep exits on its first match, the writer dies of SIGPIPE, and pipefail fails a check that matched. Continued lines are joined, comments skipped, and a scan that finds no files is refused. `run_grep_q_pipefail_enforcement(GrepQPipefailConfig(repo_root=...))`. |
| `invalidation_listener` | Every L2-live `CollectionRegistry` starts the cross-pod invalidation listener, and every start is paired with a stop. Carries a REQUIRED non-vacuity floor: a scan reaching nothing reports what a clean repo reports. |
| `logger_coverage` | Every production module declares a module-level `log = get_logger(__name__)` unless explicitly exempt. |
| `migration_yugabyte_safety` | Migration shapes are yugabyte-safe per `threetears.core.data.migrations.enforcement`. |
| `nats_wrapper_usage` | All `nats-py` imports route through `threetears.nats.NatsClient`; no direct `import nats`. |
| `no_silent_swallow` | Exception handlers must log, re-raise, or carry `# NOSILENT: <reason>`. |
| `sender_posture` | Every NATS receiving site (a subscribe, a JetStream consumer, the result waiter, a KV watch, an owner-forward handler) declares how it authenticates its sender with `# sender-posture: <posture> [open <ROW>]`: `verified-token`, `signed-envelope`, `own-consumer`, `trigger-only`, `read-only`, `unauthenticated` (only with an open row), or `primitive` (only inside the repo's named primitive functions, `path::Qual.name`). Each repo's allowlist carries exactly the open rows, in both directions, and pins how many sites in each file declare each row: a site cannot open a row the list lacks, a new site cannot ride an existing line, and a line whose row no site still declares fails, so the list only shrinks. `sender_posture_findings(SenderPostureConfig(...))`, with `find_subscribe_sites` for the shell's non-vacuity floor; `excluded_prefixes` leaves test doubles shipped under `src` unwalked; each must end in `/`, and one matching no module is a finding. |
| `release` | Release tooling with one owner. `api_growth_findings(ApiGrowthConfig(...))` refuses public-API growth inside a patch since the latest `vX.Y.Z` tag (`judge_released_version=False` leaves growth under that tag's own version to the next bump, for an integration branch between releases; the default judges it, as a republish must), and never reads an unparseable module or a non-literal `__all__` as empty; `http_routes` and a repo's own extractors add surface a name sweep cannot see. `untagged_checkout_findings` binds every CI job running the gate to a checkout with the tags. `threetears-release patch\|minor\|major\|release\|sync\|verify X.Y.Z` is the version bump each repo's `scripts/bump-version.sh` wraps in one line, configured by `[tool.threetears-release]`. |
| `print_log_lines` | In every module that imports 3tears (`scope_import_roots`, default `("threetears",)`): no `print(..., file=sys.stderr)` and no direct stdlib `logging` call (`getLogger`, `basicConfig`, a root-logger call such as `logging.warning`) -- log through `threetears.observe.get_logger`. For an application on 3tears, where `codebase_conventions` and `no_stdlib_logging` are too broad: `print` to stdout is left alone, modules that do not import 3tears are not scanned, and a command line whose stderr is its answer goes in `exempt_files`. One call takes `# print-log: ok`. Non-vacuity floor `minimum_scoped_modules` (default 1) fails a scan that reaches no 3tears module, in every mode. `run_print_log_lines_enforcement(PrintLogLinesConfig(...))`. |
| `no_stdlib_logging` | No production module imports stdlib `logging` directly; use `threetears.observe`. |

## How to use it

Each domain exposes a configuration dataclass and a high-level runner:

```python
# tests/enforcement/test_cache_primitive_usage.py
from pathlib import Path
from threetears.enforcement.cache import CacheEnforcementConfig, run_cache_enforcement

_CONFIG = CacheEnforcementConfig(
    repo_root=Path(__file__).parents[2],
    allowed_sqlite_construction_sites=frozenset({
        "packages/registry/src/threetears/registry/l1_cache.py",
    }),
    collection_table_allowlist={
        "memories": "MemoriesCollection",
        # ... per-repo
    },
    migration_table_allowlist=frozenset({"_schema_migrations"}),
    exemptions_path=Path(__file__).parent / "_cache_exemptions.txt",
    mode_env_var="MYAPP_CACHE_ENFORCEMENT_MODE",
)

class TestCachePrimitiveUsage:
    def test_no_bespoke_sqlite_backend_construction(self) -> None:
        run_cache_enforcement(_CONFIG, walker="sqlite_construction")

    def test_no_bespoke_cache_wrapper_classes(self) -> None:
        run_cache_enforcement(_CONFIG, walker="wrapper_class")

    def test_no_direct_pool_access_to_collection_tables(self) -> None:
        run_cache_enforcement(_CONFIG, walker="pool_access")

    def test_all_tables_have_collections(self) -> None:
        run_cache_enforcement(_CONFIG, walker="missing_collection")
```

Per-repo exemption files (e.g., `_cache_exemptions.txt`) stay in the consumer repo's `tests/enforcement/` directory. The package's `parse_exemptions_with_rationale` reads them at test time.

## How to onboard a new repo

1. Add `3tears-enforcement` as a dev dependency.
2. For each domain you want to enforce: create a thin shell test file at `tests/enforcement/test_<domain>.py` following the pattern above. Inject your repo's allowlists/exemptions.
3. Create per-domain exemption files at `tests/enforcement/_<domain>_exemptions.txt` if needed. Every exemption requires a preceding `# rationale: <specific reason>` line.
4. Run `pytest tests/enforcement/` to verify the scanners work against your tree.

## How to add a new enforcement domain

1. Create `src/threetears/enforcement/<domain>/` with `walkers.py`, `config.py`, `runner.py`, and `__init__.py`.
2. Use `common/` helpers (`ast_helpers`, `collection_registry`, `source_modules`, `repo_layout`, `pyproject_discovery`, `inheritance`, `exemptions`, `modes`, `violations`, `reports`). Do not duplicate scaffolding. Three in particular, because each has already been re-implemented in this package rather than imported:
   - **`ast_helpers` owns the dotted-name spelling family** -- `dotted`, `callee_names`, `receiver`, `argument_spellings`. If you are about to write a loop that walks an `ast.Attribute` chain accumulating segments, it exists. Three copies of that walk shipped here before it was shared, each differing by one detail that turned out to be a parameter (`dotted`'s `unwrap_subscript` is the survivor).
   - **`source_modules` owns how a file reads as a module** -- `module_name`, `import_entries` / `import_bindings` (relative imports made absolute, one that climbs past the root dropped) and `module_string_constants` (singly bound by default, `every_binding=True` for a gate that must see every spelling). `audit_row_deletes` first shipped its own copy, already diverging from `audit_details`'.
   - **`collection_registry` owns "which `CollectionRegistry` names are L2-live"** -- take the answer from there rather than re-deriving it. `CLIENT_SPELLINGS` is a heuristic list that grows, so a second copy goes stale silently while still compiling.
3. Walkers return `list[Violation]`. Configs are frozen dataclasses. Runners orchestrate walker → exemption-application → mode-resolution → report. A domain with no exemptions and no report mode (`imports_declared`, `memory_only_kv`, `import_floor`) may return plain findings and have its runner `pytest.fail` on them.
4. Write unit tests in `tests/<domain>/`.
5. Document the domain in this README.
