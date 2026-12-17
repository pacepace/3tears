#!/usr/bin/env bash
set -euo pipefail

# Replace one damaged copy: take it out of the cluster, add it back under a new identity, and give it an empty data
# directory to fill from its peers.
#
#   scripts/numbers/replace-member.sh --copy <name> --url <a HEALTHY copy> [--data-dir <the damaged copy's dir>]
#                                     [--operator-token-ref REF] [--apply]
#
# Stop the damaged copy first. --data-dir is the damaged copy's data directory, given when the script runs where
# that disk is mounted; without it, do the same by hand on that host: move the directory aside and create it
# empty with a file named numbers-replacing in it. Then start the copy with -cluster-state existing. Common
# options: _lib.sh.

# shellcheck source=scripts/numbers/_lib.sh
source "$(dirname "$0")/_lib.sh"
parse_common "$@"
need_service
COPY="" DIR=""
set -- ${ARGS+"${ARGS[@]}"}
while [ $# -gt 0 ]; do
    case "$1" in
        --copy) COPY="${2:?}"; shift 2 ;;
        --data-dir) DIR="${2:?}"; shift 2 ;;
        *) die "unknown option $1" ;;
    esac
done
[ -n "$COPY" ] || die "give --copy <name of the damaged copy>"

status="$(call GET /admin/status)"
[ "$(jq -r .copy <<<"$status")" != "$COPY" ] || die "--url points at $COPY itself; point it at a healthy copy"
peer="$(jq -r --arg c "$COPY" '.members[] | select(.name == $c) | .peerURLs[0]' <<<"$status")"
[ -n "$peer" ] || die "no member named $COPY: $(jq -c .members <<<"$status")"
ASIDE="${DIR:+$DIR.damaged-$(date -u +%Y%m%dT%H%M%SZ)}"
echo "Members: $(jq -c '[.members[] | {name, peerURLs}]' <<<"$status")"
echo "Alarms:  $(jq -c .alarms <<<"$status")"
echo "Will change: remove member $COPY and add it back at $peer under a new identity."
if [ -n "$DIR" ]; then
    echo "Will change: move $DIR aside to $ASIDE (kept, never deleted) and create $DIR empty with the replace marker."
fi
echo "Then:        start copy $COPY with -cluster-state existing. It copies the store from its peers."
echo "Check:       /admin/status lists $COPY again by name; alarms.sh --clear compares every copy and clears CORRUPT."
echo "Way back:    the old identity cannot come back once removed. To undo, run this again; the old data stays at"
echo "             ${ASIDE:-wherever you moved it} for inspection."
if [ "$APPLY" -eq 1 ]; then
    # etcd refuses a membership change until every member has been connected for 5 s; the door is safe to repeat.
    for attempt in $(seq 1 20); do
        if out="$(call POST /admin/replace_member "{\"name\":\"$COPY\",\"peer_url\":\"$peer\"}")"; then
            break
        fi
        [ "$attempt" -lt 20 ] || die "the cluster did not accept the change after 20 tries"
        sleep 1
    done
    jq -c '[.members[] | {name, peerURLs}]' <<<"$out"
    if [ -n "$DIR" ]; then
        if [ -e "$DIR" ]; then
            mv "$DIR" "$ASIDE"
        fi
        mkdir -p "$DIR"
        : >"$DIR/numbers-replacing"
    fi
    echo "Done: $COPY is a new member at $peer. Start it with -cluster-state existing, then run alarms.sh --clear."
fi
dry_run_footer
