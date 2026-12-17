#!/usr/bin/env bash
set -euo pipefail

# Raise one log's head to at least a number, so the next append is numbered above it.
#
#   scripts/numbers/set-floor.sh --log <log> --at-least <F> [--url URL] [--operator-token-ref REF] [--apply]
#
# A head never goes back: a floor at or below the head changes nothing. After a restore use restore-floor.sh,
# which sets every log's floor and then lets appends in. Common options: _lib.sh.

# shellcheck source=scripts/numbers/_lib.sh
source "$(dirname "$0")/_lib.sh"
parse_common "$@"
need_service
LOG="" FLOOR=""
set -- ${ARGS+"${ARGS[@]}"}
while [ $# -gt 0 ]; do
    case "$1" in
        --log) LOG="${2:?}"; shift 2 ;;
        --at-least) FLOOR="${2:?}"; shift 2 ;;
        *) die "unknown option $1" ;;
    esac
done
[ -n "$LOG" ] && [[ "$FLOOR" =~ ^[1-9][0-9]*$ ]] || die "give --log <log> and --at-least <F> (F >= 1)"

head="$(call POST /admin/set_floor "{\"log\":\"$LOG\",\"at_least\":0}" | jq -r .head)"
echo "Log $LOG: head $head."
if [ "$FLOOR" -le "$head" ]; then
    echo "Nothing to do: the head is already at or above $FLOOR."
    exit 0
fi
echo "Will change: raise the head of log $LOG from $head to $FLOOR; the next append gets $((FLOOR + 1))."
echo "            Numbers $((head + 1)) to $FLOOR are never handed out. A writer holding the pass gets head_moved and re-reads."
echo "Check:       the answer's head is $FLOOR."
echo "Way back:    none: a head never goes back. A floor set too high only skips numbers."
if [ "$APPLY" -eq 1 ]; then
    out="$(call POST /admin/set_floor "{\"log\":\"$LOG\",\"at_least\":$FLOOR}")"
    echo "$out"
    [ "$(jq -r .head <<<"$out")" = "$FLOOR" ] || die "check failed: the head is not $FLOOR"
    echo "Done: log $LOG head is $FLOOR."
fi
dry_run_footer
