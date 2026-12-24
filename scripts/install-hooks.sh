#!/usr/bin/env bash
set -euo pipefail

# Install this repository's git hook: a commit-msg hook that refuses a message crediting an agent
# (CLAUDE.md, "No agent attribution"), by running ./scripts/check-attribution.sh --message on it -- the
# same check CI's `check` job runs over a pull request's commits, applied before the commit exists
# instead of after it is pushed.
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
# replaced: it is moved to <hook>.chained and the installed hook runs it first, then the check -- so
# the check judges the message the other hook leaves (one that strips trailers strips them before
# the check reads it), and a refusal from either stops the commit. If a different <hook>.chained is
# already there, nothing is moved and the install fails, naming both.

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

refuse_conflict commit-msg
keep_foreign commit-msg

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

# This script once installed a pre-push hook too, whose check is gone. Take that one away, and put back
# the hook it had moved aside.
if [ -e "$HOOKS_DIR/pre-push" ] && ! is_foreign pre-push; then
    if [ -e "$HOOKS_DIR/pre-push.chained" ]; then
        mv -f "$HOOKS_DIR/pre-push.chained" "$HOOKS_DIR/pre-push"
        echo "==> this script's old pre-push hook is gone; the one it had kept is back: $HOOKS_DIR/pre-push"
    else
        # moved, not deleted: someone may have added a line of their own to it
        mv -f "$HOOKS_DIR/pre-push" "$HOOKS_DIR/pre-push.removed"
        echo "==> this script's old pre-push hook no longer runs; it is kept at $HOOKS_DIR/pre-push.removed"
    fi
fi
