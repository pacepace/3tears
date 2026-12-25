#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"
# where test.sh and test-integration.sh will run their suites: the functions they route by themselves
. "$REPO_ROOT/scripts/_route.sh"

# Run all checks: lint, typecheck, tests, and the dependency-version suites CI runs beside them.
#
# Usage: ./scripts/check-all.sh [--boundary]
#   --boundary   the gate before a pull request into develop or main: the integration suite runs on YugabyteDB too,
#                whatever the branch changed. Without it, the YugabyteDB suites run only when the branch's changes
#                reach the database (scripts/test-integration.sh, scripts/gate_scope.py).
#
# The gate's test suites run on the testament pool: the unit and integration suites, and the suites with dependency
# versions of their own (the MCP SDK floors, the OpenTelemetry floor, the sidecar). The unit suite's wall-clock tests
# (`loop_timing`) are not among them: a package's run of test.sh sends them, and CI runs them all. This machine only
# waits for them: they are sent first, and run while lint and typecheck run here one after the other. Each pool run
# writes to a log of its own, printed whole when it ends. A red ends the gate with its status and stops what is still
# running, so a failure is not held behind the slowest suite: a local red at once, a pool red as soon as the local
# step running when it arrives ends (those steps stream their output here, so none is cut short).
#
# Off the pool route (no testament, CI, TESTAMENT=off, or one of test.sh's environment gates set), test.sh runs the
# unit suite here: four pytest workers, then the loop_timing tests serially. Beside lint, strict mypy and the other
# suites on the same cores, a bound on the code becomes a bound on the machine, and the loop-stall guard and the
# loop_timing tests fail at random. So there the unit suite is a local step of its own, run first and alone, with
# the same rules: exit 2 is no verdict, reported at the end; any other red ends the gate. The floor suites and the
# sidecar take the same route as the unit suite (scripts/_route.sh), so there they are local steps too, after lint and
# typecheck.
BOUNDARY=""
for arg in "$@"; do
    case "$arg" in
        --boundary) BOUNDARY=1 ;;
        *)
            echo "check-all.sh: unknown argument '$arg' (usage: ./scripts/check-all.sh [--boundary])" >&2
            exit 2
            ;;
    esac
done
if [ -n "$BOUNDARY" ]; then
    export THREETEARS_GATE=boundary
fi

LOGS="$(mktemp -d "${TMPDIR:-/tmp}/check-all.XXXXXX")"
#: the pool runs still going, by name: their pids
POOL_NAMES=()
POOL_PIDS=()

# stop process $1 and everything it started, children first (test.sh starts testament, which holds the pool's run)
stop_tree() {
    local child
    for child in $(pgrep -P "$1" 2>/dev/null); do
        stop_tree "$child"
    done
    kill "$1" 2>/dev/null || true
}
cleanup() {
    local pid
    for pid in ${POOL_PIDS+"${POOL_PIDS[@]}"}; do
        [ -z "$pid" ] || stop_tree "$pid"
    done
    rm -rf "$LOGS"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# start pool run $1 (its name) as the command after it, its output and exit status to its own files
start_pool() {
    local name="$1"
    shift
    (
        status=0
        "$@" >"$LOGS/${name}.log" 2>&1 || status=$?
        # written whole, then moved into place: the gate polls for the file, and must never read it half-written
        echo "$status" >"$LOGS/${name}.status.tmp"
        mv "$LOGS/${name}.status.tmp" "$LOGS/${name}.status"
    ) &
    POOL_NAMES+=("$name")
    POOL_PIDS+=("$!")
}

# Exit 2 from a pool run means testament gave no verdict: the pool, this machine's key or its testament release
# stopped the run (the manifest is pool-only). The gate goes on, and fails at the end saying which suite did not run.
# Any other non-zero status is a red: the gate stops at once with it. docs/testing.md, "When the pool is down".
#
# the suites that ended so, on the pool or here: the line the gate ends with for each
NO_VERDICT=()

# what a suite is called in the gate's output, by the name its run has here
suite_title() {
    case "$1" in
        unit) echo "unit suite" ;;
        integration) echo "integration suite" ;;
        mcp-floor) echo "MCP floor suite" ;;
        otel-floor) echo "OpenTelemetry floor suite" ;;
        sidecar) echo "sidecar suite" ;;
        *) echo "$1" ;;
    esac
}

# record that suite $1 got no verdict, and why ($2)
no_verdict() {
    local title
    title="$(suite_title "$1")"
    # as a sentence starts (bash 3.2 has no ${title^})
    NO_VERDICT+=("$(printf '%s' "${title:0:1}" | tr '[:lower:]' '[:upper:]')${title:1} NOT run: $2")
}

# print a finished pool run's log and record its status; a red ends the gate
finish_pool() {
    local index="$1" name="${POOL_NAMES[$1]}" status title
    title="$(suite_title "$name")"
    # absent when the run's shell died before writing it (collect_pool): a run that left no status is a red
    status="$(cat "$LOGS/${name}.status" 2>/dev/null || true)"
    case "$status" in
        '' | *[!0-9]*)
            echo "check-all.sh: the ${title}'s run left no exit status ('${status}'); treating it as red" >&2
            status=1
            ;;
    esac
    wait "${POOL_PIDS[$index]}" 2>/dev/null || true
    # reaped: its pid may be reused, so the exit trap must not signal it
    POOL_PIDS[index]=""
    echo ""
    echo "=== Tests (${title}, on the pool): exit ${status} ==="
    cat "$LOGS/${name}.log"
    if [ "$status" -eq 2 ]; then
        no_verdict "$name" "testament gave no verdict (exit 2)."
    elif [ "$status" -ne 0 ]; then
        echo "" >&2
        echo "=== ${title} failed (exit ${status}); stopping the gate ===" >&2
        exit "$status"
    fi
}

# print every pool run that has finished; with $1 = wait, block until all have
collect_pool() {
    local index pending
    while :; do
        pending=""
        for index in ${POOL_NAMES+"${!POOL_NAMES[@]}"}; do
            [ -n "${POOL_PIDS[$index]}" ] || continue
            if [ -e "$LOGS/${POOL_NAMES[$index]}.status" ]; then
                finish_pool "$index"
            elif ! kill -0 "${POOL_PIDS[$index]}" 2>/dev/null && [ ! -e "$LOGS/${POOL_NAMES[$index]}.status" ]; then
                # its shell is gone and wrote no status (killed outright, or the write failed): without this the
                # gate would wait for it forever. Checked again after the liveness test, since a run that ends
                # between the two writes its status first.
                finish_pool "$index"
            else
                pending=1
            fi
        done
        if [ -z "$pending" ] || [ "${1:-}" != "wait" ]; then
            return 0
        fi
        sleep 1
    done
}

# a local step: run it here, its output as it comes; a red ends the gate (after any pool run that already finished
# red, which collect_pool reports first)
local_step() {
    local title="$1" status=0
    shift
    collect_pool
    echo ""
    echo "=== ${title} ==="
    "$@" || status=$?
    if [ "$status" -ne 0 ]; then
        collect_pool
        echo "" >&2
        echo "=== ${title} failed (exit ${status}); stopping the gate ===" >&2
        exit "$status"
    fi
}

# suite $1 (its name) run here by the command after it, off the pool route. The pool runs' rules: exit 2 is no verdict
# (its script refused, or pytest stopped before the tests ran), named at the end; any other red ends the gate.
local_suite() {
    local name="$1" status=0 title
    title="$(suite_title "$1")"
    shift
    collect_pool
    echo ""
    echo "=== Tests (${title}, here: ${unit_here}) ==="
    "$@" || status=$?
    if [ "$status" -eq 2 ]; then
        no_verdict "$name" "$(basename "$1") gave no verdict here (exit 2; its message above says why)."
    elif [ "$status" -ne 0 ]; then
        collect_pool
        echo "" >&2
        echo "=== ${title} failed (exit ${status}); stopping the gate ===" >&2
        exit "$status"
    fi
}

# test.sh's own route for a whole-suite run, by the function test.sh routes by (scripts/_route.sh): the pool where
# testament is on PATH, outside CI, without TESTAMENT=off and with none of its environment gates set; here otherwise.
unit_here="$(unit_route_off)"
if [ -z "$unit_here" ]; then
    echo "=== Tests (unit suite, on the pool): sent ==="
    start_pool unit "$REPO_ROOT/scripts/test.sh"
fi

# The integration suite, on the pool only: on PostgreSQL with its speed tests, and on YugabyteDB where the branch's
# changes reach the database or the gate is the boundary's (test-integration.sh sends its suites at once, and a red in
# any outranks another's no verdict). Where the pool route is not taken (no testament, CI, TESTAMENT=off),
# test-integration.sh would run the suite here through testcontainers -- about an hour, or, without Docker, every test
# skipped and the gate green -- so the gate does not run it, and fails at the end saying so. A local run stays a choice
# made with test-integration.sh itself. The docker and secrets tests (`test-integration.sh --here`) are not part of the
# gate: they need Docker or a credential, and a change that touches what they cover runs them on purpose (CLAUDE.md,
# "Scripts").
integration_skipped="$(testament_route_off)"
if [ -n "$integration_skipped" ]; then
    echo "=== Tests (integration suite): not run: ${integration_skipped} ===" >&2
else
    echo "=== Tests (integration suite, on the pool): sent ==="
    start_pool integration "$REPO_ROOT/scripts/test-integration.sh" -rs
fi

# The suites with dependency versions of their own, by the route the unit suite takes: their scripts decide by the same
# function (send_suite, scripts/_route.sh). CI's static job runs the two floors too.
if [ -z "$unit_here" ]; then
    echo "=== Tests (the MCP and OpenTelemetry floors, the sidecar, on the pool): sent ==="
    start_pool mcp-floor "$REPO_ROOT/scripts/test-mcp-floor.sh" -q
    start_pool otel-floor "$REPO_ROOT/scripts/test-otel-floor.sh" -q
    start_pool sidecar "$REPO_ROOT/scripts/test-sidecar.sh"
fi

# off the pool route the unit suite runs here, before the other local steps and alone (the header says why)
if [ -n "$unit_here" ]; then
    local_suite unit "$REPO_ROOT/scripts/test.sh"
fi

local_step "Lint" "$REPO_ROOT/scripts/lint.sh"
local_step "Typecheck" "$REPO_ROOT/scripts/typecheck.sh"
if [ -n "$unit_here" ]; then
    local_suite mcp-floor "$REPO_ROOT/scripts/test-mcp-floor.sh" -q
    local_suite otel-floor "$REPO_ROOT/scripts/test-otel-floor.sh" -q
    # The sidecar has its own venv (nodriver is AGPL and never enters the workspace one), so the
    # workspace suite carries --ignore for it. Ruff still formats its source, and mypy still does not
    # check it, which left a window where an autofix could write a syntax error that every gate
    # reported as clean. This closes it.
    local_suite sidecar "$REPO_ROOT/scripts/test-sidecar.sh"
fi

echo ""
echo "=== Waiting for the pool runs ==="
collect_pool wait

if [ ${#NO_VERDICT[@]} -gt 0 ] || [ -n "$integration_skipped" ]; then
    echo ""
    for line in ${NO_VERDICT+"${NO_VERDICT[@]}"}; do
        echo "=== ${line} ===" >&2
    done
    if [ -n "$integration_skipped" ]; then
        echo "=== Integration suite NOT run here: ${integration_skipped}; run ./scripts/test-integration.sh -rs where the pool is reachable, or TESTAMENT=off TESTAMENT_OFF_REASON=\"...\" ./scripts/test-integration.sh <package> -rs on a machine with Docker. ===" >&2
    fi
    echo "=== Every other check passed. docs/testing.md, \"When the pool is down\", says what gates a PR meanwhile. ===" >&2
    exit 2
fi

echo ""
echo "=== All checks passed ==="
