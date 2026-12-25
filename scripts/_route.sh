# Sourced by test.sh, test-integration.sh, test-mcp-floor.sh, test-otel-floor.sh, test-sidecar.sh and check-all.sh; not
# run directly.
#
# Where a suite runs: on the testament pool, or on this machine. The test scripts route by these
# functions, and check-all.sh reads the same ones to know, before it starts them, where each will run (its header says
# why that matters), so the gate and the scripts it runs cannot disagree. tests/test_check_all_script.py holds check-all's
# answer to where test.sh really ran.

# testament_route_off: why a run does not take the pool route, or nothing when it does: testament is not on PATH, CI is
# set, or TESTAMENT=off, in that order. test-integration.sh routes by this alone: its pool call runs without test.sh's
# environment gates (it says why).
testament_route_off() {
    if ! command -v testament >/dev/null 2>&1; then
        echo "testament is not on PATH"
    elif [ -n "${CI:-}" ]; then
        echo "CI is set"
    elif [ "${TESTAMENT:-}" = "off" ]; then
        echo "TESTAMENT=off"
    fi
}

# env_gate_set: whether one of test.sh's environment gates is set (THREETEARS_EVALS_RECORD, THREETEARS_LIVE_*, TAVILY_API_KEY), which
# keeps its run here, since on runners without the variable its tests would skip (test.sh says more).
# scripts/test-integration.sh clears the same names for its pool call (tests/test_test_integration_script.py holds the
# two lists to each other).
env_gate_set() {
    env | grep -E '^(THREETEARS_EVALS_RECORD|THREETEARS_LIVE_[A-Za-z0-9_]*|TAVILY_API_KEY)=' >/dev/null
}

# unit_route_off: why test.sh's run stays here, or nothing when it goes to the pool: testament_route_off's reasons, then
# an environment gate.
unit_route_off() {
    local why
    why="$(testament_route_off)"
    if [ -z "$why" ] && env_gate_set; then
        why="an environment gate is set"
    fi
    printf '%s\n' "$why"
}

# off_by_choice: whether TESTAMENT=off alone keeps a run here, so that it owes a TESTAMENT_OFF_REASON. Not where
# something else would have kept it here anyway: no testament, CI, or an environment gate, set beside it or not.
# test.sh and send_suite ask by this.
off_by_choice() {
    [ "$(testament_route_off)" = "TESTAMENT=off" ] && ! env_gate_set
}

# send_suite <suite> [pytest options]: a script whose tests are a pool suite of their own (the two floors, the sidecar)
# calls this first. On the pool route it runs that suite through test.sh and never returns, so test.sh's rules hold: its
# exit 2 when the pool gives no verdict, and never a local run in its place. Off the pool route it returns, saying why
# where testament is installed, and the script runs its tests here. TESTAMENT=off needs its reason as in test.sh.
send_suite() {
    local suite="$1" script why
    script="$(basename "$0")"
    shift
    why="$(unit_route_off)"
    if [ -z "$why" ]; then
        exec "$REPO_ROOT/scripts/test.sh" --suite "$suite" "$@"
    fi
    if off_by_choice; then
        if [ -z "${TESTAMENT_OFF_REASON:-}" ]; then
            echo "${script}: TESTAMENT=off needs a reason: drop it to run on the pool, or say why with TESTAMENT_OFF_REASON=\"...\"" >&2
            exit 2
        fi
        why="$TESTAMENT_OFF_REASON"
    elif env_gate_set; then
        why="an environment gate is set"
    fi
    if command -v testament >/dev/null 2>&1; then
        echo "${script}: running locally, not via testament: ${why}" >&2
    fi
}
