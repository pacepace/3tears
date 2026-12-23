---
schema: 1
type: chore
scope: threetears-setting-names
date: 2026-12-23
title: Every setting 3tears reads is named THREETEARS_, and the backup passphrase can be a reference
---
3tears read about fifty environment variables under foreign or missing prefixes (owner ruling, 2026-12-23, relayed:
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
  `HOT_PATH_ORACLE_REGEN`, `SCRAPE_SIDECAR_IMAGE` and the search smoke test's `SEARXNG_*` move under `THREETEARS_`;
  `THREETEARS_LIVE_SEARXNG_*` falls under `test.sh`'s `THREETEARS_LIVE_*` gate, so that run stays local.
- scrape sidecar: `HITL_MAX_SLOTS`, `HITL_SESSION_TTL_SECONDS`, `HITL_REAPER_INTERVAL_SECONDS`, `DISPLAY_NUM`,
  `CHROMIUM_PATH`, `EGRESS_PROXY`, `EGRESS_NAME`, `UI_SCALE`, `SCREEN_GEOM`, `PORT` and `BIND_HOST` are
  `THREETEARS_SCRAPE_SIDECAR_*`, in `hitl.py`, `main.py`, `entrypoint.sh`, `openbox-autostart`, the Dockerfile `ENV`,
  the compose file and the docs that name them. None is read by Chromium or X itself; the shell keeps its local names.
- backup: `verify.make_subprocess_hook`'s default `dsn_env` is `THREETEARS_BACKUP_RESTORED_DATABASE_URL`, where it was
  `RESTORED_DATABASE_URL`: the variable a post-restore hook reads.
- backup: `BackupConfig.from_env` takes `THREETEARS_BACKUP_PASSPHRASE_REF`, resolved once, when the config is built,
  by `threetears.core.security.secret_refs.resolve_secret`; the config holds the value in a `SecretStr`. A `k8s://`
  reference reads under `THREETEARS_DATASOURCE_SECRETS_DIR`. Both set, or a reference that does not resolve, raises
  `ValueError`. The passphrase is never in a message or log line, and neither is a `_REF` value that does not parse
  as a reference: it is described by its length and form. The dump and restore tools inherit the process environment
  when the engine is given no `env`, so a raw passphrase there reaches every one of them; the resolved value is never
  written into a child environment.
- Fixed: `secret_refs` describes a string that does not parse, names an unknown scheme or holds a malformed `env://`
  name by its shape (length, whether it holds `://`, its scheme when one parses), never quoting it, in the error and
  the WARNING line (`parse_ref`, `validate_ref`, `resolve_secret`, `_resolve_env`). The datasources connection
  configs, `DatasourceConfig` and `ExportConfig` set `hide_input_in_errors`, since pydantic printed a refused `*_ref`
  input whole. Tests: `test_secret_refs.py`, backup `test_config.py`, datasources `test_config.py`, each with caplog
  or the error text.
- Test fix: datasources `test_reply_arrow.py::test_a_hundred_thousand_rows_are_built_with_no_python_call_a_row`
  builds once, uncounted, before counting. The first build in a process filled the abstract base classes' subclass
  caches (`abc.__subclasscheck__`, `_collections_abc.__subclasshook__`: 128 calls alone, 10 after its file's other
  tests), so its count depended on what ran before in the worker and failed as `(few, many) = (165, 154)`. Alone,
  after `test_config.py` and after the unit secrets/export/config tests it failed every time before; 40 of 40 pass
  after, and a build made a row at a time still fails it (`(1109, 100109)`).
- Fixed: `secret_refs._resolve_k8s` reads the file's bytes and decodes them as UTF-8, so a `\r\n` or a lone `\r` in a
  projected Secret survives and equals the same secret under `env://`; a file that is not UTF-8 raises
  `SecretResolutionError` without quoting it. `numbers` `resolve_caller_token` (`file://`) and `mcp`
  `channel.read_key` read their credential files the same way. Tests, each red on the old line:
  `packages/core/tests/unit/security/test_secret_refs.py` (`'a\nb\n' != 'a\r\nb\r'`), numbers `test_client.py`
  (an interior `\r` in a `file://` token equals its `env://` twin) and mcp `test_channel_bridge.py` (a non-ASCII
  UTF-8 key read in a process whose locale encoding is ASCII).
- Left alone, as someone else's: `ANTHROPIC_API_KEY`, `TAVILY_API_KEY` and the other provider keys, the Claude CLI's
  `CLAUDE_CODE_*` and `MAX_STRUCTURED_OUTPUT_RETRIES`, `OPENBLAS_NUM_THREADS`, `OMP_NUM_THREADS`,
  `ARROW_IO_THREADS`, the proxy variables, `PGOPTIONS`, `PATH`, `PYTHONPATH`, `XDG_CACHE_HOME`,
  `CI`, `PYTEST_XDIST_WORKER`. `FOURTEENAIBOTS_NATS_USER_JWT_TTL_SECONDS` is renamed on
  `fix/nats-key-watch-renewal-handover`.
- Guard: `tests/enforcement/test_settings_are_threetears_named.py` walks every python file in the repository (less
  directories named `.*`), and fails on a read whose name is neither `THREETEARS_...` nor in its third-party list, on
  a `*env_var` / `*_env` default or `*_ENV` constant so named, on an unresolvable read outside a test that is not a
  listed pass-through reader, and on a stale entry in either list. It sees aliased `os` imports, annotated aliases and
  a parameter a same-file call hands the environment; a planted source of every claimed shape is flagged, and its
  `THREETEARS_` twin passes. Not walked: shell, Dockerfiles, compose and CI YAML.

## Consumer note
A deployment, CI job or script that sets an old name sets the new one; the old one is ignored. Searched on 2026-12-23
after a fetch, each at its default branch's remote head (line numbers are at that commit): 14-eng-ai-bot develop
09cf82546, 14-eng-ai-bot-agents develop df08319b7, 14-eng-ai-bot-agent-admin develop 4242e142c,
14-eng-ai-bot-agent-reports develop f7f27c641, metallm develop a33e9caee, discodon develop 4d1932d32, samhla main
57b4bb06c, scriob develop f992ef287, faidh develop 40acc81e2 (the two agent repositories through a shallow SSH clone,
having no checkout here). `14-eng-ai-bot` `src/aibots/hub/app.py:3934` builds `EnvVarIdentityProvider()` on the
default, so the hub's admin user id is read from `THREETEARS_MCP_ADMIN_USER_ID`; `CLAUDE.md:273`,
`docs/guides/cache-primitives.md:18` and `docs/guides/fake-protocol-parity.md:15` name old modes.
`14-eng-ai-bot-agents` and `14-eng-ai-bot-agent-admin` `tests/enforcement/test_migration_yugabyte_safety.py:10,41`
pass `mode_env_var="MIGRATION_ENFORCEMENT_MODE"`, which works but is 3tears' old name. `14-eng-ai-bot-agent-reports`:
nothing. `metallm` passes its own `METALLM_*` names everywhere; two comments
(`api/tests/enforcement/test_from_env_uses_metallm_names.py:3`, `scripts/metallm-mcp-server.py:158`) call the
defaults `MCP_*`. `discodon`: the `pyproject.toml` comment on `providers.Model`'s key failover names
`<VARIABLE>_FALLBACKS`, and its evals client passes `api_key=`. `samhla`: nothing. `scriob` develop: nothing; its
unmerged `chore/3tears-0.101` (d88e51164) adds `server/tests/enforcement/test_await_race.py:59`,
`engine/tests/enforcement/test_await_race.py:57` and `server/tests/enforcement/test_dict_state_detection.py:77`, which
`monkeypatch.delenv` the old `AWAIT_RACE_` / `DICT_STATE_ENFORCEMENT_MODE`, so those positive controls do not clear the
mode. `faidh` `tests/enforcement/test_cache_primitive_usage.py:41` passes `mode_env_var="CACHE_ENFORCEMENT_MODE"`
(still works); its unmerged `feature/ingest-fixes` (57abab1e8) has `docker-compose.dev.yaml:131-134` setting the
sidecar's old `SCREEN_GEOM`, `PORT`, `BIND_HOST`, `EGRESS_PROXY` for the pinned `nodriver-sidecar:v0.48.0`, which become
`THREETEARS_SCRAPE_SIDECAR_*` on the next image, with `tests/unit/test_dev_outbound_proxy.py:268` and
`tests/unit/test_dev_stack_services.py:105`. A post-restore hook on `make_subprocess_hook`'s default reads
`THREETEARS_BACKUP_RESTORED_DATABASE_URL`.
