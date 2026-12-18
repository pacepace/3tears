#!/usr/bin/env bash
set -euo pipefail

# After a release is published: confirm it exists, then open the PR that merges `main` back into `develop`.
#
# Usage:
#   scripts/release-followup.sh vX.Y.Z                 the releaser, from their own checkout, after the tag's run
#   scripts/release-followup.sh vX.Y.Z --dry-run       the same checks; prints the gh call it would make, makes none
#   scripts/release-followup.sh vX.Y.Z --verify-only   release.yml's `release-followup` job: the checks, then the
#                                                      next command, on the job summary and as a notice
#
# The checks, each a failure that names what is missing:
#   1. the tag is on the remote (`git ls-remote --tags origin`);
#   2. its GitHub Release exists and carries at least one asset (release.yml's `github-release` made it);
#   3. whether a PR from `main` into `develop` is open already.
# Then, with no flag: open that PR (`gh pr create --base develop --head main`), or, when one is open, comment the tag
# on it. It never merges: the PR is merged by a person, with a merge commit, at once (docs/releasing.md).
#
# Why the releaser opens it and the workflow does not: a PR opened with the workflow's GITHUB_TOKEN runs no CI, so
# its required `check` would never report, and there is no other token (owner ruling 2026-12-18, "the back-merge PR
# without a release token"). Opened from the releaser's checkout, the PR is theirs and its CI runs.

usage() {
    echo "usage: scripts/release-followup.sh vX.Y.Z [--dry-run | --verify-only]" >&2
    exit 2
}

TAG="${1:-}"
MODE="${2:-open}"
[ $# -le 2 ] || usage
[[ "$TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || usage
case "$MODE" in
    open | --dry-run | --verify-only) ;;
    *) usage ;;
esac

fail() {
    if [ -n "${GITHUB_ACTIONS:-}" ]; then
        echo "::error::$1"
    fi
    echo "error: $1" >&2
    exit 1
}

if [ -z "$(git ls-remote --tags origin "refs/tags/${TAG}")" ]; then
    fail "${TAG} is not a tag on the remote (git ls-remote --tags origin): push it from main first (docs/releasing.md)."
fi
echo "${TAG} is on the remote."

if ! assets="$(gh release view "$TAG" --json assets --jq '.assets | length')"; then
    fail "${TAG} has no GitHub Release: release.yml's github-release job makes it on the tag push; see that run's github-release job."
fi
if [ "${assets:-0}" -lt 1 ]; then
    fail "${TAG}'s GitHub Release carries no asset: see the tag run's github-release job, which uploads dist/."
fi
echo "${TAG}'s GitHub Release exists, with ${assets} assets."

open_pr="$(gh pr list --base develop --head main --state open --json number --jq '.[0].number // empty')"

NEXT="scripts/release-followup.sh ${TAG}"
if [ "$MODE" = "--verify-only" ]; then
    if [ -n "$open_pr" ]; then
        what="PR #${open_pr} already merges main into develop: run \`${NEXT}\` from your checkout to note ${TAG} on it, and merge it at once."
    else
        what="Next: run \`${NEXT}\` from your own checkout. It opens the PR from main into develop under your account, so its CI runs; merge it at once."
    fi
    echo "::notice::${what}"
    if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
        printf '### %s is released\n\n%s\n' "$TAG" "$what" >> "$GITHUB_STEP_SUMMARY"
    fi
    exit 0
fi

title="Merge main (${TAG}) into develop"
body="Merges main back into develop after ${TAG}, so the release's records (packages/evals/MIGRATIONS.toml, CHANGELOG.md) and anything that landed on main alone reach every branch before the checks that read them go red.

Merge it at once, with a merge commit (docs/releasing.md)."
note="${TAG} is released; this PR carries it into develop."

if [ -n "$open_pr" ]; then
    call=(gh pr comment "$open_pr" --body "$note")
else
    call=(gh pr create --base develop --head main --title "$title" --body "$body")
fi

if [ "$MODE" = "--dry-run" ]; then
    printf 'would run:'
    printf ' %q' "${call[@]}"
    echo
    exit 0
fi
"${call[@]}"
