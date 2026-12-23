#!/usr/bin/env bash
set -euo pipefail

# Install this repository's git hooks:
#
# - a commit-msg hook that refuses a message crediting an agent (CLAUDE.md, "No agent attribution"),
#   by running ./scripts/check-attribution.sh --message on it -- the same check CI's `check` job runs
#   over a pull request's commits, applied before the commit exists instead of after it is pushed.
# - a pre-push hook that refuses a tag on a commit whose statistics certificate is not of the files
#   its claims are counted over there, by running that commit's scripts/check-stats-certificate.py on it -- the check the release
#   workflow makes, applied to every tag, since one that publishes nothing starts no workflow. A tag
#   under archive/ keeps old work and is not checked.
#
# Usage:
#   ./scripts/install-hooks.sh
#
# Idempotent: running it again rewrites the same hook. It installs into the hooks directory git
# itself uses (`git rev-parse --git-path hooks`: honours core.hooksPath, and is the common
# directory's hooks for every worktree of the clone), and the hook runs the check script of the
# checkout the commit is made in, so each worktree checks with its own copy; a checkout that has no
# check script (a branch cut before it existed) commits unchecked, with a line on stderr saying so.
#
# A hook already there that this script did not write (a git template's, a tool's) is kept, not
# replaced: it is moved to <hook>.chained and the installed hook runs it first, then the check -- so,
# for a message, the check judges the message the other hook leaves (one that strips trailers
# strips them before the check reads it), and a refusal from either stops the commit or the push. If a
# different <hook>.chained is already there, nothing is moved and the install fails, naming both.

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

# the line that marks a hook as this script's own, so a re-run may replace it and nothing else
MARKER="# installed by scripts/install-hooks.sh"

HOOKS_DIR="$(git rev-parse --path-format=absolute --git-path hooks)"
mkdir -p "$HOOKS_DIR"

# is_foreign <hook>: a hook is there that this script did not write
is_foreign() {
    [ -e "$HOOKS_DIR/$1" ] && ! grep -qF "$MARKER" "$HOOKS_DIR/$1"
}

# refuse_conflict <hook>: a foreign hook whose place aside is taken by a different one stops the install
refuse_conflict() {
    local hook="$HOOKS_DIR/$1" chained="$HOOKS_DIR/$1.chained"
    if is_foreign "$1" && [ -e "$chained" ] && ! cmp -s "$hook" "$chained"; then
        echo "error: $hook was not installed by this script, and $chained already holds a different hook;" >&2
        echo "       refusing to move either. merge them by hand, then run this again." >&2
        exit 1
    fi
}

# keep_foreign <hook>: move a hook this script did not write aside, to <hook>.chained
keep_foreign() {
    if is_foreign "$1"; then
        mv -f "$HOOKS_DIR/$1" "$HOOKS_DIR/$1.chained"
        echo "==> kept the existing $1 hook; it now runs first, as $HOOKS_DIR/$1.chained"
    fi
}

# install <hook>: put stdin in place as the hook
install() {
    local tmp
    tmp="$(mktemp "$HOOKS_DIR/$1.XXXXXX")"
    cat > "$tmp"
    chmod +x "$tmp"
    mv -f "$tmp" "$HOOKS_DIR/$1"
    echo "==> $1 hook installed: $HOOKS_DIR/$1"
}

# both hooks are checked before either is moved, so a refusal leaves every hook where it was
refuse_conflict commit-msg
refuse_conflict pre-push
keep_foreign commit-msg
keep_foreign pre-push

install commit-msg <<HOOK_BODY
#!/bin/sh
$MARKER
# a commit-msg hook that was here first runs first, on the same message file
chained="\$(dirname "\$0")/commit-msg.chained"
if [ -x "\$chained" ]; then
    "\$chained" "\$@" || exit \$?
fi
# refuse a commit message that credits an agent (CLAUDE.md, "No agent attribution")
check="\$(git rev-parse --show-toplevel)/scripts/check-attribution.sh"
if [ ! -f "\$check" ]; then
    # this hook serves every worktree of the clone; one on a branch cut before the check existed has
    # nothing to run, and must still be able to commit
    echo "commit-msg: no scripts/check-attribution.sh in this checkout; attribution not checked" >&2
    exit 0
fi
exec "\$check" --message "\$1"
HOOK_BODY

install pre-push <<HOOK_BODY
#!/bin/sh
$MARKER
pushed="\$(cat)"
# a pre-push hook that was here first runs first, on the same refs
chained="\$(dirname "\$0")/pre-push.chained"
if [ -x "\$chained" ]; then
    printf '%s\n' "\$pushed" | "\$chained" "\$@" || exit \$?
fi
# refuse a tag on a commit whose certified statistics are not of the files it counts them over (docs/testing.md)
check=scripts/check-stats-certificate.py
refused=0
while read -r _local_ref local_sha remote_ref _remote_sha; do
    case "\$remote_ref" in
        refs/tags/archive/*) continue ;;
        refs/tags/*) ;;
        *) continue ;;
    esac
    # a deleted tag has no commit: its hash is all zeros
    case "\$local_sha" in *[!0]*) ;; *) continue ;; esac
    commit="\$(git rev-parse --verify --quiet "\$local_sha^{commit}")" || {
        echo "pre-push: \$remote_ref names no commit; its statistics certificate is not checked" >&2
        continue
    }
    if ! git cat-file -e "\$commit:\$check" 2>/dev/null; then
        echo "pre-push: \$remote_ref's commit has no \$check; its statistics certificate is not checked" >&2
        continue
    fi
    # the tagged commit's own script, whichever branch this worktree has checked out
    script="\$(git show "\$commit:\$check")" && [ -n "\$script" ] &&
        printf '%s\n' "\$script" | python3 - "\$commit" >&2 || refused=1
done <<PUSHED
\$pushed
PUSHED
exit "\$refused"
HOOK_BODY
