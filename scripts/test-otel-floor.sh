#!/usr/bin/env bash
set -euo pipefail

CALLED_FROM="$PWD"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"
# where the run goes (send_suite): one definition with test.sh's
. "$REPO_ROOT/scripts/_route.sh"

# Run threetears.observe's OpenTelemetry tests against the OpenTelemetry FLOOR that
# 3tears-observe declares, not the version uv.lock happens to pin.
#
# Why this exists: the workspace suite only ever runs against the locked OpenTelemetry, which is
# always recent, so a declared floor can fall behind the code without anything going red. It did:
# `_otel_internals` imports `LogRecordExporter` from `opentelemetry.sdk._logs.export`, which first
# shipped in opentelemetry-sdk 1.39.0, while the `otel` extra still said `>=1.28`. A consumer that
# pinned 1.36 (survey) resolved cleanly and then failed at import, in thirteen of its own tests.
#
# How: read the `otel` extra of packages/observe/pyproject.toml, turn every `>=X` floor into
# `==X`, and run the OpenTelemetry-touching observe tests in an isolated environment holding
# exactly those versions plus observe itself, installed editable. The floors are read from the pyproject, never
# restated here, so raising a floor is what moves this check.
#
# The repo-root conftest is kept out on purpose (`-c` points pytest at observe's own pyproject,
# which makes packages/observe the rootdir): it pulls in threetears.core and langchain, which
# observe does not depend on, and installing them would let their own OpenTelemetry pins move the
# versions under test.
#
# Where: on the testament pool, as the manifest's `otel_floor` suite, wherever test.sh would go there; here off the pool
# route (no testament, CI, TESTAMENT=off with a TESTAMENT_OFF_REASON, or an environment gate). The suite's command is this
# script's `pytest` form below, so the pinned environment and pytest's settings in it are one definition.
#
# Usage: ./scripts/test-otel-floor.sh [extra pytest options...]
#        ./scripts/test-otel-floor.sh pytest <pytest args...>   # pytest at the floor, here, with exactly these arguments:
#                                                               # what .testament.toml's [suites.otel_floor] runs

if [ "${1:-}" != "pytest" ]; then
    send_suite otel_floor "$@"
fi

OBSERVE_DIR="packages/observe"

# an assignment, so a requirement the reader refuses stops the script (set -e) rather than go unpinned
floors="$(uv run --no-project --python 3.14 python - "$OBSERVE_DIR/pyproject.toml" <<'PY'
import re
import sys
import tomllib

with open(sys.argv[1], "rb") as handle:
    extra = tomllib.load(handle)["project"]["optional-dependencies"]["otel"]
for requirement in extra:
    match = re.fullmatch(r"([A-Za-z0-9_.-]+)>=([0-9][0-9A-Za-z.]*)(,<[0-9A-Za-z.]+)?", requirement)
    if match is None:
        sys.exit(f"cannot read a >= floor from {requirement!r} in the otel extra; declare one")
    print(f"{match.group(1)}=={match.group(2)}")
PY
)"
FLOOR_PINS=()
while IFS= read -r pin; do
    [ -z "$pin" ] || FLOOR_PINS+=("--with" "$pin")
done <<<"$floors"

if [ "${#FLOOR_PINS[@]}" -eq 0 ]; then
    echo "the otel extra of $OBSERVE_DIR/pyproject.toml declares nothing; refusing to report a pass" >&2
    exit 1
fi

# to stderr: on the pool, stdout is pytest's alone
echo "observe OpenTelemetry floor under test: ${FLOOR_PINS+${FLOOR_PINS[*]}}" >&2

# pytest in the pinned environment, with packages/observe's pyproject as its config, which makes that its rootdir.
# Editable, so the tests import this checkout's source: uv keeps a directory's built wheel until its pyproject.toml's
# timestamp or its src directory's own entry changes, never for an edit inside src, and a pool runner moves one
# workspace from commit to commit over one uv cache, so a built observe can be an earlier commit's.
at_floor() {
    exec uv run --isolated --no-project --python 3.14 \
        --with-editable "$REPO_ROOT/$OBSERVE_DIR" \
        ${FLOOR_PINS+"${FLOOR_PINS[@]}"} \
        --with "pytest>=8.0" \
        --with "pytest-asyncio>=0.23" \
        --with "pytest-timeout>=2.3" \
        pytest \
            -c "$REPO_ROOT/$OBSERVE_DIR/pyproject.toml" \
            --import-mode=importlib \
            -o asyncio_mode=auto \
            -o asyncio_default_fixture_loop_scope=function \
            -p no:cacheprovider \
            "$@"
}

if [ "${1:-}" = "pytest" ]; then
    shift
    # the arguments' paths are relative to where this was called: a suite's cwd, on the pool
    cd "$CALLED_FROM"
    at_floor "$@"
fi
# the pool's suite lists the same files (tests/enforcement/test_otel_floor.py holds it to them)
at_floor \
    "$OBSERVE_DIR/tests/test_otel_internals.py" \
    "$OBSERVE_DIR/tests/test_setup.py" \
    "$OBSERVE_DIR/tests/test_http_trace_export.py" \
    "$OBSERVE_DIR/tests/test_tracing.py" \
    "$OBSERVE_DIR/tests/test_smoke.py" \
    "$@"
