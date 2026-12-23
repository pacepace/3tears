---
schema: 1
type: change
scope: threetears-setting-names
date: 2026-12-23
title: Every setting 3tears reads is named THREETEARS_, and the backup passphrase can be a reference
---
3tears read about forty environment variables under foreign or missing prefixes (owner ruling, 2026-12-23, relayed:
every 3tears setting lives under a `THREETEARS_` name, renamed clean, with no fallback). Each is renamed; the old name
is no longer read.

- Gate modes: the twenty `mode_env_var` defaults of `threetears.enforcement` configs and core's migration gate gain the
  `THREETEARS_` prefix (`MIGRATION_ENFORCEMENT_MODE` is `THREETEARS_MIGRATION_ENFORCEMENT_MODE`,
  `UNDERSCORE_AUDIT_MODE` is `THREETEARS_UNDERSCORE_AUDIT_MODE`), and so do this repository's own gate modes
  (`PARTITION_`, `JSONB_`, `L2_SCOPE_WIRING_`, `EAGER_BUCKET_OPEN_`, `KV_OPEN_`, `KV_GRANT_`, `L2_SCOPE_`,
  `REUSE_ENFORCEMENT_MODE`).
- evals: `RECORD` is `THREETEARS_EVALS_RECORD`; `<VARIABLE>_FALLBACKS` is `THREETEARS_EVALS_<VARIABLE>_FALLBACKS`.
  `scripts/test.sh`, `_route.sh` and `test-integration.sh` gate on the new name.
- agent-tools: `DELIVER_PRESIGN_TTL_SECONDS`, `REPORT_PRESIGN_TTL_SECONDS`, `DELIVER_TIMEOUT_SECONDS` and
  `REPORT_TIMEOUT_SECONDS` gain the prefix.
- mcp: the defaults `MCP_ADMIN_USER_ID`, `MCP_E2E_URL`, `MCP_ADMIN_EMAIL`, `MCP_ADMIN_PASSWORD` gain the prefix.
- core testing: the NATS test container's `NATS_CONF` is `THREETEARS_NATS_CONF`; tests' `RECORD_KEYED_GOLDEN`,
  `HOT_PATH_ORACLE_REGEN`, `SCRAPE_SIDECAR_IMAGE` and the search smoke test's `SEARXNG_*` move under `THREETEARS_`.
- backup: `BackupConfig.from_env` takes `THREETEARS_BACKUP_PASSPHRASE_REF`, resolved by
  `threetears.core.security.secret_refs.resolve_secret`; both set, or a reference that does not resolve, raises
  `ValueError` naming the reference, never a value. The dump and restore tools inherit the process environment when
  the engine is given no `env`, so a raw passphrase there reaches every one of them; the resolved value is never
  written into a child environment.
- Fixed: `secret_refs._resolve_k8s` reads the file's bytes and decodes them as UTF-8, so a `\r\n` or a lone `\r` in a
  projected Secret survives and equals the same secret under `env://`; a file that is not UTF-8 raises
  `SecretResolutionError` without quoting it. `numbers` `resolve_caller_token` (`file://`) and `mcp`
  `channel.read_key` read their credential files the same way. Test:
  `packages/core/tests/unit/security/test_secret_refs.py` (red on the old line: `'a\nb\n' != 'a\r\nb\r'`).
- Left alone, as someone else's: `ANTHROPIC_API_KEY`, `TAVILY_API_KEY` and the other provider keys, the Claude CLI's
  `CLAUDE_CODE_*` and `MAX_STRUCTURED_OUTPUT_RETRIES`, `CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK`, `OPENBLAS_NUM_THREADS`,
  `OMP_NUM_THREADS`, `ARROW_IO_THREADS`, the proxy variables, `PGOPTIONS`, `PATH`, `PYTHONPATH`, `XDG_CACHE_HOME`,
  `CI`, `PYTEST_XDIST_WORKER`. `FOURTEENAIBOTS_NATS_USER_JWT_TTL_SECONDS` is renamed on
  `fix/nats-key-watch-renewal-handover`.
- Guard: `tests/enforcement/test_settings_are_threetears_named.py` walks every package's `src` and every test tree and
  fails on a read whose name is neither `THREETEARS_...` nor in its third-party list, on a `*env_var` default or
  `*_ENV` constant so named, on an unresolvable read in `src` that is not a listed pass-through reader, and on a stale
  entry in either list.

## Consumer note
A deployment, CI job or script that sets an old name sets the new one; the old one is ignored.
`14-eng-ai-bot` `src/aibots/hub/app.py:3545` builds `EnvVarIdentityProvider()` on the default, so the hub's admin user
id is read from `THREETEARS_MCP_ADMIN_USER_ID`; `CLAUDE.md:273`, `docs/guides/cache-primitives.md:18` and
`docs/guides/fake-protocol-parity.md:15` name old modes. `14-eng-ai-bot-agents`
`tests/enforcement/test_migration_yugabyte_safety.py:10,41` passes `mode_env_var="MIGRATION_ENFORCEMENT_MODE"`, which
works but is 3tears' old name. `metallm` passes its own `METALLM_*` names everywhere; two comments
(`api/tests/enforcement/test_from_env_uses_metallm_names.py:3`, `scripts/metallm-mcp-server.py:158`) call the
defaults `MCP_*`. `discodon` `pyproject.toml:200` is a comment naming `<VARIABLE>_FALLBACKS`. `samhla`: nothing.
