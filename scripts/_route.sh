# Sourced by test.sh, test-integration.sh and check-all.sh; not run directly.
#
# Where a suite runs: on the testament pool, or on this machine. test.sh and test-integration.sh route by these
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
