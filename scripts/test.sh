#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"
# where the run goes (unit_route_off, env_gate_set, off_by_choice): one definition, which check-all.sh reads too
. "$REPO_ROOT/scripts/_route.sh"

# Run tests for a specific package or all packages
# Usage: ./scripts/test.sh [package] [test paths or node ids...] [extra pytest args...]
# Examples:
#   ./scripts/test.sh              # all packages
#   ./scripts/test.sh core         # just core
#   ./scripts/test.sh core -v      # core, verbose
#   ./scripts/test.sh agent/memory # one agent-family package; `agent` runs the whole family
#   ./scripts/test.sh -v           # all packages, verbose
#   ./scripts/test.sh evals packages/evals/tests/test_x.py       # that file only, not all of evals
#   ./scripts/test.sh evals packages/evals/tests/test_x.py::test_y -q   # one test
#   ./scripts/test.sh --not-area evals    # everything but evals, on the pool (areas: .testament.toml)
#   ./scripts/test.sh --suite integration packages/scheduled-jobs/tests/integration   # another suite, on the pool
#   ./scripts/test.sh --suite release     # the tests that read release tags (`release_tags`), on the pool
#   ./scripts/test.sh evals packages/evals/tests/test_x.py -x    # stop at the first failure (--maxfail, --lf, --ff too),
#                                         # on the pool as any other run
#
# Test paths (`.py` files, `file.py::name` node ids or directories, under packages/ or tests/) run
# instead of the package's whole tests/, on the pool or locally alike. A package name with only
# flags runs the whole package.
#
# Runs go to the testament pool where testament is installed (see below). To run locally anyway,
# say why: TESTAMENT=off TESTAMENT_OFF_REASON="debugging under pdb" ./scripts/test.sh core

PACKAGE=""
EXTRA_ARGS=()

# If first arg exists and is a valid package name (not a flag), use it as package
if [ $# -gt 0 ] && [[ "$1" != -* ]] && [ -d "packages/$1" ]; then
    PACKAGE="$1"
    shift
fi

EXTRA_ARGS=("$@")

# `--area NAME` and `--not-area NAME` (repeatable; see .testament.toml's [suites.default.areas]) are testament's,
# not pytest's: they go to `testament run` ahead of the pytest selection. So does `--changed-since REF`, which runs
# only the suite's areas the changes since REF reach (scripts/test-integration.sh sends it to the integration
# suites). Only the pool knows the areas, so a run that would go local refuses them below rather than running more
# than was asked.
# `--suite NAME` is testament's too: the manifest's suite the run goes to, in place of `default`
# (scripts/test-integration.sh passes `--suite integration`). A suite is a pool thing as well, so a
# run that would go local refuses any suite but `default`, whose local form is this script's own.
# AREA_CUT_ARGS is AREA_ARGS less any `--changed-since`: the options that cut the release suite's marked files (below).
AREA_ARGS=()
AREA_CUT_ARGS=()
PYTEST_ARGS=()
SUITE="default"
area_flag=""
suite_flag=""
for arg in ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"}; do
    if [ -n "$area_flag" ]; then
        AREA_ARGS+=("$area_flag" "$arg")
        [ "$area_flag" = "--changed-since" ] || AREA_CUT_ARGS+=("$area_flag" "$arg")
        area_flag=""
        continue
    fi
    if [ -n "$suite_flag" ]; then
        SUITE="$arg"
        suite_flag=""
        continue
    fi
    case "$arg" in
        --area | --not-area | --changed-since) area_flag="$arg" ;;
        --area=* | --not-area=*)
            AREA_ARGS+=("$arg")
            AREA_CUT_ARGS+=("$arg")
            ;;
        --changed-since=*) AREA_ARGS+=("$arg") ;;
        --suite) suite_flag=1 ;;
        --suite=*) SUITE="${arg#--suite=}" ;;
        *) PYTEST_ARGS+=("$arg") ;;
    esac
done
if [ "$area_flag" = "--changed-since" ]; then
    echo "test.sh: --changed-since needs a git ref (the branch to read the changes against)" >&2
    exit 2
elif [ -n "$area_flag" ]; then
    echo "test.sh: ${area_flag} needs an area name (see [suites.default.areas] in .testament.toml)" >&2
    exit 2
fi
if [ -n "$suite_flag" ] || [ -z "$SUITE" ]; then
    echo "test.sh: --suite needs a suite name (the [suites.<name>] tables in .testament.toml)" >&2
    exit 2
fi
EXTRA_ARGS=(${PYTEST_ARGS+"${PYTEST_ARGS[@]}"})

# the arguments that name tests. One counts only when all three hold, so an option's value is
# not mistaken for a test path and the run widened past the package's tests/ (`--log-file
# out.log`, `--cov packages/core/src`):
#   - it is not an option, nor the value of an option below written apart from it (`-c x`, not
#     `-c=x`). The list need not be complete: an unlisted option's value still has to pass both
#     rules after it, and a log, report or config file does not;
#   - it lies under packages/ or tests/ (relative to the repo root, `./` or absolute);
#   - it is a `.py` file, a `file.py::name` node id whose file exists, or a directory.
is_test_path() {
    local path="${1%%::*}"
    path="${path#"$REPO_ROOT"/}"
    path="${path#./}"
    case "$path" in
        packages/* | tests | tests/*) ;;
        *) return 1 ;;
    esac
    if [[ "$1" == *::* ]] || [[ "$path" == *.py ]]; then
        [[ "$path" == *.py ]] && [ -f "$path" ]
        return
    fi
    [ -d "$path" ]
}
# a test path's file, repo-relative: the part before any `::`, without a leading `./` or this repo's root
test_file_of() {
    local path="${1%%::*}"
    path="${path#"$REPO_ROOT"/}"
    printf '%s' "${path#./}"
}
# whether $1 is one of the lines of $2
listed_in() {
    local line
    while IFS= read -r line; do
        [ "$line" = "$1" ] && return 0
    done <<<"$2"
    return 1
}
# The run's one exit status from the status of each suite it ran. A test.sh run is one pytest session split across
# suites, so it answers as pytest answers a session (docs/testing.md, "test.sh's verdict over the suites it ran"): a
# failure (1, or any status but 0, 2, 5 and 75) wins, as the first such status; then no verdict (2 or 75) is 2; then
# every suite collecting nothing is 5, as pytest's "no tests collected"; else 0.
suite_verdict() {
    local status failed="" no_verdict="" collected=""
    for status in "$@"; do
        case "$status" in
            0) collected=1 ;;
            2 | 75) no_verdict=1 ;;
            5) ;;
            *) [ -n "$failed" ] || failed="$status" ;;
        esac
    done
    if [ -n "$failed" ]; then
        echo "$failed"
    elif [ -n "$no_verdict" ]; then
        echo 2
    elif [ -z "$collected" ]; then
        echo 5
    else
        echo 0
    fi
}
TEST_PATHS=()
takes_value=""
for arg in ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"}; do
    if [ -n "$takes_value" ]; then
        takes_value=""
        # `--cov -q`: --cov's value is optional, and an option is never one
        [[ "$arg" == -* ]] || continue
    fi
    case "$arg" in
        -k | -m | -p | -c | -o | -W | -n | --ignore | --ignore-glob | --deselect | --rootdir | --confcutdir | \
            --basetemp | --junit-xml | --junitxml | --junit-prefix | --override-ini | --maxfail | --dist | \
            --tb | --durations | --import-mode | --capture | --color | --timeout | --doctest-glob | \
            --log-level | --log-format | --log-date-format | --log-file | --log-file-level | \
            --log-file-format | --log-cli-level | --log-cli-format | --report-log | --html | --css | \
            --cov | --cov-config | --cov-report | --cov-fail-under)
            takes_value=1
            continue
            ;;
        -*) continue ;;
    esac
    if is_test_path "$arg"; then
        TEST_PATHS+=("$arg")
    fi
done

# a package's tests/; a directory of packages with none of its own (agent) runs all of it
TEST_PATH="packages/$PACKAGE/tests/"
if [ -n "$PACKAGE" ] && [ ! -d "packages/$PACKAGE/tests" ]; then
    TEST_PATH="packages/$PACKAGE/"
fi

# Where testament is installed (see .testament.toml), it runs the tests on its runners instead,
# outside CI and unless TESTAMENT=off. It distributes the tests itself, so no `-n 4`. The run names
# the manifest's unit suite, `--suite default`, so it stays that suite whatever other suites the
# manifest declares, and an `--area` resolves against it; a `--suite` given here names another
# instead (one suite per run, the last one given). The unit suite's command carries
# `-m "not integration and not loop_timing and not docker and not secrets and not long_simulation and not release_tags"`,
# so a run there skips those (the long_simulation shards are the statistics certification's, which only
# packages/evals/scripts/certify_stats.py runs, as the manifest's `simulation` suite; the `release_tags` ones run in
# the `release` suite after it, below). A `-m` given here narrows that expression (testament sends
# `-m "(<manifest's>) and (<yours>)"`).
#
# A run gated by an environment variable (THREETEARS_EVALS_RECORD, THREETEARS_LIVE_*, TAVILY_API_KEY) stays local,
# because it would reach runners that do not have it, so its tests would skip -- and a skip reads
# like a pass. TAVILY_API_KEY is the `secrets` test the pool deselects and no other script runs
# (packages/search/tests/test_embedded_smoke.py's live tier): `TAVILY_API_KEY=... ./scripts/test.sh
# search packages/search/tests/test_embedded_smoke.py` runs it here. The other credentials the
# `secrets` walker knows have their own scripts (`test-integration.sh --here` runs every `secrets`
# test, test-live-claude-cli.sh records the Claude CLI batch), and CLAUDE_CODE_OAUTH_TOKEN is often set
# for other reasons, which would send every run local.
local_only=""
if env_gate_set; then
    local_only="an environment gate is set"
fi
# why the run stays here (scripts/_route.sh: no testament, CI, TESTAMENT=off, an environment gate), or empty when it
# goes to the pool; check-all.sh reads the same answer
route_off="$(unit_route_off)"
# a local run's own -m replaces the whole-suite run's `-m "not integration"` (pytest keeps the last)
user_marks=""
for arg in ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"}; do
    case "$arg" in
        -m | -m*) user_marks=1 ;;
    esac
done

# Flags that keep a run on this machine: they need one local pytest process (`--sw`, `--nf`, which read its cache) or
# this terminal (`-s`, `--pdb`, `--trace`). The pool can't honour them: the manifest's `fallback = "pool-only"` refuses
# the first kind, and testament runs the second here whatever the manifest says. A run that names only test
# files (no package-wide or directory selection) runs locally with them; any wider run is refused,
# since that would load this machine with a whole package.
#
# The pool takes `-x`, `--maxfail`, `--lf`, `--ff` and `-n` itself (`testament run --help`): `-x` and `--maxfail N` stop a
# suite after its Nth failure, `--lf` and `--ff` read the failures this machine recorded for this worktree's last runs,
# suite by suite, and `-n` is left out of what it is sent, since it splits the tests across its runners. `--co` and
# `--setup-plan` run no test, and testament answers them here.
#
# A short-option bundle (`-vsx`, `-srx`) is read letter by letter up to the first option that takes
# a value (`-r`, `-k`, ...), whose value is the rest of the bundle: `-rs` reports skips, it is no -s.
# bundle_has <letter> <bundle>: whether the bundle holds that option.
bundle_has() {
    local rest="${2#-}" c
    while [ -n "$rest" ]; do
        c="${rest:0:1}"
        [ "$c" = "$1" ] && return 0
        case "$c" in
            v | q | l | x | s) ;;
            *) return 1 ;;
        esac
        rest="${rest:1}"
    done
    return 1
}
# the script that runs suite $1 on this machine, for the suites that have one; test.sh's own local run is the unit
# suite's, on the locked versions
suite_script() {
    case "$1" in
        integration) echo "test-integration.sh" ;;
        mcp_floor) echo "test-mcp-floor.sh" ;;
        otel_floor) echo "test-otel-floor.sh" ;;
        sidecar) echo "test-sidecar.sh" ;;
    esac
}
# the run's options as a suite after the first takes them, into SUITE_OPTIONS: a JUnit report path gets the
# suite's name, so that suite's report does not replace the one before it
SUITE_OPTIONS=()
options_for_suite() {
    local suite="$1" arg path_next=""
    shift
    SUITE_OPTIONS=()
    for arg in "$@"; do
        if [ -n "$path_next" ]; then
            path_next=""
            arg="${arg%.xml}.${suite}.xml"
        else
            case "$arg" in
                --junit-xml=* | --junitxml=*) arg="${arg%.xml}.${suite}.xml" ;;
                --junit-xml | --junitxml) path_next=1 ;;
            esac
        fi
        SUITE_OPTIONS+=("$arg")
    done
}
needs_local_process=""
# -x or --exitfirst: after a suite's failure the run sends no further suite, as pytest's one session would stop
stop_at_first=""
capture_value=""
for arg in ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"}; do
    if [ -n "$capture_value" ]; then
        capture_value=""
        [ "$arg" = "no" ] && needs_local_process="--capture no"
        continue
    fi
    case "$arg" in
        --sw | --stepwise | --sw-skip | --stepwise-skip | --nf | --new-first | -s | --capture=no | --pdb | --trace)
            needs_local_process="$arg"
            ;;
        --exitfirst) stop_at_first=1 ;;
        --capture) capture_value=1 ;;
        -[!-]*)
            bundle_has s "$arg" && needs_local_process="$arg"
            bundle_has x "$arg" && stop_at_first=1
            ;;
    esac
done
only_files=""
if [ ${#TEST_PATHS[@]} -gt 0 ]; then
    only_files=1
    for path in ${TEST_PATHS+"${TEST_PATHS[@]}"}; do
        [[ "${path%%::*}" == *.py ]] || only_files=""
    done
fi
#
# Anything else goes to the pool. TESTAMENT=off takes it local only with a stated reason
# (TESTAMENT_OFF_REASON), because an unexplained local run is usually a slow run that need not be:
# the usual cause was a single-file run that went to the pool as the whole package.
if off_by_choice; then
    if [ -z "${TESTAMENT_OFF_REASON:-}" ]; then
        echo "test.sh: TESTAMENT=off needs a reason: drop it to run on the pool (\`./scripts/test.sh <package> <test file>\` runs just that file there), or say why with TESTAMENT_OFF_REASON=\"...\"" >&2
        exit 2
    fi
    echo "test.sh: running locally, not via testament: ${TESTAMENT_OFF_REASON}" >&2
    if [ -n "$only_files" ] && [ -z "$needs_local_process" ]; then
        echo "test.sh: the pool runs named test files too, with -x, --maxfail, --lf and --ff: without TESTAMENT=off this machine is spared the run" >&2
    fi
fi
if command -v testament >/dev/null 2>&1 && [ -n "$local_only" ]; then
    echo "test.sh: running locally, not via testament: ${local_only}" >&2
fi
own_script="$(suite_script "$SUITE")"
if [ -z "$route_off" ] && [ -n "$needs_local_process" ]; then
    if [ "$SUITE" != "default" ]; then
        here=""
        if [ -n "$own_script" ]; then
            here=", or run it here on purpose with TESTAMENT=off TESTAMENT_OFF_REASON=\"...\" ./scripts/${own_script} ${needs_local_process}"
            # that script's own four workers would hold the terminal the flag asks for
            [ "$SUITE" != "mcp_floor" ] || here="${here} -n 0"
        fi
        echo "test.sh: --suite ${SUITE} runs on the testament pool, and ${needs_local_process} keeps this run local; drop the flag${here}" >&2
        exit 2
    fi
    if [ -z "$only_files" ]; then
        echo "test.sh: ${needs_local_process} needs one local pytest process or this terminal, so the pool can't take this run, and it is wider than named test files: name the files (\`./scripts/test.sh <package> <test file> ${needs_local_process}\`), drop the flag to run it on the pool, or run it here on purpose with TESTAMENT=off TESTAMENT_OFF_REASON=\"...\"" >&2
        exit 2
    fi
    if [ ${#AREA_ARGS[@]} -gt 0 ]; then
        echo "test.sh: --area and --not-area select on the testament pool (as --changed-since does), and ${needs_local_process} keeps this run local; name test files instead" >&2
        exit 2
    fi
    echo "test.sh: running locally, not via testament: ${needs_local_process} needs one local pytest process or this terminal, and the run names only test files" >&2
    exec uv run pytest ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"}
fi
if [ -z "$route_off" ]; then
    if [ "$SUITE" = "default" ]; then
        # what this run leaves out, and what runs it: the suite's `-m` drops these marks without a word, and a file whose
        # other tests pass reads green
        if [ ${#TEST_PATHS[@]} -gt 0 ]; then
            left_out="any test there marked integration, loop_timing, docker or secrets is left out: ./scripts/test-integration.sh <path> runs the integration ones, ./scripts/test.sh --suite loop_timing <path> the loop_timing ones, ./scripts/test-integration.sh --here the docker and secrets ones"
        elif [ -n "$PACKAGE" ]; then
            left_out="integration tests run with test-integration.sh; the package's loop_timing tests in their own suite after it"
        else
            left_out="integration tests run with test-integration.sh; loop_timing tests in CI, or with a package's own run"
        fi
        echo "test.sh: via testament, pool only (${left_out}; if the pool is down: docs/testing.md, \"When the pool is down\")" >&2
    else
        echo "test.sh: via testament, pool only, suite ${SUITE} (if the pool is down: docs/testing.md, \"When the pool is down\")" >&2
    fi
    # each suite the run reaches records "<suite>:<status>"; suite_verdict (above) answers once from the statuses
    RAN=()
    # asked before any suite is sent: a run of part of the tree reads its files' marks below, and refusing after a suite
    # passed would read as red. A whole run reads none
    if [ "$SUITE" = "default" ] && { [ -n "$PACKAGE" ] || [ ${#TEST_PATHS[@]} -gt 0 ] || [ ${#AREA_CUT_ARGS[@]} -gt 0 ]; } &&
        ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
        echo "test.sh: no python3 of 3.11 or later first on PATH, and scripts/integration_marks.py needs one to find the release suite's tests; put one there" >&2
        exit 2
    fi
    status=0
    if [ -n "$PACKAGE" ] && [ ${#TEST_PATHS[@]} -eq 0 ]; then
        testament run --suite "$SUITE" ${AREA_ARGS+"${AREA_ARGS[@]}"} -- "$TEST_PATH" ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"} ||
            status=$?
    else
        testament run --suite "$SUITE" ${AREA_ARGS+"${AREA_ARGS[@]}"} -- ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"} || status=$?
    fi
    unit_status=$status
    RAN+=("${SUITE}:${status}")
    # whether -x ends the run at a suite that ended $1: a failure, by suite_verdict's reading of a status
    ends_run() {
        [ -n "$stop_at_first" ] || return 1
        case "$1" in
            0 | 2 | 5 | 75) return 1 ;;
        esac
    }
    stopped=""
    ends_run "$status" && stopped=1
    if [ -z "$stopped" ] && [ "$SUITE" = "default" ] && [ -n "$PACKAGE" ] && [ ${#TEST_PATHS[@]} -eq 0 ]; then
        # a package's loop_timing tests run in their own suite (.testament.toml), alone on a quiet runner; a pool
        # with none quiet ends it 75, not measured
        status=0
        options_for_suite loop_timing ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"}
        testament run --suite loop_timing ${AREA_ARGS+"${AREA_ARGS[@]}"} -- "$TEST_PATH" ${SUITE_OPTIONS+"${SUITE_OPTIONS[@]}"} ||
            status=$?
        RAN+=("loop_timing:${status}")
        ends_run "$status" && stopped=1
    fi
    # The tests that read this checkout's release tags (`release_tags`) run in their own suite, the one suite the
    # manifest ships tags to (a tag set joins its suite's cache key); the unit suite deselects them. They run after it
    # wherever the run's selection holds one: a package's marked files, the named paths' marked files, or the suite's
    # own list on a whole run, each cut to the areas an --area or --not-area names (the suite has no areas of its
    # own: AREA_CUT_ARGS). A --changed-since does not cut them: testament runs a suite with no areas whole under one
    # (`testament run --help`), and the release suite takes the run's package or paths as it would without it. Not
    # after a unit run the pool gave no verdict.
    if [ -z "$stopped" ] && [ "$SUITE" = "default" ] && [ "$unit_status" -ne 2 ] && [ "$unit_status" -ne 75 ]; then
        release_paths=()
        release_options=()
        release_own_selection=""
        # assignments, so a mark reader that fails stops the script (set -e) rather than skip the suite
        if [ -n "$PACKAGE" ] && [ ${#TEST_PATHS[@]} -eq 0 ]; then
            marked_files="$(python3 -I scripts/integration_marks.py --release-tags "$TEST_PATH")"
        elif [ ${#TEST_PATHS[@]} -gt 0 ]; then
            named=()
            for path in ${TEST_PATHS+"${TEST_PATHS[@]}"}; do
                named+=("$(test_file_of "$path")")
            done
            marked_files="$(python3 -I scripts/integration_marks.py --release-tags ${named+"${named[@]}"})"
        elif [ ${#AREA_CUT_ARGS[@]} -gt 0 ]; then
            marked_files="$(python3 -I scripts/integration_marks.py --release-tags packages tests)"
        else
            # a whole run: the suite's own default_selection, every marked file
            marked_files=""
            release_own_selection=1
        fi
        if [ ${#AREA_CUT_ARGS[@]} -gt 0 ] && [ -n "$marked_files" ]; then
            area_files=()
            while IFS= read -r marked; do
                [ -n "$marked" ] && area_files+=("$marked")
            done <<<"$marked_files"
            marked_files="$(python3 -I scripts/integration_marks.py --in-areas ${AREA_CUT_ARGS+"${AREA_CUT_ARGS[@]}"} -- \
                ${area_files+"${area_files[@]}"})"
        fi
        # a marked file goes whole when a named file or directory reaches it, else as the node ids named into it, as
        # given; two named paths may reach one file (a directory and a node id into it), which goes once
        seen=""
        while IFS= read -r marked; do
            [ -n "$marked" ] || continue
            listed_in "$marked" "$seen" && continue
            seen="${seen}${marked}"$'\n'
            nodes=()
            whole=""
            for path in ${TEST_PATHS+"${TEST_PATHS[@]}"}; do
                file="$(test_file_of "$path")"
                if [[ "$path" == *::* ]] && [ "$file" = "$marked" ]; then
                    nodes+=("$path")
                elif [ "$file" = "$marked" ] || { [ -d "$file" ] && [[ "$marked" == "${file%/}"/* ]]; }; then
                    whole=1
                fi
            done
            if [ -n "$whole" ] || [ ${#nodes[@]} -eq 0 ]; then
                release_paths+=("$marked")
            else
                release_paths+=(${nodes+"${nodes[@]}"})
            fi
        done <<<"$marked_files"
        # the options, without the named paths
        for arg in ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"}; do
            listed_in "$arg" "$(printf '%s\n' ${TEST_PATHS+"${TEST_PATHS[@]}"})" || release_options+=("$arg")
        done
        if [ ${#release_paths[@]} -gt 0 ] || [ -n "$release_own_selection" ]; then
            status=0
            options_for_suite release ${release_options+"${release_options[@]}"}
            testament run --suite release -- ${release_paths+"${release_paths[@]}"} \
                ${SUITE_OPTIONS+"${SUITE_OPTIONS[@]}"} || status=$?
            RAN+=("release:${status}")
        fi
    fi
    statuses=()
    summary=""
    for entry in ${RAN+"${RAN[@]}"}; do
        statuses+=("${entry#*:}")
        summary="${summary:+${summary}, }${entry%%:*} suite exit ${entry#*:}"
    done
    [ ${#RAN[@]} -gt 1 ] && echo "test.sh: ${summary}" >&2
    [ -n "$stopped" ] && [ "$SUITE" = "default" ] &&
        echo "test.sh: -x stopped the run at a failure: any suite after it (a package's loop_timing tests, the release-tag tests) was not sent" >&2
    pool_status="$(suite_verdict ${statuses+"${statuses[@]}"})"
    # testament gave no verdict on the tests when the pool, the machine or the manifest stopped it.
    # From testament 0.46 a pool that couldn't serve the run (coordinator_unreachable, no_runner,
    # connection_lost, batches_lost, store_full) exits 75, and every other stop (env_build_failed,
    # machine_not_set_up, bad_manifest, a refusal) still exits 2; before 0.46 all of them exit 2.
    # This script keeps one answer for both, its own exit 2, which check-all.sh and the runbook read.
    # Say so last, where a long run's reader looks, since the banner above has scrolled away.
    for status in ${statuses+"${statuses[@]}"}; do
        if [ "$pool_status" -eq 2 ] && [ "$status" -eq 75 ]; then
            echo "test.sh: testament exit 75: the pool could not serve this run." >&2
            break
        fi
    done
    if [ "$pool_status" -eq 2 ]; then
        # the unit suite never reruns wide here; the integration suite may, one package at a time on a
        # machine with Docker, when the person agrees (CLAUDE.md, docs/testing.md "When the pool is down")
        rerun="no package or whole-suite rerun with TESTAMENT=off"
        if [ "$SUITE" = "integration" ]; then
            rerun="an integration package may run here through testcontainers, one at a time on a machine with Docker, only if the person agrees"
        elif [ -n "$own_script" ]; then
            rerun="its script, ./scripts/${own_script}, runs it here with TESTAMENT=off and a TESTAMENT_OFF_REASON, only if the person agrees"
        fi
        echo "test.sh: testament gave no verdict (exit 2). If the pool, this machine's key or its testament release stopped the run, docs/testing.md, \"When the pool is down\", says how to go on. An agent stops here and tells the person: ${rerun}." >&2
    fi
    exit "$pool_status"
fi

if [ ${#AREA_ARGS[@]} -gt 0 ]; then
    echo "test.sh: --area and --not-area select on the testament pool (as --changed-since does), and this run is local; name a package or test paths instead (\`--not-area evals\` is roughly \`--ignore=packages/evals\`)" >&2
    exit 2
fi
if [ "$SUITE" != "default" ]; then
    echo "test.sh: --suite ${SUITE} selects a suite on the testament pool, and this run is local${own_script:+; its local form is ./scripts/${own_script}}" >&2
    exit 2
fi

if [ ${#TEST_PATHS[@]} -gt 0 ]; then
    # the caller named its tests: run exactly those, serially, as a single-package run does
    uv run pytest ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"}
elif [ -n "$PACKAGE" ]; then
    if [ -n "$user_marks" ]; then
        uv run pytest "$TEST_PATH" ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"}
    else
        # less the statistics certification's shards, hours of them in evals, which only its own command counts
        uv run pytest "$TEST_PATH" -m "not long_simulation" ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"}
    fi
else
    # Mirror the CI workflow's invocation (`packages/ tests/` with
    # ``-m "not integration"``, less the statistics certification's ``long_simulation`` shards, as the pool's unit
    # suite leaves them out). The agent-namespace move
    # (agent-memory -> agent/memory, etc.) means hard-coded per-
    # package paths drift; pointing at ``packages/`` lets pytest's
    # rootdir + collection rules pick up every package's tests.
    #
    # four workers, one package per worker (the root conftest marks each test with its package's
    # xdist group). a single-package run above stays serial. pass `-n 0` to run serially, e.g.
    # under a debugger.
    if [ -n "$local_only" ] || [ -n "$user_marks" ]; then
        # the caller selects with -m or sets an environment gate: run exactly what was asked
        uv run pytest packages/ tests/ -m "not integration and not long_simulation" -n 4 --dist loadgroup ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"}
    else
        # the event loop's wall-clock tests run apart and serially, as scripts/ci-unit-tests.sh runs
        # them: beside four busy workers the kernel preempts the thread holding the interpreter lock,
        # and a bound on the code becomes a bound on the machine. a --junit-xml report path gets a
        # second file for the serial run, so the parallel run's report is not overwritten.
        options_for_suite loop_timing ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"}
        status=0
        uv run pytest packages/ tests/ -m "not integration and not loop_timing and not long_simulation" -n 4 --dist loadgroup \
            ${EXTRA_ARGS+"${EXTRA_ARGS[@]}"} || status=$?
        timing=0
        uv run pytest packages/ tests/ -m "loop_timing and not integration" -n 0 \
            ${SUITE_OPTIONS+"${SUITE_OPTIONS[@]}"} || timing=$?
        # 5 = nothing collected
        [ "$timing" -eq 5 ] && timing=0
        if [ "$status" -ne 0 ] || [ "$timing" -ne 0 ]; then
            echo "test.sh: parallel run exit ${status}, serial loop_timing run exit ${timing}" >&2
            exit 1
        fi
    fi
fi
