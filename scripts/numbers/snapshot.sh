#!/usr/bin/env bash
set -euo pipefail

# Save a snapshot of the whole store to a file and check it is whole.
#
#   scripts/numbers/snapshot.sh --out <file> [--numbers-bin numbers] [--url URL] [--operator-token-ref REF] [--apply]
#
# The snapshot is etcd's own format, with its checksum. The check reads it back with `numbers snapshot-status`
# (the service binary, offline). Common options: _lib.sh.

# shellcheck source=scripts/numbers/_lib.sh
source "$(dirname "$0")/_lib.sh"
parse_common "$@"
need_service
OUT="" BIN="numbers"
set -- ${ARGS+"${ARGS[@]}"}
while [ $# -gt 0 ]; do
    case "$1" in
        --out) OUT="${2:?}"; shift 2 ;;
        --numbers-bin) BIN="${2:?}"; shift 2 ;;
        *) die "unknown option $1" ;;
    esac
done
[ -n "$OUT" ] || die "give --out <file>"
[ ! -e "$OUT" ] || die "$OUT already exists; give a new file name"
command -v "$BIN" >/dev/null || die "the service binary $BIN is not found. Fix: give --numbers-bin <path to numbers>"

echo "Will change: write a snapshot of the store from $NUMBERS_URL to $OUT (through $OUT.partial)."
echo "Check:       '$BIN snapshot-status -snapshot $OUT' reads its revision, key count and hash."
echo "Way back:    delete $OUT. Nothing in the service changes."
if [ "$APPLY" -eq 1 ]; then
    tok="$(read_token)"
    code="$(printf 'header = "Authorization: Bearer %s"\n' "$tok" |
        curl -sS --config - --max-time 600 -o "$OUT.partial" -w '%{http_code}' "$NUMBERS_URL/admin/snapshot")" ||
        die "no answer from $NUMBERS_URL"
    [ "$code" = 200 ] || { cat "$OUT.partial" >&2; rm -f "$OUT.partial"; die "snapshot answered $code"; }
    "$BIN" snapshot-status -snapshot "$OUT.partial" || { rm -f "$OUT.partial"; die "check failed: the snapshot does not read back"; }
    mv "$OUT.partial" "$OUT"
    echo "Done: snapshot saved to $OUT."
fi
dry_run_footer
