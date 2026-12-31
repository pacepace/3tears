# Repository layout, dev environment and scripts

Moved out of `CLAUDE.md` so every session's load stays within its budget; the rules that bind stay there, each pointing here for the detail.

## Structure

```
packages/
  core/               # PyPI: 3tears
  models/             # PyPI: 3tears-models
  nats/               # PyPI: 3tears-nats
  ...                 # top-level packages live directly under packages/
  agent/
    memory/           # PyPI: 3tears-agent-memory
    tools/            # PyPI: 3tears-agent-tools
    ...               # the agent-* family lives under packages/agent/
```

Each package has its own `pyproject.toml`, `src/`, and `tests/`.

## Dev environment

uv workspaces, Python 3.14+.

```bash
uv sync                    # install all packages in dev mode
```

## Scripts

**Always use the scripts.** Never run pytest, ruff, or mypy directly.

| Script | Purpose |
|---|---|
| `./scripts/test.sh` | Run tests. One package while you work (`./scripts/test.sh core`, `agent/memory`), which leaves evals out unless you name it; all packages with no argument. Before a PR, `./scripts/check-all.sh`, which runs it and CI's other suites |
| `./scripts/test-sidecar.sh` | Run the nodriver sidecar's own tests, on the testament pool where `test.sh` would go there |
| `./scripts/test-mcp-floor.sh`, `./scripts/test-otel-floor.sh` | Run the MCP packages' and observe's tests at the oldest SDK versions they declare, by the same route |
| `./scripts/test-integration.sh` | Run the integration suite on the testament pool, only the areas the branch's changes reach (a change to the harness, a script or the lockfile runs them all; docs alone run none, a pass); `--all` runs every area, as `check-all.sh --boundary` and CI do; `--here` runs the docker and credentialed tests on this machine ([docs/testing.md](testing.md), "The areas a change reaches") |
| `./scripts/test-live-claude-cli.sh` | Run the live Claude CLI batch, every file in `packages/models/tests/live/` the script names, and record the result (needs `CLAUDE_CODE_OAUTH_TOKEN`; before tagging a `packages/models` release) |
| `./scripts/lint.sh` | ruff check plus format check. `--fix` to auto-fix |
| `./scripts/typecheck.sh` | mypy, strict, on every package's sources and tests, or one package's: `./scripts/typecheck.sh evals`; `--src` / `--tests` for one half |
| `./scripts/check-all.sh` | lint and typecheck here, and on the pool the unit and integration suites, CI's MCP-floor and OpenTelemetry-floor suites and the sidecar's (`loop_timing` tests run in CI, or with a package's own `test.sh` run); the pool suites run while the local steps do (off the pool route the unit suite runs here first, alone), and a red ends it (a pool red when the local step then running ends). `--boundary` (before a PR into develop or main) runs the integration suite on YugabyteDB whatever changed |

Extra args pass through: `./scripts/test.sh core -v -k lease`

Where `testament` is installed, `test.sh` hands the run to testament's runners (outside CI), and only there: the manifest is `fallback = "pool-only"`, so a pool that can't take the run fails it rather than running it on this machine. `TESTAMENT=off` forces a local run, with the reason stated in `TESTAMENT_OFF_REASON`. A pool run leaves out the integration tests, which `test-integration.sh` covers, and the `loop_timing` tests, which CI runs serially. A `-m` narrows the pool's selection. `-x`, `--maxfail`, `--lf`, `--ff` and `-n` go to the pool with the run. `--sw` and `--nf` need one local pytest process, and `-s`, `--pdb` and `--trace` this terminal: with only named test files (`./scripts/test.sh core packages/core/tests/test_x.py --pdb`) the run goes local, and a wider run is refused. A run gated by an environment variable (`THREETEARS_EVALS_RECORD`, `THREETEARS_LIVE_*`, `TAVILY_API_KEY`) stays local, since on the pool its tests would skip.

**When the pool can't take a run** (`test.sh` exits 2, "testament gave no verdict"), stop and tell the person. Never rerun a unit-suite package or the whole unit suite with `TESTAMENT=off`, never run `ci-unit-tests.sh` or raw `pytest` to get past it, and never edit `.testament.toml`. While the pool is down, named test files under `TESTAMENT=off` are fine; while it answers they go to it, as every run does. The runbook names two exceptions: the floors and the sidecar, which the person may run here through their own scripts, and the integration suite: with the pool down, the person may run it one package at a time through testcontainers (`TESTAMENT=off TESTAMENT_OFF_REASON="pool down" ./scripts/test-integration.sh <package> -rs`), on a machine with Docker; an agent asks first. What gates a PR meanwhile: [docs/testing.md](testing.md), "When the pool is down".

`test-sidecar.sh`, the two floor scripts and `test-integration.sh` sit outside `test.sh` on purpose (an AGPL dependency, dependency versions of their own, and the pool's integration suite). None is optional:

- **Run the integration suite before any PR, as `./scripts/test-integration.sh -rs`** (`check-all.sh` runs it where the pool is reachable, and fails saying so where it isn't). It runs on the testament pool, where Postgres, NATS and S3 run as processes and a skip fails. When a change touches scrape, search, the nats lame-duck handover or a credentialed package, also run `./scripts/test-integration.sh --here -rs` on this machine: it runs the `docker` and `secrets` tests, which never reach the pool. CI's `integration` job covers only core, nats, epoch, scheduled-jobs and agent/acl. When reporting, give the pass count AND each skip with its reason. The evals render tests are not in it: they need headless Chromium, carry the `browser` marker and run in the unit suite, on the testament pool and CI's evals shards.
- **Before `--here`, build the sidecar image for the Docker host's own architecture**, or its sidecar test skips (or fails under emulation).

The command, the incident behind each rule, and the list of legitimate dev-box skips: [docs/testing.md](testing.md).

### The mypy cache

`typecheck.sh` keeps mypy's cache outside the checkout, on the container's own disk, because every checkout here sits on a host bind mount where the sqlite cache is slow and each worktree's roughly 230 MB would land on the host's disk. The default is `${XDG_CACHE_HOME:-$HOME/.cache}/3tears/mypy/<checkout name>-<8 hex of the sha1 of its resolved absolute path (symlinks resolved)>`: stable for a checkout, distinct between checkouts. If that base directory cannot be created, the script warns and leaves mypy's own default (`.mypy_cache` in the checkout).

A checkout with no cache directory yet is seeded once with a copy, and the script prints one line saying from where. A linked worktree is seeded from the main worktree's directory; any other checkout, or a worktree when the main one has none, from its own legacy `.mypy_cache`. The copy is never shared live. Each sqlite file goes through sqlite's backup API, which snapshots its committed content in one consistent state; its `-wal`, `-shm` and `-journal` files are not copied, since a plain copy from another moment than the snapshot could be replayed into a malformed database. The copy is made in a temporary sibling directory and renamed into place whole, refusing an existing target: a half-copied cache is never used, and when two first runs race the loser keeps the winner's cache. An interrupted seed's temporary directory is removed, and any over an hour old is swept. mypy checks each entry by version, options, size, mtime and content hash, so a copied cache is sound. If seeding fails the run goes cold with a warning and still typechecks.

Each per-checkout directory holds a `.checkout-path` file naming its checkout. When a new checkout is seeded, the directories whose named checkout no longer exists (a removed worktree) are deleted, so caches do not outlive their worktrees. A directory without that file is never touched.

An explicit `--cache-dir` or `MYPY_CACHE_DIR` wins and nothing is seeded. A container rebuild loses the cache, harmlessly: the next run is cold. `.mypy_cache` stays in `.gitignore`, since editors and a bare `mypy` still write it. Moving a worktree's `.venv` onto the container's disk, which would also speed a worktree's runs, is not part of this. To delete the old in-checkout caches on the bind mount once they are seeded, run this with `<repo root>` replaced by the main checkout's path:

```bash
find <repo root> -maxdepth 4 -name .mypy_cache -type d -prune -exec rm -rf {} +
```
