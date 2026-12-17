#!/usr/bin/env bash
set -euo pipefail

# Make one copy's data directory from a snapshot (all three disks lost, or all three damaged). Offline: run it on
# the copy's own host with the copy stopped, once per copy, with the same snapshot and bump for all three.
#
#   scripts/numbers/restore.sh --snapshot <file> --data-dir <dir> --name <copy> --peer-advertise https://host:port
#                              --initial-cluster name=https://host:port,... [--bump 1000000000]
#                              [--numbers-bin numbers] [--apply]
#
# The restore bumps every revision and marks it compacted, so no writer's pass from before can match again. When
# the copies start, every append is refused until restore-floor.sh sets every log's floor. No service call is made.

# shellcheck source=scripts/numbers/_lib.sh
source "$(dirname "$0")/_lib.sh"
parse_common "$@"
SNAP="" DIR="" NAME="" PEER="" CLUSTER="" BUMP=1000000000 BIN="numbers"
set -- ${ARGS+"${ARGS[@]}"}
while [ $# -gt 0 ]; do
    case "$1" in
        --snapshot) SNAP="${2:?}"; shift 2 ;;
        --data-dir) DIR="${2:?}"; shift 2 ;;
        --name) NAME="${2:?}"; shift 2 ;;
        --peer-advertise) PEER="${2:?}"; shift 2 ;;
        --initial-cluster) CLUSTER="${2:?}"; shift 2 ;;
        --bump) BUMP="${2:?}"; shift 2 ;;
        --numbers-bin) BIN="${2:?}"; shift 2 ;;
        *) die "unknown option $1" ;;
    esac
done
[ -n "$SNAP" ] && [ -n "$DIR" ] && [ -n "$NAME" ] && [ -n "$PEER" ] && [ -n "$CLUSTER" ] ||
    die "give --snapshot, --data-dir, --name, --peer-advertise and --initial-cluster"
[ -r "$SNAP" ] || die "cannot read the snapshot $SNAP"
command -v "$BIN" >/dev/null || die "the service binary $BIN is not found. Fix: give --numbers-bin <path to numbers>"
"$BIN" snapshot-status -snapshot "$SNAP" >/dev/null || die "the snapshot $SNAP does not read back; pick another"
ASIDE="$DIR.before-restore-$(date -u +%Y%m%dT%H%M%SZ)"

echo "Snapshot $SNAP: $("$BIN" snapshot-status -snapshot "$SNAP")"
if [ -e "$DIR" ]; then
    echo "Will change: move $DIR aside to $ASIDE (kept, never deleted)."
fi
echo "Will change: create $DIR for copy $NAME from the snapshot, revisions bumped by $BUMP and marked compacted."
echo "Check:       $DIR/member exists and $DIR/numbers-restored holds the restore id. Start all three copies:"
echo "             /readyz says appends wait for restore-floor.sh. Then run restore-floor.sh."
if [ -e "$DIR" ]; then
    echo "Way back:    with the copy stopped, move $DIR away and move $ASIDE back to $DIR."
else
    echo "Way back:    with the copy stopped, move $DIR away."
fi
if [ "$APPLY" -eq 1 ]; then
    if [ -e "$DIR" ]; then
        mv "$DIR" "$ASIDE"
    fi
    "$BIN" restore -snapshot "$SNAP" -data-dir "$DIR" -name "$NAME" -peer-advertise "$PEER" \
        -initial-cluster "$CLUSTER" -bump "$BUMP"
    [ -d "$DIR/member" ] && [ -s "$DIR/numbers-restored" ] || die "check failed: $DIR is not a restored data directory"
    echo "Done: $DIR restored. Start the copy; once all three are up, run restore-floor.sh."
fi
dry_run_footer
