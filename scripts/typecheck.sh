#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

# shellcheck source=scripts/_tool.sh
source "$REPO_ROOT/scripts/_tool.sh"

# Run mypy across the typechecked packages' sources AND tests, or over one package's.
# Usage: ./scripts/typecheck.sh [--src|--tests] [package] [extra mypy args...]
# Examples:
#   ./scripts/typecheck.sh                  # every package's sources, the evals example hosts, every test file
#   ./scripts/typecheck.sh evals            # threetears.evals, the evals example hosts, packages/evals/tests
#   ./scripts/typecheck.sh agent/memory     # threetears.agent.memory and packages/agent/memory/tests
#   ./scripts/typecheck.sh --tests core     # only packages/core/tests
#   ./scripts/typecheck.sh --src            # only the sources (and the evals example hosts)
#   ./scripts/typecheck.sh core --no-incremental
#
# Tests are checked with the same strict config as sources (Pace, 2026-11-12: sources and tests,
# every package, one command, CI runs it). A test file's module name is its path from the
# repository root (``packages.core.tests.unit.conftest``), the name pytest imports it by
# (``--import-mode=importlib``, ``pythonpath = ["."]``) and the one tests spell in their own imports
# (``from packages.agent.tools.tests.testing_utils import ...``), so every test tree is checked in
# one run from the root with no clash between two packages' ``tests/unit/conftest.py``. A package
# whose directory is no valid module name (``scheduled-jobs``) is checked in a run of its own with
# its ``tests/`` as the package base, the base its relative imports resolve from.
# The package name is the one ``test.sh`` takes (a directory under ``packages/``). Its import roots
# are read off its ``src/threetears/`` layout, so a new package needs no entry here.
#
# Why modules are addressed by ``-p``: the agent-namespace move
# (packages/agent-memory -> packages/agent/memory, etc.) nests src/
# two levels deep which mypy cannot resolve from file paths alone, so
# we address the modules by ``-p threetears.<x>``, resolving them through
# MYPYPATH + the installed-editable layout.
#
# This is the SINGLE SOURCE OF TRUTH for the mypy target set: CI calls this
# script (see .github/workflows/ci.yml) so the two can never drift apart.
#
# Where mypy's cache lives: outside the checkout, on the machine's own disk. Every checkout here is on a
# host bind mount, where mypy's sqlite cache is slow and a worktree's 230 MB cache lands on the host's disk.
# With no ``--cache-dir`` in the arguments and ``MYPY_CACHE_DIR`` unset, the cache is
# ``${XDG_CACHE_HOME:-$HOME/.cache}/3tears/mypy/<checkout name>-<8 hex of sha1 of its resolved absolute path>``: stable
# per checkout, distinct between checkouts. An explicit ``--cache-dir`` or ``MYPY_CACHE_DIR`` wins. When the
# base directory cannot be created or written, MYPY_CACHE_DIR stays unset (mypy's own default) with a warning.
# A checkout whose directory does not exist yet is seeded once with a COPY: a linked worktree from the main
# worktree's directory, anything else (or when that is missing) from its own legacy ``.mypy_cache``. mypy checks
# every entry by version, options, size, mtime and content hash, so a copied cache is sound. Never shared live:
# branches would overwrite each other's entries. Each sqlite file is copied with sqlite's backup API, which
# snapshots its committed content in one consistent state, and its -wal/-shm/-journal files are skipped (a
# plain copy of those, from another moment than the snapshot, could be replayed into a malformed db). The copy
# is made in a temporary sibling and renamed into place whole, refusing an existing target, so a half-copied
# cache is never used and two racing first runs cannot nest one copy in the other. An interrupted seed's
# temporary directory is removed by a trap, and stale ones (over an hour) are swept. Each per-checkout
# directory carries a ``.checkout-path`` marker naming its checkout; seeding prunes the directories whose
# marked checkout no longer exists, and never one without a marker. A failed seed runs cold with a warning.
# A container rebuild loses the cache, harmlessly. See docs/dev-workflow.md.
#
# Every package in this workspace is strict-mypy checked here, and ``[tool.mypy] files``
# in the root pyproject lists the same set of source trees. Both matter and they are not
# interchangeable: this script is what CI runs, while ``files`` is what a bare
# ``uv run mypy`` uses -- an editor, or anyone invoking mypy directly. When they disagree
# the two report different answers on the same code, which is worse than either being
# wrong, because whichever one you happen to run looks authoritative.
#
# They did disagree: 28 targets here against 21 entries there, so a bare mypy silently
# skipped six packages this script checks. Keep both in step. A package added to the
# workspace without a line in each is a package nobody is checking, and the gap is
# invisible because the gate still passes.
MYPYPATH_ALL=packages/conversations/src:packages/messaging/src:packages/connector/src:packages/mcp/src:packages/agent/workspace/src:packages/core/src:packages/nats/src:packages/observe/src:packages/agent/acl/src:packages/agent/audit/src:packages/agent/identity/src:packages/agent/intention/src:packages/agent/knowledge/src:packages/agent/memory/src:packages/agent/skills/src:packages/agent/tools/src:packages/agent/wake/src:packages/channels/src:packages/datasources/src:packages/enforcement/src:packages/epoch/src:packages/evals/src:packages/langgraph/src:packages/interfaces/src:packages/models/src:packages/numbers/src:packages/object-store/src:packages/registry/src:packages/scheduled-jobs/src:packages/scrape/src:packages/search/src:packages/tool-contract/src:packages/tool-schema/src:packages/backup/src:packages/geo/src:packages/iam/src

# mypy_cache_key <checkout dir>: the per-checkout cache directory name.
mypy_cache_key() {
    local hash
    hash=$(printf '%s' "$1" | { sha1sum 2>/dev/null || shasum; } | cut -c1-8)
    printf '%s-%s' "$(basename "$1")" "$hash"
}

# Remove per-checkout cache directories under $1 whose marker names a checkout that no longer exists, and
# stale half-made seeds. A directory without a marker is never touched.
prune_mypy_caches() {
    local base="$1" dir path
    find "$base" -maxdepth 1 -name '*.seeding.*' -mmin +60 -exec rm -rf {} + 2>/dev/null || true
    for dir in "$base"/*/; do
        dir="${dir%/}"
        [ -f "$dir/.checkout-path" ] || continue
        IFS= read -r path <"$dir/.checkout-path" || true
        if [ -n "$path" ] && [ ! -e "$path" ]; then
            rm -rf "$dir"
        fi
    done
}

# Create cache directory $1 and mark it as checkout $2's, so a later prune knows whose it is.
mark_mypy_cache() {
    { mkdir -p "$1" && printf '%s\n' "$2" >"$1/.checkout-path"; } 2>/dev/null || true
}

# Copy mypy cache $1 to $2 for checkout $3: each sqlite file by the backup API (its -wal/-shm/-journal skipped),
# the rest plainly, into a sibling temporary directory that is renamed into place when whole. Returns 0 when it
# seeded, 3 when $2 appeared meanwhile (a racing first run; the existing one is used), 1 on failure.
seed_mypy_cache() {
    local src="$1" dest="$2" checkout="$3" rc=0
    mkdir -p "$(dirname "$dest")" || return 1
    SEED_TMP=$(mktemp -d "$dest.seeding.XXXXXX") || return 1
    trap 'rm -rf "$SEED_TMP"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    python3 - "$src" "$SEED_TMP" "$dest" "$checkout" <<'PY' || rc=$?
import os, shutil, sqlite3, sys
src, tmp, dest, checkout = sys.argv[1:5]
for root, _dirs, files in os.walk(src):
    out = os.path.join(tmp, os.path.relpath(root, src))
    os.makedirs(out, exist_ok=True)
    for name in files:
        if name.endswith(("-wal", "-shm", "-journal")):
            continue
        s, d = os.path.join(root, name), os.path.join(out, name)
        if name.endswith(".db"):
            a, b = sqlite3.connect(s, timeout=60), sqlite3.connect(d)
            a.backup(b)
            a.close()
            b.close()
        else:
            shutil.copy2(s, d)
with open(os.path.join(tmp, ".checkout-path"), "w") as marker:
    marker.write(checkout + "\n")
try:
    os.rename(tmp, dest)
except OSError:
    if os.path.exists(dest):
        sys.exit(3)
    raise
PY
    rm -rf "$SEED_TMP"
    trap - EXIT INT TERM
    return "$rc"
}

# Point mypy at the per-checkout cache (see the header), seeding it when new.
setup_mypy_cache() {
    local arg base dir main checkout src="" rc=0
    [ -n "${MYPY_CACHE_DIR:-}" ] && return 0
    for arg in "$@"; do
        case "$arg" in --cache-dir | --cache-dir=*) return 0 ;; esac
    done
    [ -z "${XDG_CACHE_HOME:-}${HOME:-}" ] && return 0
    base="${XDG_CACHE_HOME:-$HOME/.cache}/3tears/mypy"
    if ! mkdir -p "$base" 2>/dev/null || [ ! -w "$base" ] || [ ! -x "$base" ]; then
        echo "typecheck.sh: warning: cannot create or write $base; mypy keeps its default cache location" >&2
        return 0
    fi
    # Resolved paths throughout: the main worktree is printed resolved, so the key and marker must agree.
    checkout=$(cd "$REPO_ROOT" && pwd -P)
    dir="$base/$(mypy_cache_key "$checkout")"
    export MYPY_CACHE_DIR="$dir"
    [ -e "$dir" ] && return 0
    prune_mypy_caches "$base"
    main=$(git worktree list --porcelain 2>/dev/null | sed -n '1s/^worktree //p' || true)
    if [ -n "$main" ] && [ "$main" != "$checkout" ] && [ -d "$base/$(mypy_cache_key "$main")" ]; then
        src="$base/$(mypy_cache_key "$main")"
    elif [ -d "$checkout/.mypy_cache" ]; then
        src="$checkout/.mypy_cache"
    fi
    if [ -z "$src" ]; then
        # Nothing to seed from: still mark the directory so a later prune knows whose it is.
        mark_mypy_cache "$dir" "$checkout"
        return 0
    fi
    seed_mypy_cache "$src" "$dir" "$checkout" || rc=$?
    case "$rc" in
        0) echo "typecheck.sh: seeded the mypy cache $dir from $src" >&2 ;;
        3) ;;
        *)
            echo "typecheck.sh: warning: could not seed the mypy cache from $src; running cold" >&2
            mark_mypy_cache "$dir" "$checkout"
            ;;
    esac
}
setup_mypy_cache "$@" || echo "typecheck.sh: warning: mypy cache setup failed; running with mypy's default" >&2

PART=all
case "${1:-}" in
    --src) PART=src; shift ;;
    --tests) PART=tests; shift ;;
esac

PACKAGE=""
if [ $# -gt 0 ] && [[ "$1" != -* ]]; then
    PACKAGE="${1%/}"
    shift
    if [ ! -d "packages/$PACKAGE/src/threetears" ]; then
        echo "typecheck.sh: no package 'packages/$PACKAGE' with a src/threetears tree" >&2
        exit 2
    fi
fi

TARGETS=()
if [ -n "$PACKAGE" ]; then
    # Every import root under src/threetears/: a directory with an __init__.py is a root, one
    # without is a namespace (agent/) and is descended into.
    collect_roots() {
        # nullglob for this walk alone: without it a directory with no subdirectory yields a literal `*`, which has
        # no __init__.py, so the walk recursed into it forever.
        local dir restore
        restore=$(shopt -p nullglob || true)
        shopt -s nullglob
        for dir in "$1"/*/; do
            dir="${dir%/}"
            [ "$(basename "$dir")" = "__pycache__" ] && continue
            if [ -f "$dir/__init__.py" ]; then
                TARGETS+=(-p "$2.$(basename "$dir")")
            else
                collect_roots "$dir" "$2.$(basename "$dir")"
            fi
        done
        eval "$restore"
    }
    collect_roots "packages/$PACKAGE/src/threetears" threetears
else
    TARGETS=(
        -p threetears.core
        -p threetears.knowledge
        -p threetears.agent.identity
        -p threetears.agent.intention
        -p threetears.agent.knowledge
        -p threetears.agent.memory
        -p threetears.agent.skills
        -p threetears.agent.tools
        -p threetears.agent.wake
        -p threetears.channels
        -p threetears.datasources
        -p threetears.interfaces
        -p threetears.object_store
        -p threetears.backup
        -p threetears.scrape
        -p threetears.search
        -p threetears.numbers
        -p threetears.tool_contract
        -p threetears.tool_schema
        -p threetears.registry
        -p threetears.epoch
        -p threetears.evals
        -p threetears.scheduled_jobs
        -p threetears.enforcement
        -p threetears.agent.acl
        -p threetears.agent.audit
        -p threetears.nats
        -p threetears.observe
        -p threetears.models
        -p threetears.mcp
        -p threetears.messaging
        -p threetears.connector
        -p threetears.conversations
        -p threetears.langgraph
        -p threetears.agent.workspace
        -p threetears.geo
        -p threetears.iam
    )
fi

STATUS=0

if [ "$PART" != tests ]; then
    MYPYPATH="$MYPYPATH_ALL" \
        run_tool mypy \
            --explicit-package-bases \
            "${TARGETS[@]}" \
            "$@" || STATUS=1
fi

# The eval package's two example hosts are reference code an adopter copies, so they are held to
# what an adopter's own code meets: strict mypy, importing the engine's public roots. That is what
# proves a host can implement the engine's protocols (a completion client, a candidate kind, a
# document store) from the exported names alone. A separate run, because no ``tests/`` tree is a
# package target above; the two directories are named by file, and the repository root is on the
# path because the hosts import their own fixture package by its repository path.
if [ "$PART" != tests ] && { [ -z "$PACKAGE" ] || [ "$PACKAGE" = "evals" ]; }; then
    MYPYPATH=.:packages/evals/src \
        run_tool mypy \
            --explicit-package-bases \
            --namespace-packages \
            packages/evals/tests/fixtures/toyhost/*.py \
            packages/evals/tests/fixtures/courierhost/*.py || STATUS=1
fi

# The test files: every git-tracked .py under a package's tests/ (and the repository's own tests/
# for the whole run). packages/scrape/sidecar is a separate deployable with its own venv and CI
# (see the pytest addopts in pyproject.toml), so its tests are not this workspace's.
# packages/evals/onramp/apps holds the apps an eval hands an agent, copied as they are into each trial: annotating them would
# change the trial, so they are not checked.
if [ "$PART" != src ]; then
    if [ -n "$PACKAGE" ]; then
        TEST_DIRS=("packages/$PACKAGE/tests")
    else
        TEST_DIRS=(tests)
        while IFS= read -r dir; do
            TEST_DIRS+=("$dir")
        done < <(git ls-files 'packages/*/tests/*.py' | grep -vE '^packages/(scrape/sidecar|evals/onramp/apps)/' \
            | sed -E 's#^(.*/tests)/.*#\1#' | sort -u)
    fi
    ROOT_FILES=()
    for dir in "${TEST_DIRS[@]}"; do
        files=()
        while IFS= read -r file; do
            files+=("$file")
        done < <(git ls-files "$dir/*.py" | grep -vE '^packages/(scrape/sidecar|evals/onramp/apps)/')
        [ ${#files[@]} -eq 0 ] && continue
        if [[ "$dir" =~ ^[A-Za-z_][A-Za-z0-9_/]*$ ]]; then
            ROOT_FILES+=("${files[@]}")
        else
            MYPYPATH="$MYPYPATH_ALL:$dir" \
                run_tool mypy \
                    --explicit-package-bases \
                    "${files[@]}" \
                    "$@" || STATUS=1
        fi
    done
    if [ ${#ROOT_FILES[@]} -gt 0 ]; then
        MYPYPATH="$MYPYPATH_ALL" \
            run_tool mypy \
                --explicit-package-bases \
                "${ROOT_FILES[@]}" \
                "$@" || STATUS=1
    fi
fi

exit $STATUS
