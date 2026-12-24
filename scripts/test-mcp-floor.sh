#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"
# where the run goes (send_suite): one definition with test.sh's
. "$REPO_ROOT/scripts/_route.sh"

# Run the tests of every package that uses the MCP SDK against the FLOORS they declare, not the
# versions uv.lock happens to pin.
#
# Why this exists: the workspace suite only ever runs against the locked mcp and fastmcp, which are
# always recent, so code that uses a name a later release added passes every other check and breaks
# at import or at runtime for a consumer that resolves the floor. scripts/test-otel-floor.sh exists
# because exactly that happened to observe's OpenTelemetry floor.
#
# What: 3tears-mcp (`mcp>=X,<Y`), 3tears-models' claude-cli extra (the same mcp floor;
# tests/enforcement/test_mcp_floor.py keeps the two equal) and 3tears-evals' fastmcp extra
# (`fastmcp>=F,<G`, `fastmcp-slim>=F,<G`). The floors are read from the pyprojects, never restated
# here, so raising a floor is what moves this check.
#
# How: overlay exactly those versions on the locked environment and run the mcp and models unit
# tests and the evals tests that touch an MCP SDK. Overlaying (rather than an isolated environment,
# as the OpenTelemetry floor does) keeps the root conftest and the family packages the tests need.
# Before the run it checks the overlay took, or it would report a pass on the locked versions.
#
# Where: on the testament pool, as the manifest's `mcp_floor` suite, wherever test.sh would go there; here off the pool
# route (no testament, CI, TESTAMENT=off with a TESTAMENT_OFF_REASON, or an environment gate). The suite's command is this
# script's `pytest` form below, so the overlay is one definition, checked on every runner before it runs a test.
#
# Usage: ./scripts/test-mcp-floor.sh [extra pytest options...]
#        ./scripts/test-mcp-floor.sh pytest <pytest args...>   # pytest at the floors, here, with exactly these arguments:
#                                                              # what .testament.toml's [suites.mcp_floor] runs

if [ "${1:-}" != "pytest" ]; then
    send_suite mcp_floor "$@"
fi

read -r MCP_FLOOR FASTMCP_FLOOR FASTMCP_SLIM_FLOOR < <(uv run --no-project --python 3.14 python - <<'PY'
import re
import sys
import tomllib


def floor(requirements, name, where):
    found = [
        match.group(1)
        for requirement in requirements
        if (match := re.fullmatch(rf"{re.escape(name)}>=([0-9][0-9A-Za-z.]*),<[0-9A-Za-z.]+", requirement.strip()))
    ]
    if len(found) != 1:
        sys.exit(f"expected one `{name}>=X,<Y` requirement in {where}, found {len(found)}; declare one")
    return found[0]


with open("packages/mcp/pyproject.toml", "rb") as handle:
    mcp = floor(tomllib.load(handle)["project"]["dependencies"], "mcp", "packages/mcp dependencies")
with open("packages/evals/pyproject.toml", "rb") as handle:
    extra = tomllib.load(handle)["project"]["optional-dependencies"]["fastmcp"]
where = "packages/evals optional-dependencies.fastmcp"
print(mcp, floor(extra, "fastmcp", where), floor(extra, "fastmcp-slim", where))
PY
)

if [ -z "${FASTMCP_SLIM_FLOOR:-}" ]; then
    echo "could not read the MCP floors from the pyprojects; refusing to report a pass" >&2
    exit 1
fi

OVERLAY=(--with "mcp==${MCP_FLOOR}" --with "fastmcp==${FASTMCP_FLOOR}" --with "fastmcp-slim==${FASTMCP_SLIM_FLOOR}")

# to stderr: on the pool, stdout is pytest's alone
echo "MCP floors under test: mcp==${MCP_FLOOR} fastmcp==${FASTMCP_FLOOR} fastmcp-slim==${FASTMCP_SLIM_FLOOR}" >&2

uv run --frozen ${OVERLAY+"${OVERLAY[@]}"} python - "$MCP_FLOOR" "$FASTMCP_FLOOR" "$FASTMCP_SLIM_FLOOR" <<'PY'
import sys
from importlib.metadata import version

from packaging.version import Version

for name, floor in zip(("mcp", "fastmcp", "fastmcp-slim"), sys.argv[1:], strict=True):
    installed = version(name)
    if Version(installed) != Version(floor):
        sys.exit(f"the overlay resolved {name} {installed}, not the floor {floor}; refusing to report a pass")
PY

if [ "${1:-}" = "pytest" ]; then
    exec uv run --frozen ${OVERLAY+"${OVERLAY[@]}"} "$@"
fi

# the evals tests that touch an MCP SDK; the rest of evals never imports one. The pool's suite lists the same files
# (tests/enforcement/test_mcp_floor.py holds it to this rule).
EVALS_MCP_TESTS=()
while IFS= read -r test_file; do
    EVALS_MCP_TESTS+=("$test_file")
done < <(grep -rlE 'fastmcp|mcp\.' packages/evals/tests --include='test_*.py' | sort)

exec uv run --frozen ${OVERLAY+"${OVERLAY[@]}"} \
    pytest packages/mcp packages/models ${EVALS_MCP_TESTS+"${EVALS_MCP_TESTS[@]}"} \
    -m "not integration" -n 4 --dist loadgroup "$@"
