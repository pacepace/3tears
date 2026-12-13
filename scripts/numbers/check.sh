#!/usr/bin/env bash
set -euo pipefail

# Everything CI runs on the number service, so nobody pushes to find out.
#
#   scripts/numbers/check.sh            # every part, in this order
#   scripts/numbers/check.sh static     # one part: static, test, race, rig or image
#
# .github/workflows/numbers.yml runs exactly this: one job per part, side by side, each `check.sh <part>`. With no
# part this runs all five one after the other (about 9 minutes on a laptop: race and the rig take most of it).
#
#   static  the Go version is go.mod's `toolchain` and the Dockerfile's; gofmt -l lists nothing; go.mod and go.sum
#           are tidy and verified; go vet; bash -n and shellcheck on scripts/numbers/*.sh; the licence scan of every
#           compiled-in module (scripts/numbers/licences.sh: refuses copyleft and unlicensed); govulncheck
#   test    go test -count=1 ./...            (three copies on loopback inside the test process, about 90 s)
#   race    go test -race -count=1 ./...
#   rig     go run ./rig                      (the kill-everything rig's default: 20 rounds and the damaged restart)
#   image   docker buildx bake threetears-numbers, both platforms, no output: the image builds; nothing is pushed
#
# -count=1 because a restored Go cache (CI keeps one) would otherwise answer "ok (cached)" without running a test.
#
# The Go version: GOTOOLCHAIN is set to go.mod's `toolchain` line, so a newer local Go downloads and runs exactly
# that release, as CI's setup-go does (it reads the same line). That line is etcd 3.7.4's Go minor (its own go.mod
# says go 1.26.0, toolchain go1.26.11) at the newest patch.
#
# Needs: go, jq, curl and bash (the tests drive the operator scripts), shellcheck, and docker with buildx for
# `image`. govulncheck is run at a pinned version with `go run`, so it needs no install; it and the module
# downloads need the network. NUMBERS_VULNDB points govulncheck at another copy of the Go vulnerability database
# (a mirror, or file:///dir holding https://vuln.go.dev/vulndb.zip unpacked); CI leaves it unset.

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SERVICE="$REPO_ROOT/services/numbers"
# A release is used once it is two weeks old, as .github/dependabot.yml holds the action pins: v1.10.0
# (2026-11-17), not v1.11.0 (2026-12-10).
GOVULNCHECK="golang.org/x/vuln/cmd/govulncheck@v1.10.0"

die() {
    echo "check.sh: $*" >&2
    exit 1
}

need() {
    command -v "$1" >/dev/null || die "$1 is not installed. Fix: $2"
}

setup_go() {
    need go "install Go; services/numbers/go.mod's toolchain line names the release"
    need jq "install jq"
    cd "$SERVICE"
    local want
    want="$(GOTOOLCHAIN=local go mod edit -json | jq -r '.Toolchain // empty')"
    [ -n "$want" ] || die "services/numbers/go.mod has no toolchain line. Fix: go mod edit -toolchain=go1.26.<patch>"
    export GOTOOLCHAIN="$want"
    local have
    have="$(go env GOVERSION)"
    [ "$have" = "$want" ] || die "go runs $have, not go.mod's $want"
}

static() {
    setup_go
    echo "--- Go $(go env GOVERSION)"
    local docker_go
    docker_go="$(sed -n 's/^FROM .*golang:\([0-9][0-9.]*\)-.*/go\1/p' Dockerfile)"
    [ "$docker_go" = "$GOTOOLCHAIN" ] ||
        die "the Dockerfile builds with ${docker_go:-no golang image}, go.mod's toolchain is $GOTOOLCHAIN. Fix: move both together"

    echo "--- gofmt -l"
    local unformatted
    unformatted="$("$(go env GOROOT)/bin/gofmt" -l .)"
    [ -z "$unformatted" ] || die "not gofmt-formatted: $unformatted. Fix: gofmt -w on them"

    echo "--- go mod tidy -diff, go mod verify"
    go mod tidy -diff || die "go.mod or go.sum is not tidy. Fix: cd services/numbers && go mod tidy"
    go mod verify

    echo "--- go vet"
    go vet ./...

    echo "--- bash -n and shellcheck on scripts/numbers/*.sh"
    need shellcheck "install shellcheck (CI's runner has 0.11.0)"
    local f
    for f in "$REPO_ROOT"/scripts/numbers/*.sh; do
        bash -n "$f"
    done
    shellcheck --version | sed -n 's/^version: /shellcheck /p'
    # from the repo root: the scripts' `# shellcheck source=` lines name _lib.sh from there
    (cd "$REPO_ROOT" && shellcheck -x scripts/numbers/*.sh)

    echo "--- licences of every compiled-in module"
    "$REPO_ROOT/scripts/numbers/licences.sh"

    echo "--- govulncheck ($GOVULNCHECK, database ${NUMBERS_VULNDB:-https://vuln.go.dev})"
    go run "$GOVULNCHECK" -db "${NUMBERS_VULNDB:-https://vuln.go.dev}" ./...
}

unit() {
    setup_go
    echo "--- go test -count=1 ./..."
    go test -count=1 ./...
}

race() {
    setup_go
    echo "--- go test -race -count=1 ./..."
    go test -race -count=1 ./...
}

rig() {
    setup_go
    need curl "install curl"
    echo "--- go run ./rig"
    go run ./rig
}

image() {
    need docker "install Docker with buildx"
    docker buildx version >/dev/null 2>&1 || die "docker buildx is missing. Fix: install the buildx plugin"
    cd "$REPO_ROOT"
    echo "--- docker buildx bake threetears-numbers (linux/amd64 and linux/arm64, no output, nothing pushed)"
    docker buildx bake --file docker-bake.hcl threetears-numbers --set threetears-numbers.output=type=cacheonly
}

parts=("$@")
[ ${#parts[@]} -gt 0 ] || parts=(static test race rig image)
for part in "${parts[@]}"; do
    echo "=== numbers: $part"
    case "$part" in
        static) (static) ;;
        test) (unit) ;;
        race) (race) ;;
        rig) (rig) ;;
        image) (image) ;;
        *) die "no part '$part'. Parts: static, test, race, rig, image" ;;
    esac
done
echo "=== numbers: ${parts[*]} passed"
