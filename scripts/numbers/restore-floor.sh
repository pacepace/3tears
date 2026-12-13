#!/usr/bin/env bash
set -euo pipefail

# After a restore: set every log's floor above the highest number seen anywhere else, then let appends in.
#
#   scripts/numbers/restore-floor.sh --floor <log>=<highest seen> [--floor ...] [--margin 1000]
#                                    [--url URL] [--operator-token-ref REF] [--apply]
#
# A restored cluster refuses every append (floor_not_set) until this runs. For each log give the highest number
# seen outside the service: the larger of L3's applied number for that log and the highest N in the volume's file
# names for it. Every log that has ever been written must be named; a log left out could hand out a number twice.
# Each floor is set to the highest seen plus the margin. Common options: _lib.sh.

# shellcheck source=scripts/numbers/_lib.sh
source "$(dirname "$0")/_lib.sh"
parse_common "$@"
need_service
MARGIN=1000
FLOORS=()
set -- ${ARGS+"${ARGS[@]}"}
while [ $# -gt 0 ]; do
    case "$1" in
        --floor) FLOORS+=("${2:?}"); shift 2 ;;
        --margin) MARGIN="${2:?}"; shift 2 ;;
        *) die "unknown option $1" ;;
    esac
done
[ "${#FLOORS[@]}" -gt 0 ] || die "give one --floor <log>=<highest seen> per log"
[[ "$MARGIN" =~ ^[0-9]+$ ]] || die "--margin must be a whole number"

status="$(call GET /admin/status)"
echo "Copy $(jq -r .copy <<<"$status"): floor needed: $(jq -r .floor_needed <<<"$status")."
for f in "${FLOORS[@]}"; do
    log="${f%%=*}" seen="${f#*=}"
    [[ "$seen" =~ ^[0-9]+$ ]] && [ "$log" != "$f" ] || die "--floor $f is not <log>=<number>"
    head="$(call POST /admin/set_floor "{\"log\":\"$log\",\"at_least\":0}" | jq -r .head)"
    echo "Will change: log $log head $head -> at least $((seen + MARGIN)) (highest seen $seen + margin $MARGIN)."
done
echo "Will change: then let appends in on every copy (floor_done)."
echo "Check:       each log's head is at least its floor; /admin/status says floor_needed false; /readyz answers 200."
echo "Way back:    none needed: a floor only skips numbers. Until floor_done runs, nothing is appended."
if [ "$APPLY" -eq 1 ]; then
    for f in "${FLOORS[@]}"; do
        log="${f%%=*}" seen="${f#*=}"
        out="$(call POST /admin/set_floor "{\"log\":\"$log\",\"at_least\":$((seen + MARGIN))}")"
        [ "$(jq -r .head <<<"$out")" -ge $((seen + MARGIN)) ] || die "check failed for log $log: $out"
        echo "Set: $out"
    done
    call POST /admin/floor_done '{}'
    [ "$(call GET /admin/status | jq -r .floor_needed)" = "false" ] || die "check failed: floor_needed is still true"
    echo "Done: floors set and appends open."
fi
dry_run_footer
