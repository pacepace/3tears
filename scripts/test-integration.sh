#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"
# where the suite runs (testament_route_off): one definition, which check-all.sh reads too
. "$REPO_ROOT/scripts/_route.sh"

# Run the integration tests -- the ones ./scripts/test.sh deliberately excludes.
#
# Usage: ./scripts/test-integration.sh [--dry-run] [--yugabyte] [--all] [package] [test paths...] [extra pytest args...]
#        ./scripts/test-integration.sh --here [--dry-run] [extra pytest args...]
# Examples:
#   ./scripts/test-integration.sh -rs                  # the integration suite, on the testament pool
#   ./scripts/test-integration.sh scheduled-jobs       # one package's part of it
#   ./scripts/test-integration.sh --dry-run -rs        # print the command, run nothing
#   ./scripts/test-integration.sh --yugabyte -rs       # the YugabyteDB suites too, whatever the branch changed
#   ./scripts/test-integration.sh --all -rs            # every area, whatever the branch changed
#   ./scripts/test-integration.sh --here -rs           # the docker and secrets tests, on this machine
#
# Test paths come first, before any option, and lie under packages/ or tests/.
#
# `test.sh` runs `-m "not integration"` so the fast loop stays fast, which is
# correct for a fast loop and wrong for evidence. Cross-pod behaviour lives
# ENTIRELY in these tests: a publish/subscribe subject mismatch and a wedged
# listener both reached a commit on this repo while every unit test passed,
# because nothing in the recorded evidence had ever executed the tests that
# exercise two pods talking to each other.
#
# The suite runs on the testament pool: the paths in .testament.toml's [suites.integration]
# `default_selection`, through `./scripts/test.sh --suite integration`, against Postgres, NATS and S3
# started as child processes inside the pool's container. Its speed tests (`loop_timing`) then run over the
# same paths in [suites.integration_timing], each batch alone on a quiet runner. test.sh's rules hold: its exit 2 (no verdict),
# and its refusal of flags that need one local process (-x, --pdb, ...). Nothing runs on this machine.
#
# A whole run (no package, no test paths) on the pool runs only the integration areas this branch's changes reach:
# each suite gets `--changed-since <the nearest long-lived branch>` (scripts/gate_scope.py --base, the branch its
# YugabyteDB answer reads against), and testament runs an area when a changed path lies in its package or in a package
# it can load (.testament.toml's generated areas, scripts/integration_areas.py says which). A path no area claims (the
# harness, a script, uv.lock, the manifest) runs every area; docs, governance records and packages no area loads
# (evals) run none, and a change that reaches no area is a pass that says so. Every area runs with --all, at the
# boundary (THREETEARS_GATE=boundary: check-all.sh --boundary), when no long-lived branch can be read, and in CI
# (scripts/ci-unit-pool.sh sends no --changed-since). A package or named paths run as named.
#
# `--here` runs the rest, on this machine: HERE_FILES, the tests marked `docker` (they drive a Docker
# daemon themselves, which the pool has none of) or `secrets` (they read a credential, which never ships
# to a runner). Only those marks run (`-m "docker or secrets"`). It is needed when a change touches what
# they cover: scrape's sidecar, search, the nats lame-duck handover in Docker, or the credentialed
# packages (datasources' Redshift, models' Claude CLI, search's Tavily); without the credential a
# `secrets` test skips, saying which. tests/enforcement/test_integration_suite_selection.py holds the
# suite and HERE_FILES to every integration test in the tree, and HERE_FILES to every docker and secrets
# file.
#
# When the pool route is not taken -- no `testament` on PATH, CI, or TESTAMENT=off with a stated
# TESTAMENT_OFF_REASON (the pool is down: docs/testing.md, "When the pool is down") -- the suite's paths
# run here instead, through testcontainers, less the modules marked `process_only` (they check the
# pool's child-process services, which testcontainers can't stand in for). That needs Docker and a
# machine with room: one package at a time on a laptop.
HERE_FILES=(
    packages/core/tests/live/test_bigquery_filtered_contract_live.py
    packages/core/tests/live/test_bigquery_l3_contract_live.py
    packages/core/tests/live/test_bigquery_l3_store_live.py
    packages/datasources/tests/integration/test_redshift_driver_live.py
    packages/datasources/tests/integration/test_redshift_fetch_within_live.py
    packages/datasources/tests/integration/test_transaction_redshift_live.py
    packages/evals/tests/test_onramp_isolation.py
    packages/datasources/tests/integration/test_warehouse_arrow_types_redshift_live.py
    packages/models/tests/live/test_claude_cli_images_live.py
    packages/models/tests/live/test_claude_cli_structured_output_live.py
    packages/nats/tests/integration/test_lame_duck_handover_live.py
    packages/scrape/tests/integration/test_operator_pipe_sidecar.py
    packages/search/tests/test_embedded_smoke.py
    packages/search/tests/test_searxng_live_scoring.py
)

# a command as a shell would take it back: each word quoted where it needs to be
shell_words() {
    local words
    printf -v words '%q ' "$@"
    printf '%s\n' "${words% }"
}

# `--dry-run` and `--here`, anywhere among the arguments
DRY_RUN=""
YUGABYTE=""
ALL=""
HERE=""
ARGS=()
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        --here) HERE=1 ;;
        --yugabyte) YUGABYTE=1 ;;
        --all) ALL=1 ;;
        *) ARGS+=("$arg") ;;
    esac
done
set -- ${ARGS+"${ARGS[@]}"}

if [ -n "$HERE" ]; then
    HERE_CMD=(uv run pytest ${HERE_FILES+"${HERE_FILES[@]}"} -m "docker or secrets" "$@")
    if [ -n "$DRY_RUN" ]; then
        echo "here: $(shell_words ${HERE_CMD+"${HERE_CMD[@]}"})"
        exit 0
    fi
    echo "test-integration.sh --here: the docker and secrets tests, on this machine" >&2
    exec ${HERE_CMD+"${HERE_CMD[@]}"}
fi

PACKAGE=""
if [ $# -gt 0 ] && [[ "$1" != -* ]] && [ -d "packages/$1" ]; then
    PACKAGE="$1"
    shift
fi
TEST_PATHS=()
while [ $# -gt 0 ] && [[ "$1" != -* ]]; do
    case "$1" in
        packages/* | tests/*) ;;
        *)
            echo "test-integration.sh: '$1' is not a test path under packages/ or tests/ (test paths come before any option)" >&2
            exit 2
            ;;
    esac
    if [ ! -e "${1%%::*}" ]; then
        echo "test-integration.sh: '$1' does not exist" >&2
        exit 2
    fi
    TEST_PATHS+=("${1%/}")
    shift
done
EXTRA_ARGS=("$@")

# the integration suite's paths, from the manifest (the one list of what runs on the pool)
if ! command -v python3 >/dev/null 2>&1 || ! python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    echo "test-integration.sh: reading .testament.toml needs python3 3.11 or later (tomllib) on PATH" >&2
    exit 2
fi
SUITE_PATHS=()
listed="$(python3 -I -c '
import tomllib
with open(".testament.toml", "rb") as manifest:
    suites = tomllib.load(manifest).get("suites", {})
for path in suites.get("integration", {}).get("default_selection", []):
    if not path.startswith("-"):
        print(path.rstrip("/"))
')"
while IFS= read -r path; do
    [ -n "$path" ] && SUITE_PATHS+=("$path")
done <<<"$listed"
# the suites run after the integration suite over the same paths, each when the manifest declares it: its speed tests
# (`loop_timing`, each batch alone on a quiet runner: [suites.integration_timing]), then both again on YugabyteDB
# ([suites.integration_yugabyte] and [suites.integration_yugabyte_timing]), one line each: the suite and its label
FOLLOW_SUITES=()
FOLLOW_LABELS=()
listed="$(python3 -I -c '
import tomllib
with open(".testament.toml", "rb") as manifest:
    declared = tomllib.load(manifest).get("suites", {})
for name, label in (
    ("integration_timing", "timing"),
    ("integration_yugabyte", "yugabyte"),
    ("integration_yugabyte_timing", "yugabyte timing"),
):
    if name in declared:
        print(f"{name}\t{label}")
')"
while IFS=$'\t' read -r name label; do
    [ -n "$name" ] || continue
    FOLLOW_SUITES+=("$name")
    FOLLOW_LABELS+=("$label")
done <<<"$listed"

# whether $1 is $2 or lies under it
under() {
    [ "$1" = "$2" ] || [[ "$1" == "$2"/* ]]
}
in_suite() {
    local suite_path
    for suite_path in ${SUITE_PATHS+"${SUITE_PATHS[@]}"}; do
        under "${1%%::*}" "$suite_path" && return 0
    done
    return 1
}

# what runs: the suite's paths the package or the test paths select, and test paths inside the suite's
SELECTION=()
for suite_path in ${SUITE_PATHS+"${SUITE_PATHS[@]}"}; do
    if [ ${#TEST_PATHS[@]} -gt 0 ]; then
        for path in ${TEST_PATHS+"${TEST_PATHS[@]}"}; do
            if [ "$suite_path" != "${path%%::*}" ] && under "$suite_path" "${path%%::*}"; then
                SELECTION+=("$suite_path")
            fi
        done
    elif [ -z "$PACKAGE" ] || under "$suite_path" "packages/${PACKAGE%/}"; then
        SELECTION+=("$suite_path")
    fi
done
for path in ${TEST_PATHS+"${TEST_PATHS[@]}"}; do
    if in_suite "$path"; then
        SELECTION+=("$path")
        continue
    fi
    covered=""
    for suite_path in ${SUITE_PATHS+"${SUITE_PATHS[@]}"}; do
        under "$suite_path" "${path%%::*}" && covered=1
    done
    if [ -z "$covered" ]; then
        echo "test-integration.sh: '$path' is not in the integration suite; the docker and secrets tests run with --here" >&2
        exit 2
    fi
done
if [ ${#SELECTION[@]} -eq 0 ]; then
    echo "test-integration.sh: nothing of the integration suite in what was selected; the docker and secrets tests run with --here" >&2
    exit 5
fi

pool_route=1
route_off="$(testament_route_off)"
if [ "$route_off" = "TESTAMENT=off" ]; then
    if [ -z "${TESTAMENT_OFF_REASON:-}" ]; then
        echo "test-integration.sh: TESTAMENT=off needs a reason: drop it to run the suite on the pool, or say why with TESTAMENT_OFF_REASON=\"...\"" >&2
        exit 2
    fi
    echo "test-integration.sh: running locally, not via testament: ${TESTAMENT_OFF_REASON}" >&2
    pool_route=""
elif [ -n "$route_off" ]; then
    pool_route=""
fi

# The areas a whole run on the pool reaches (the header says why): CHANGED_ARGS is `--changed-since <base>`, or empty
# to run every area. A helper that fails answers on the safe side: every area runs.
CHANGED_ARGS=()
changed_base=""
if [ -n "$pool_route" ] && [ -z "$PACKAGE" ] && [ ${#TEST_PATHS[@]} -eq 0 ]; then
    areas_why=""
    if [ -n "$ALL" ]; then
        areas_why="--all"
    elif [ "${THREETEARS_GATE:-}" = "boundary" ]; then
        areas_why="THREETEARS_GATE=boundary"
    elif changed_base="$(python3 -I scripts/gate_scope.py --base 2>&1)"; then
        CHANGED_ARGS=(--changed-since "$changed_base")
        echo "test-integration.sh: only the integration areas this branch's changes since ${changed_base} reach run; every area runs with --all, or check-all.sh --boundary" >&2
    else
        areas_why="scripts/gate_scope.py found no base: ${changed_base##*$'\n'}"
        changed_base=""
    fi
    [ -z "$areas_why" ] || echo "test-integration.sh: every integration area runs: ${areas_why}" >&2
fi

if [ -n "$pool_route" ]; then
    # test.sh keeps a run local while an environment gate (THREETEARS_EVALS_RECORD, THREETEARS_LIVE_*, TAVILY_API_KEY) is set,
    # since on the pool those tests would skip. The integration suite deselects `secrets` and ships no
    # environment to its runners, so the gates mean nothing to it: the pool call runs without them.
    GATES=()
    while IFS= read -r name; do
        case "$name" in
            THREETEARS_EVALS_RECORD | TAVILY_API_KEY | THREETEARS_LIVE_*) GATES+=(-u "$name") ;;
        esac
    done < <(compgen -e)
    CMD=()
    [ ${#GATES[@]} -eq 0 ] || CMD+=(env ${GATES+"${GATES[@]}"})
    CMD+=(./scripts/test.sh --suite integration ${CHANGED_ARGS+"${CHANGED_ARGS[@]}"} ${SELECTION+"${SELECTION[@]}"} ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"})
    LABEL="on the pool"
else
    # off the pool: the selection runs here, less the modules marked `process_only`, which check the pool's
    # child-process services (a module named on its own is collected, and tests/require_services.py would
    # deselect it, so it is not named at all)
    PROCESS_ONLY=()
    listed="$(python3 -I scripts/integration_marks.py --process-only ${SELECTION+"${SELECTION[@]}"})"
    while IFS= read -r file; do
        [ -n "$file" ] && PROCESS_ONLY+=("$file")
    done <<<"$listed"
    LOCAL=()
    for path in ${SELECTION+"${SELECTION[@]}"}; do
        skip=""
        for file in ${PROCESS_ONLY+"${PROCESS_ONLY[@]}"}; do
            [ "$path" = "$file" ] && skip=1
        done
        [ -n "$skip" ] || LOCAL+=("$path")
    done
    if [ ${#LOCAL[@]} -eq 0 ]; then
        echo "test-integration.sh: what was selected runs only on the pool's process-mode services" >&2
        exit 5
    fi
    CMD=(uv run pytest ${LOCAL+"${LOCAL[@]}"} -m "integration and not docker and not secrets" ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"})
    LABEL="here"
fi

# The YugabyteDB suites cost about three times the whole unit suite a run, and a change that never reaches the
# database cannot behave differently there than on PostgreSQL, which the suite above always runs. So they run when
# asked (--yugabyte), at the boundary (THREETEARS_GATE=boundary: check-all.sh --boundary, before a pull request into
# develop or main), or when this branch's changes reach the database (scripts/gate_scope.py says which paths do and
# why it compares against the nearest long-lived branch). CI takes them on a merge into develop or main, and nightly over
# develop and evals/main once that workflow is on develop (docs/testing.md, "YugabyteDB at the boundary").
if [ -n "$pool_route" ] && [ ${#FOLLOW_SUITES[@]} -gt 0 ]; then
    yugabyte_run=""
    if [ -n "$YUGABYTE" ]; then
        yugabyte_run=1
        yugabyte_why="--yugabyte"
    elif [ "${THREETEARS_GATE:-}" = "boundary" ]; then
        yugabyte_run=1
        yugabyte_why="THREETEARS_GATE=boundary"
    else
        # a helper that fails answers on the safe side: the suites run
        scope="$(python3 -I scripts/gate_scope.py)" || scope=$'yes\nscripts/gate_scope.py could not tell what this branch changed'
        [ "${scope%%$'\n'*}" = "yes" ] && yugabyte_run=1
        yugabyte_why="${scope#*$'\n'}"
    fi
    if [ -z "$yugabyte_run" ]; then
        KEPT_SUITES=()
        KEPT_LABELS=()
        for index in ${FOLLOW_SUITES+"${!FOLLOW_SUITES[@]}"}; do
            case "${FOLLOW_SUITES[$index]}" in
                integration_yugabyte | integration_yugabyte_timing) ;;
                *)
                    KEPT_SUITES+=("${FOLLOW_SUITES[$index]}")
                    KEPT_LABELS+=("${FOLLOW_LABELS[$index]}")
                    ;;
            esac
        done
        if [ ${#KEPT_SUITES[@]} -ne ${#FOLLOW_SUITES[@]} ]; then
            echo "test-integration.sh: the YugabyteDB suites are not run: ${yugabyte_why}; run them with --yugabyte, or check-all.sh --boundary" >&2
        fi
        FOLLOW_SUITES=(${KEPT_SUITES+"${KEPT_SUITES[@]}"})
        FOLLOW_LABELS=(${KEPT_LABELS+"${KEPT_LABELS[@]}"})
    else
        echo "test-integration.sh: the YugabyteDB suites run: ${yugabyte_why}" >&2
    fi
fi

# the integration suite's command (CMD, on the pool route), sent to suite $1
follow_cmd() {
    FOLLOW_CMD=()
    [ ${#GATES[@]} -eq 0 ] || FOLLOW_CMD+=(env ${GATES+"${GATES[@]}"})
    FOLLOW_CMD+=(./scripts/test.sh --suite "$1" ${CHANGED_ARGS+"${CHANGED_ARGS[@]}"} ${SELECTION+"${SELECTION[@]}"} ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"})
}

if [ -n "$DRY_RUN" ]; then
    echo "${LABEL}: $(shell_words ${CMD+"${CMD[@]}"})"
    if [ -n "$pool_route" ]; then
        for index in ${FOLLOW_SUITES+"${!FOLLOW_SUITES[@]}"}; do
            follow_cmd "${FOLLOW_SUITES[$index]}"
            echo "${LABEL}, ${FOLLOW_LABELS[$index]}: $(shell_words ${FOLLOW_CMD+"${FOLLOW_CMD[@]}"})"
        done
    fi
    exit 0
fi
if [ -z "$pool_route" ]; then
    echo "test-integration.sh: the integration suite, here, through testcontainers: ${LOCAL+${LOCAL[*]}}" >&2
fi
if [ -z "$pool_route" ] || { [ ${#FOLLOW_SUITES[@]} -eq 0 ] && [ ${#CHANGED_ARGS[@]} -eq 0 ]; }; then
    exec ${CMD+"${CMD[@]}"}
fi
# on the pool: the suite and each follow-up suite over the same paths, all sent at once. They wait on the pool's
# runners, not this machine, so one after another only adds their waits up: the timing suites each wait for a quiet
# runner, and the YugabyteDB suite is the longest of them. Each writes to a log of its own, printed whole when it
# ends, in suite order, so two suites' lines never interleave. An interrupt or an exit stops every run still going
# (with its testament client), so none outlives the script.
# A suite's 5 is pytest's "no tests collected":
# paths holding only speed tests leave the suite nothing, paths holding none leave the timing suites nothing, and paths
# whose tests never reach the database leave the YugabyteDB ones nothing; the run is 5 only when every suite found
# none. Under --changed-since every suite is 5 when the change reaches no area (testament says "no area selected"):
# that is a pass, said in a line, never a red, since nothing the change could break is there to run; a 5 testament
# does not explain so stays the run's 5. Otherwise a red (any other non-zero status but 2) is the run's, the first
# one; a red outranks a 2 (test.sh's no verdict: the pool could not take a suite, or no quiet runner came for a timing
# one, which test.sh has already said), since check-all.sh reads a 2 as "not run" and goes on. With no red, a 2 is the
# run's.
LOGS="$(mktemp -d "${TMPDIR:-/tmp}/test-integration.XXXXXX")"
PIDS=()
# stop process $1 and everything it started, children first (test.sh starts testament, which holds the pool's run)
stop_tree() {
    local child
    for child in $(pgrep -P "$1" 2>/dev/null); do
        stop_tree "$child"
    done
    kill "$1" 2>/dev/null || true
}
stop_runs() {
    local pid
    for pid in ${PIDS+"${PIDS[@]}"}; do
        [ -z "$pid" ] || stop_tree "$pid"
    done
    rm -rf "$LOGS"
}
trap stop_runs EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
SUITES=(integration ${FOLLOW_SUITES+"${FOLLOW_SUITES[@]}"})
echo "test-integration.sh: on the pool at once: ${SUITES+${SUITES[*]}}" >&2
for name in ${SUITES+"${SUITES[@]}"}; do
    follow_cmd "$name"
    ${FOLLOW_CMD+"${FOLLOW_CMD[@]}"} >"$LOGS/${name}.log" 2>&1 &
    PIDS+=("$!")
done
statuses=()
red=""
none=""
nothing=1
no_area=""
for index in ${SUITES+"${!SUITES[@]}"}; do
    name="${SUITES[$index]}"
    code=0
    wait "${PIDS[$index]}" || code=$?
    # reaped: its pid may be reused, so the exit trap must not signal it
    PIDS[index]=""
    echo "=== test-integration.sh: suite ${name} (exit ${code}) ===" >&2
    cat "$LOGS/${name}.log" >&2
    statuses+=("${name} ${code}")
    if [ "$name" = integration ] && [ "$code" -eq 5 ] && [ ${#CHANGED_ARGS[@]} -gt 0 ] &&
        grep -q "no area selected" "$LOGS/${name}.log"; then
        no_area=1
    fi
    [ "$code" -eq 5 ] || nothing=""
    if [ "$code" -eq 2 ]; then
        none=2
    elif [ "$code" -ne 0 ] && [ "$code" -ne 5 ] && [ -z "$red" ]; then
        red=$code
    fi
done
if [ -n "$nothing" ] && [ -n "$no_area" ]; then
    echo "test-integration.sh: no integration area reaches this change (since ${changed_base}): nothing to run, which is a pass; every area runs with --all" >&2
    exit 0
fi
if [ -n "$nothing" ]; then
    exit 5
fi
if [ -n "$red" ] || [ -n "$none" ]; then
    echo "test-integration.sh: suite exits: ${statuses+${statuses[*]}}" >&2
fi
if [ -n "$red" ]; then
    exit "$red"
fi
exit "${none:-0}"
