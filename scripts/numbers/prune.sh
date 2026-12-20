#!/usr/bin/env bash
set -euo pipefail

# Drop a log's entries at or below a number every reader has applied.
#
#   scripts/numbers/prune.sh --log <log> --through <N> [--url URL] [--operator-token-ref REF] [--apply]
#
# Only prune what L3's applied number and the volume's durable list both hold: a reader behind the pruned number
# catches up from the files, not from the service (reads answer `pruned_through`). Common options: _lib.sh.

# shellcheck source=scripts/numbers/_lib.sh
source "$(dirname "$0")/_lib.sh"
parse_common "$@"
need_service
LOG="" THROUGH=""
set -- ${ARGS+"${ARGS[@]}"}
while [ $# -gt 0 ]; do
    case "$1" in
        --log) LOG="${2:?}"; shift 2 ;;
        --through) THROUGH="${2:?}"; shift 2 ;;
        *) die "unknown option $1" ;;
    esac
done
[ -n "$LOG" ] && [[ "$THROUGH" =~ ^[1-9][0-9]*$ ]] || die "give --log <log> and --through <N> (N >= 1)"

now="$(call POST /admin/prune "{\"log\":\"$LOG\",\"through\":0}")"
head="$(jq -r .head <<<"$now")"
pruned="$(jq -r .pruned_through <<<"$now")"
echo "Log $LOG: head $head, pruned through $pruned."
if [ "$THROUGH" -le "$pruned" ]; then
    echo "Nothing to do: entries through $THROUGH are already pruned."
    exit 0
fi
[ "$THROUGH" -le "$head" ] || die "through $THROUGH is above the head $head; only applied entries can be pruned"
echo "Will change: delete entries $((pruned + 1)) to $THROUGH of log $LOG."
echo "Check:       the answer's pruned_through is $THROUGH; a read after 0 starts at $((THROUGH + 1)) or later."
echo "Way back:    none in the service. The entries' files stay on the volume; a reader behind $THROUGH catches up from there."
if [ "$APPLY" -eq 1 ]; then
    out="$(call POST /admin/prune "{\"log\":\"$LOG\",\"through\":$THROUGH}")"
    echo "$out"
    [ "$(jq -r .pruned_through <<<"$out")" = "$THROUGH" ] || die "check failed: pruned_through is not $THROUGH"
    echo "Done: log $LOG pruned through $THROUGH."
fi
dry_run_footer
