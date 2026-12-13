#!/usr/bin/env bash
set -euo pipefail

# List the cluster's alarms, or clear them.
#
#   scripts/numbers/alarms.sh [--clear] [--wait 120] [--url URL] [--operator-token-ref REF] [--apply]
#
# CORRUPT stops every write and read cluster-wide (late, not wrong): replace the damaged copy with
# replace-member.sh first. Clearing compares this copy's data with every peer and refuses unless all are equal;
# --wait is how many seconds to keep trying while a replaced copy catches up. NOSPACE means the store is full:
# prune.sh first. Common options: _lib.sh.

# shellcheck source=scripts/numbers/_lib.sh
source "$(dirname "$0")/_lib.sh"
parse_common "$@"
need_service
CLEAR=0 WAIT=120
set -- ${ARGS+"${ARGS[@]}"}
while [ $# -gt 0 ]; do
    case "$1" in
        --clear) CLEAR=1; shift ;;
        --wait) WAIT="${2:?}"; shift 2 ;;
        *) die "unknown option $1" ;;
    esac
done

status="$(call GET /admin/status)"
echo "Copy $(jq -r .copy <<<"$status"): alarms $(jq -c .alarms <<<"$status"); serving: $(jq -r .serving <<<"$status") $(jq -r .why_not <<<"$status")"
if [ "$CLEAR" -eq 0 ]; then
    exit 0
fi
if [ "$(jq '.alarms | length' <<<"$status")" -eq 0 ]; then
    echo "Nothing to clear."
    exit 0
fi
echo "Will change: disarm every alarm above, once every copy's data compares equal."
echo "Check:       the alarm list is empty and appends are answered again."
echo "Way back:    none needed: etcd's periodic check raises CORRUPT again if any copy still differs."
if [ "$APPLY" -eq 1 ]; then
    deadline=$((SECONDS + WAIT))
    until out="$(call POST /admin/clear_alarms '{}')"; do
        [ "$SECONDS" -lt "$deadline" ] || die "the copies did not compare equal within $WAIT s"
        sleep 2
    done
    echo "$out"
    [ "$(call GET /admin/status | jq '.alarms | length')" -eq 0 ] || die "check failed: alarms remain"
    echo "Done: alarms cleared."
fi
dry_run_footer
