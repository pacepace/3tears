#!/usr/bin/env bash
# CI's suites on the testament pool: ci.yml's `route`, `unit (testament pool)` and `loop_timing (testament pool)`
# jobs, release.yml's `unit` job, yugabyte-on-merge.yml and yugabyte-nightly.yml.
#
#   ./scripts/ci-unit-pool.sh route              choose the route: the pool if it answers a probe, else the GitHub shards
#   ./scripts/ci-unit-pool.sh run                run the unit suite (`default`), then the `release` suite, on the
#                                                pool; say whether they passed, failed, or were lost
#   ./scripts/ci-unit-pool.sh run loop_timing    the same for the loop_timing suite, each batch alone on a quiet runner
#   ./scripts/ci-unit-pool.sh run integration_yugabyte          the integration suite on YugabyteDB
#   ./scripts/ci-unit-pool.sh run integration_yugabyte_timing   its speed tests, each batch alone on a quiet runner
#
# The same tests `./scripts/ci-unit-tests.sh` runs on GitHub's runners: .testament.toml's unit suite
# (`default`) selects packages/ and tests/ with -m "not integration and not loop_timing and not docker
# and not secrets and not long_simulation and not release_tags", and the pool spreads them over its runners, so GitHub's
# job only waits. The loop_timing tests run apart, in the manifest's `loop_timing` suite (THE LOOP_TIMING RUN, below),
# and the release_tags tests in its `release` suite (THE RELEASE RUN, below).
# docs/testing.md, "CI on the testament pool", lists every difference.
#
# THE ROUTE (`route`, writes pool=true|false and why=<text> to $GITHUB_OUTPUT). The shards run,
# and the pool does not, when any of these holds, checked in this order:
#   - the repo variable TESTAMENT_CI is "off": the shards on purpose, with the secret left in place;
#   - no TESTAMENT_KEY reached the run (a fork's pull request gets no secrets);
#   - the event is neither a push nor a pull request from a branch of this repo (ci.yml already
#     withholds the key then; this is the second check, over GitHub's own fork policy);
#   - no TESTAMENT_COORDINATOR variable;
#   - the client cannot be had: TESTAMENT_CONSOLE is not https (the key is never sent to it), the
#     download fails or fails its integrity check, or uv cannot install it;
#   - `testament run --probe` says no run is possible (coordinator_unreachable, no_runner, ...), or
#     gives no answer within TESTAMENT_PROBE_TIMEOUT seconds (60): a pool that takes the connection
#     and never answers would otherwise hold `route` to its job timeout, and `check` would fail
#     instead of falling back.
# The probe needs the client, so `route` installs it: the probe is the one check that a runner is
# connected and can take this project, which reaching the port would not say. A fallback is never
# silent: the reason goes to $GITHUB_OUTPUT, the step summary and an annotation.
#
# THE RUN (`run`, writes outcome=passed|failed|unreachable and why=<text> to $GITHUB_OUTPUT):
#   testament run --suite default --fresh --no-cache --no-fallback --json=summary -- -m "not loop_timing"
# --suite default: the manifest's unit suite. testament applies a selection's options to one suite
#   only, and a bare run runs every suite the manifest declares, so naming it keeps this the unit
#   suite (and this -m its option) whatever other suites the manifest gains.
# --fresh: every batch in a container started cold from the project's image, so nothing an earlier
#   run left in a warm container reaches the required check (testament's advice for a merge or
#   release gate). It does not turn the cache off, so:
# --no-cache: every test runs; none is served from an earlier run's result on the same tree.
# --no-fallback: never testament's own local fallback, which would run the whole suite in one
#   session on this one runner (ci-unit-tests.sh's header: that OOMs its workers, and takes ~2 h).
#   ci.yml falls back to the GitHub shards instead, as below.
# -m "not loop_timing": the event loop's wall-clock tests stay off the pool. The manifest's own
#   expression already leaves them out; this says so again where CI depends on it, and testament
#   narrows, never replaces (the client sends -m "(<the suite's expression>) and (not
#   loop_timing)"). On a shared runner they run beside other batches,
#   and a bound on the code becomes a bound on the machine (#1140; run 43087460269: two of them
#   22 ms late). ci.yml's `loop_timing (testament pool)` job runs them beside this one, in their own
#   suite (`run loop_timing`, below); when the pool is lost here the shards run them, and `check` reads
#   the shards' verdict, not that job's.
# The outcome, from testament's exit code and its envelope (classify, below):
#   passed       exit 0
#   failed       exit 1 (a test failed), any failed or errored test in the report whatever the
#                exit, exit 5 (nothing collected), or exit 2 with any other error code
#                (forbidden, revoked, upgrade_required, ...): CI is red
#   unreachable  exit 2 with error.code coordinator_unreachable, connection_lost, batches_lost or
#                no_runner, and no test failed: the pool is down or was lost, not the code. Or the
#                client could not be had (the console's download or uv's install failed), so
#                nothing ran. ci.yml then runs the GitHub shards, and their verdict is the check's.
# A retryable ending (error.retryable: coordinator_unreachable, connection_lost, batches_lost) runs
# once more before it counts. `run` exits 0 for passed and unreachable (the shards decide then; an
# annotation says so) and 1 for failed.
#
# THE RELEASE RUN (part of `run`, after the unit suite's verdict, passed or failed):
#   testament run --suite release --fresh --no-cache --no-fallback --json=summary
# The manifest's `release` suite: the tests marked `release_tags`, which read this checkout's release tags. It is the
# one suite the manifest ships tags to (a tag set joins its suite's cache key, so the unit suite ships none and
# deselects the mark), and `run`'s one outcome is both suites': failed when either failed, unreachable when the unit
# suite passed and the release suite gave no verdict (the shards then run every test, these among them), passed when
# both passed. Its envelope and report are release-envelope.json and release.xml. Not after a unit run that ended
# `unreachable`, when the shards run both.
#
# THE LOOP_TIMING RUN (`run loop_timing`, the same outputs, exit codes and classification):
#   testament run --suite loop_timing --fresh --no-cache --no-fallback --json=summary
# The manifest's `loop_timing` suite: packages/ and tests/ with -m "loop_timing and not integration
# and not docker and not secrets and not release_tags", the tests `ci-unit-tests.sh --loop-timing` runs serially on a
# GitHub runner, less `docker` and `secrets` (the default suite leaves those out too). The suite is
# `exclusive`: each batch alone on a quiet runner that offers it, so a wall-clock bound measures the
# code, and the loop-stall guard holds it to exactly 0.25 s (no host factor). No quiet runner within
# the coordinator's wait ends it `runners_loaded` (exit 75, verdict unavailable, retryable): no
# verdict, which classifies as `unreachable` like any other. ci.yml then runs the tests serially on
# its own shared runner (`ci-unit-tests.sh --loop-timing`) as the fallback, and that run's result is
# the job's. Why not that runner every time: on GitHub's shared 2-4 core runner one absolute bound
# cannot be met (2026-11-30: test_copy_follower_stage_speed.py's wire-speed test took 12.95 s there
# against its 12.23 s bound, 8.0 s on the pool's runner).
#
# THE YUGABYTEDB RUNS (`run integration_yugabyte`, `run integration_yugabyte_timing`; the same outputs and
# classification):
#   testament run --suite <suite> --fresh --no-cache --no-fallback --json=summary
# The manifest's integration suite and its speed tests again on YugabyteDB, the boundary's suites:
# yugabyte-on-merge.yml on a merge into develop or main, and yugabyte-nightly.yml over develop and evals/main. No
# selection: the suites' own expressions over their default_selection (packages/ and tests/) are what
# test-integration.sh's paths select, since every plain integration test lies under one of those paths
# (tests/enforcement/test_integration_suite_selection.py). No --changed-since either: the boundary runs every area of
# the suites, where the per-merge gate (scripts/test-integration.sh) runs only those a change reaches. The timing
# suite is `exclusive`, so no quiet runner ends it
# `runners_loaded` (no verdict), as for loop_timing. Every run is the suites' whole cost (tens of thousands of
# test-seconds): the manifest declares them uncacheable, their services being outside the tree. So the nightly does
# not run a commit both suites already gave a verdict (yugabyte-nightly.yml). One difference from the unit and
# loop_timing runs:
# - `unreachable` exits 1, not 0: GitHub's runners have no YugabyteDB, so nothing falls back, and a job that took no
#   verdict is red (not measured), never a pass.
#
# Environment:
#   TESTAMENT_KEY          a client key: the owner mints it in the testament console (People, your
#                          own page, "+ New client key", named ci-3tears) and stores it as the
#                          repo's Actions secret
#   TESTAMENT_COORDINATOR  the pool's wire address (the repo's Actions variable of that name)
#   TESTAMENT_CONSOLE      the console's https URL, where the client is downloaded from
#   TESTAMENT_BRANCH       `run`: the branch the run is for (a pull request checks out a merge commit)
#   TESTAMENT_CI           `route`: "off" sends CI to the shards
#   TESTAMENT_PROBE_TIMEOUT  `route`: seconds the probe may take before it counts as no answer (default 60)
#   EVENT_NAME HEAD_REPO REPO   `route`: the event, the pull request's head repo, and this repo
#   OUT                    `run`: where the envelope and JUnit report go (default: a new temporary directory);
#                          the default suite's are envelope.json and unit.xml, every other suite's
#                          <suite>-envelope.json and <suite>.xml (release-envelope.json, loop_timing.xml, ...)
#
# THE CLIENT. testament is private and not on PyPI. The console serves its current release's wheel
# at /api/v1/cli/wheel to any client key, the same build its runners run, and names its sha256 in
# an X-Testament-Wheel-SHA256 header of the same response. Checking the file against that header
# is an integrity check of the download (a truncated or corrupted body is refused); it is not
# provenance, since one HTTPS response carries both. The trust is HTTPS to the console, which is
# why a non-https TESTAMENT_CONSOLE is refused before the key is sent.
set -uo pipefail

mode="${1:-}"
suite="${2:-default}"
case "$mode:$#:$suite" in
    route:1:default | run:1:default | run:2:default | run:2:loop_timing) ;;
    run:2:integration_yugabyte | run:2:integration_yugabyte_timing) ;;
    *)
        echo "usage: $0 route | run [default|loop_timing|integration_yugabyte|integration_yugabyte_timing]" >&2
        exit 2
        ;;
esac

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT" || exit 2

# one line for $GITHUB_OUTPUT: newlines and carriage returns become spaces
oneline() { printf '%s' "$*" | tr '\r\n' '  '; }

output() { printf '%s=%s\n' "$1" "$(oneline "$2")" >>"${GITHUB_OUTPUT:-/dev/null}"; }

# an annotation on the run's page: level (notice|warning|error) and message, titled for the suite
annotate_title="unit route"
[ "$suite" = default ] || annotate_title="${suite} route"
annotate() {
    local message
    message="$(oneline "${*:2}")"
    message="${message//%/%25}"
    echo "::$1 title=${annotate_title}::${message}"
}

summary() {
    if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
        printf '%s\n' "$@" >>"$GITHUB_STEP_SUMMARY"
    else
        printf '%s\n' "$@"
    fi
}

# --- the client: the pool's own build, its download checked against the sha256 the response names.
# Sets `why`, and `level` (error for a refusal, warning otherwise), when it returns 1.
wheels=""
trap '[ -n "$wheels" ] && rm -rf "$wheels"' EXIT
install_client() {
    local console status headers wheel want got
    console="${TESTAMENT_CONSOLE%/}"
    case "$console" in
        https://*) ;;
        *)
            why="TESTAMENT_CONSOLE is not an https URL ('${console}'): the key is not sent to it"
            level=error
            return 1
            ;;
    esac
    wheels="$(mktemp -d)"
    # the key goes to curl on stdin (-K -), never in its argv
    status=$(printf 'header = "Authorization: Bearer %s"\n' "$TESTAMENT_KEY" |
        curl -sS --max-time 300 -K - -D "$wheels/headers" -o "$wheels/wheel.bin" -w '%{http_code}' \
            "$console/api/v1/cli/wheel") || status="unreachable"
    if [ "$status" != 200 ]; then
        why="the testament console did not hand over its client (HTTP ${status}): is the console up, TESTAMENT_KEY a current client key, and TESTAMENT_CONSOLE the console?"
        level=warning
        return 1
    fi
    headers="$(tr -d '\r' <"$wheels/headers")"
    wheel="$(printf '%s\n' "$headers" | sed -En 's/^[Cc]ontent-[Dd]isposition:.*filename="?([^";/]+)"?.*/\1/p' | tail -n 1)"
    want="$(printf '%s\n' "$headers" | sed -En 's/^[Xx]-[Tt]estament-[Ww]heel-[Ss][Hh][Aa]256: *([0-9a-f]+).*/\1/p' | tail -n 1)"
    # sha256sum on Linux (the runners); macOS keeps it in /sbin, off a plain PATH, and has shasum in /usr/bin
    if command -v sha256sum >/dev/null 2>&1; then
        got="$(sha256sum "$wheels/wheel.bin" | cut -d' ' -f1)"
    else
        got="$(shasum -a 256 "$wheels/wheel.bin" | cut -d' ' -f1)"
    fi
    case "$wheel" in
        testament-*.whl) ;;
        *)
            why="the console's download named no testament wheel ('${wheel}'): not installing it"
            level=error
            return 1
            ;;
    esac
    if [ -z "$want" ] || [ "$got" != "$want" ]; then
        why="the downloaded client's sha256 is ${got}, not the '${want}' its response names: not installing it"
        level=error
        return 1
    fi
    mv "$wheels/wheel.bin" "$wheels/$wheel"
    if ! uv tool install --force --python 3.14 "$wheels/$wheel" </dev/null; then
        why="uv could not install ${wheel}"
        level=warning
        return 1
    fi
    PATH="$(uv tool dir --bin):$PATH"
    export PATH
    echo "installed ${wheel}"
}

# A push, or a pull request whose head is a branch of this repo.
same_repo() {
    case "${EVENT_NAME:-}" in
        push) return 0 ;;
        pull_request) [ -n "${HEAD_REPO:-}" ] && [ "${HEAD_REPO:-}" = "${REPO:-}" ] ;;
        *) return 1 ;;
    esac
}

# what a refusal envelope on stdin said: "<error.code>: <error.message>"
said() {
    python3 -c 'import json, sys
try:
    error = json.load(sys.stdin).get("error") or {}
except (ValueError, AttributeError):
    error = {}
print(str(error.get("code") or "no answer") + ": " + str(error.get("message") or ""))'
}

# --- route: the pool, or the shards and why
route() {
    local pool=false probe code probe_timeout="${TESTAMENT_PROBE_TIMEOUT:-60}"
    level=notice
    export TESTAMENT_KEY="${TESTAMENT_KEY:-}" TESTAMENT_COORDINATOR="${TESTAMENT_COORDINATOR:-}"
    if [ "$(printf '%s' "${TESTAMENT_CI:-}" | tr '[:upper:]' '[:lower:]')" = off ]; then
        why="the repo variable TESTAMENT_CI is off"
    elif [ -z "$TESTAMENT_KEY" ]; then
        why="no TESTAMENT_KEY secret reached this run (a fork's pull request gets none)"
    elif ! same_repo; then
        why="a ${EVENT_NAME:-unknown} event from ${HEAD_REPO:-another repository}, not a push or a pull request from a branch of ${REPO:-this repo}"
    elif [ -z "$TESTAMENT_COORDINATOR" ]; then
        why="no TESTAMENT_COORDINATOR variable names the pool"
        level=warning
    elif ! install_client; then
        why="pool unavailable at probe: ${why}"
    else
        code=0
        # to a file, not a command substitution, so the wait ends when `timeout` does; 124 is its
        # exit after stopping the probe, 137 after killing one that ignored the stop
        timeout -k 10 "$probe_timeout" testament run --probe --json >"$wheels/probe.json" || code=$?
        probe="$(cat "$wheels/probe.json")"
        if [ "$code" = 0 ]; then
            pool=true
            why="the pool answered the probe"
        elif [ "$code" = 124 ] || [ "$code" = 137 ]; then
            why="pool unavailable at probe: no answer within ${probe_timeout}s (exit ${code})"
            level=warning
        else
            why="pool unavailable at probe: $(printf '%s' "$probe" | said) (exit ${code})"
            level=warning
        fi
    fi
    output pool "$pool"
    output why "$why"
    if [ "$pool" = true ]; then
        echo "unit route: the testament pool (${why})"
        summary "### unit route: the testament pool" "" "$(oneline "$why")"
    else
        annotate "$level" "${why}: running the GitHub shards"
        summary "### unit route: the GitHub shards" "" "$(oneline "$why")"
    fi
}

# --- classify one pool run: prints "<passed|failed|unreachable> <retry yes|no> <why>"
classify() {
    python3 - "$1" "$2" <<'PY'
import json
import sys

# testament's endings that say the pool is down or was lost, not the code: the coordinator could
# not be reached or dropped the run, every runner holding a batch was lost, or no runner can take it
POOL_DOWN = {"coordinator_unreachable", "connection_lost", "batches_lost", "no_runner"}

code = int(sys.argv[1])
try:
    with open(sys.argv[2]) as f:
        envelope = json.load(f)
except (OSError, ValueError):
    envelope = None
if not isinstance(envelope, dict):
    envelope = None
error = (envelope or {}).get("error") or {}
counts = ((envelope or {}).get("report") or {}).get("counts") or {}
bad = int(counts.get("failed") or 0) + int(counts.get("error") or 0)
retry = "yes" if error.get("retryable") is True else "no"
said = f"{error.get('code')}: {error.get('message') or ''}".strip()

if envelope is None:
    print("failed", "no", f"exit {code} with no result envelope")
elif bad:
    print("failed", "no", f"{bad} test(s) failed or errored (exit {code})")
elif code == 0 and envelope.get("exit_code") == 0:
    print("passed", "no", f"counts {counts}")
elif code in (2, 75) and (error.get("code") in POOL_DOWN or envelope.get("verdict") == "unavailable"):
    # testament before 0.46 exits 2 for these; from 0.46 a run the pool could not serve exits 75 and its
    # envelope says verdict "unavailable" (store_full among them), while every other stop keeps exit 2
    print("unreachable", retry, said)
elif code == 5:
    print("failed", "no", "the pool collected no tests (exit 5)")
else:
    print("failed", "no", f"exit {code}: {said}" if error else f"exit {code}")
PY
}

# --- one suite's run on the pool, retried once after a retryable ending: sets outcome and why, and reports the run
pool_run() {
    local name="$1" envelope junit heading verdict code attempt retry
    local options=(--fresh --no-cache --no-fallback --json=summary)
    case "$name" in
        default)
            envelope="$OUT/envelope.json"
            junit="$OUT/unit.xml"
            heading="### unit + enforcement (testament pool)"
            ;;
        *)
            envelope="$OUT/${name}-envelope.json"
            junit="$OUT/${name}.xml"
            heading="### ${name} (testament pool)"
            ;;
    esac
    case "$name" in
        loop_timing) heading="### loop_timing (testament pool, each batch alone on a quiet runner)" ;;
        release) heading="### release-tag readers (testament pool, the one suite that ships tags)" ;;
        integration_yugabyte) heading="### integration_yugabyte (testament pool, on YugabyteDB)" ;;
        integration_yugabyte_timing)
            heading="### integration_yugabyte_timing (testament pool, on YugabyteDB, each batch alone on a quiet runner)"
            ;;
    esac
    for attempt in 1 2; do
        code=0
        if [ "$name" = default ]; then
            testament run --suite default ${options+"${options[@]}"} \
                --junit-xml "$junit" -- -m "not loop_timing" >"$envelope" || code=$?
        else
            # no selection: the suite's own expression and default_selection
            testament run --suite "$name" ${options+"${options[@]}"} \
                --junit-xml "$junit" >"$envelope" || code=$?
        fi
        verdict="$(classify "$code" "$envelope")"
        outcome="${verdict%% *}"
        verdict="${verdict#* }"
        retry="${verdict%% *}"
        why="${verdict#* }"
        if [ "$retry" = yes ] && [ "$attempt" = 1 ]; then
            annotate warning "the pool run ended retryable (${why}); running it once more"
            continue
        fi
        break
    done
    report "$envelope" "$heading"
}

# --- run: the suite on the pool
run() {
    : "${TESTAMENT_KEY:?set TESTAMENT_KEY, the CI client key (docs/testing.md, CI on the testament pool)}"
    : "${TESTAMENT_COORDINATOR:?set TESTAMENT_COORDINATOR, the wire address of the pool (the repo variable)}"
    : "${TESTAMENT_CONSOLE:?set TESTAMENT_CONSOLE, the https URL of the testament console}"
    export TESTAMENT_KEY TESTAMENT_COORDINATOR
    OUT="${OUT:-$(mktemp -d)}"
    mkdir -p "$OUT"

    local title unit_outcome unit_why
    case "$suite" in
        default) title="unit (testament pool)" ;;
        *) title="${suite} (testament pool)" ;;
    esac
    if ! install_client; then
        outcome=unreachable
        why="the client could not be had: ${why}"
    else
        pool_run "$suite"
        # the unit verdict covers the release suite too (THE RELEASE RUN, above), after a unit verdict passed or
        # failed, so one failure does not hide the other; after `unreachable` the shards run both
        if [ "$suite" = default ] && [ "$outcome" != unreachable ]; then
            unit_outcome="$outcome"
            unit_why="$why"
            pool_run release
            case "$unit_outcome:$outcome" in
                passed:passed) why="$unit_why" ;;
                passed:*) why="the release suite: ${why}" ;;
                failed:failed) why="${unit_why}; and the release suite: ${why}" ;;
                failed:unreachable)
                    outcome=failed
                    why="${unit_why}; and the release suite gave no verdict: ${why}"
                    ;;
                failed:*)
                    outcome=failed
                    why="$unit_why"
                    ;;
            esac
        fi
    fi
    output outcome "$outcome"
    output why "$why"
    case "$outcome:$suite" in
        passed:*)
            summary "" "**Passed on the pool.**"
            exit 0
            ;;
        unreachable:integration_yugabyte*)
            annotate error "the pool gave no verdict on the ${suite} suite (${why}): GitHub's runners have no YugabyteDB to fall back to, so it is not measured, never a pass; re-run when the pool answers"
            summary "" "**No verdict from the pool** (${why}): GitHub's runners have no YugabyteDB to fall back to, so this suite is not measured, and the job is red rather than a pass. Re-run when the pool answers."
            exit 1
            ;;
        unreachable:loop_timing)
            annotate warning "the pool gave no verdict on the loop_timing suite (${why}): running them serially on this shared GitHub runner instead, as the fallback"
            summary "" "**No verdict from the pool** (${why}): the loop_timing tests run serially on this shared GitHub runner instead, as the fallback, and that run's result is the job's."
            exit 0
            ;;
        unreachable:*)
            annotate warning "pool unreachable during the run (${why}): running the GitHub shards"
            summary "" "**Pool unreachable during the run** (${why}): the GitHub shards run instead, and their verdict is the check's."
            exit 0
            ;;
        *)
            echo "::error title=${title}::$(oneline "$why")"
            summary "" "**Failed on the pool:** $(oneline "$why")"
            exit 1
            ;;
    esac
}

# --- what happened, on the run's page: counts, error, and each failing or flaky test
report() {
    python3 - "$1" "$2" <<'PY'
import json, os, sys

lines = [sys.argv[2], ""]
try:
    d = json.load(open(sys.argv[1]))
except (OSError, ValueError) as e:
    d = None
    lines.append(f"No result envelope: {e}")
if d is not None:
    r = d.get("report") or {}
    lines.append(f"exit {d.get('exit_code')}; counts {r.get('counts')}")
    if d.get("fallback"):
        lines.append(f"**Ran on GitHub's runner, not the pool:** {d['fallback'].get('reason')}")
    if d.get("error"):
        lines.append(f"**Error** `{d['error'].get('code')}`: {d['error'].get('message')}")
    if r.get("missing"):
        lines.append(f"**Never reported ({len(r['missing'])}):** " + ", ".join(r["missing"][:20]))
    bad = [i for i in r.get("items", []) if i.get("outcome") in ("failed", "error")]
    for i in bad[:50]:
        text = (i.get("message") or "").strip().splitlines() or [""]
        said = [t[1:].strip() for t in text if t.startswith("E ")]
        last = (said[0] if said else text[-1])[:300]
        lines.append(f"- `{i['id']}` {i['outcome']} on {i.get('runner')}: {last}")
        title = i["id"].replace("%", "%25").replace(":", "%3A").replace(",", "%2C")
        print(f"::error title={title}::{last.replace('%', '%25')}")
    # a test that failed, then passed on its retry: the run is a pass, and each one is named with its first failure,
    # so whoever opened the pull request learns of a race it brought
    for i in (r.get("flaky") or [])[:50]:
        text = (i.get("message") or "").strip().splitlines() or [""]
        said = [t[1:].strip() for t in text if t.startswith("E ")]
        last = (said[0] if said else text[-1])[:300]
        lines.append(f"- `{i['id']}` {i.get('first_outcome')} on {i.get('runner')}, then passed on its retry: {last}")
        title = i["id"].replace("%", "%25").replace(":", "%3A").replace(",", "%2C")
        print(f"::warning title={title}::failed, then passed on its retry: {last.replace('%', '%25')}")
summary = os.environ.get("GITHUB_STEP_SUMMARY")
if summary:
    with open(summary, "a") as f:
        f.write("\n".join(lines) + "\n")
else:
    print("\n".join(lines))
PY
}

"$mode"
