# shellcheck shell=bash
# Sourced by the scripts in scripts/numbers/; not run directly.
#
# Every script here drives one operator door of the number service (services/numbers). Each one runs dry unless
# given --apply: it says what it will change, how to check it worked and the way back, and changes nothing. The
# runbook is docs/runbook-number-service.md.
#
# Common options, also read from the environment:
#   --url URL                  one copy's HTTP address (NUMBERS_URL), e.g. http://numbers-0.numbers:8080
#   --operator-token-ref REF   where the operator token is: env://NAME or file:///path (NUMBERS_OPERATOR_TOKEN_REF).
#                              Never the token itself. It is sent in a header fed to curl on stdin, so it never
#                              appears in a process list, and nothing here prints it.
#   --apply                    make the change; without it the script only reports
#
# Needs bash, curl and jq.

NUMBERS_URL="${NUMBERS_URL:-}"
NUMBERS_OPERATOR_TOKEN_REF="${NUMBERS_OPERATOR_TOKEN_REF:-}"
APPLY=0
ARGS=()

die() {
    echo "$(basename "$0"): $*" >&2
    exit 1
}

# parse_common "$@" takes the common options and leaves the rest in ARGS.
parse_common() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --url) NUMBERS_URL="${2:?--url needs a value}"; shift 2 ;;
            --operator-token-ref) NUMBERS_OPERATOR_TOKEN_REF="${2:?--operator-token-ref needs a value}"; shift 2 ;;
            --apply) APPLY=1; shift ;;
            *) ARGS+=("$1"); shift ;;
        esac
    done
    command -v curl >/dev/null || die "curl is not installed. Fix: install curl"
    command -v jq >/dev/null || die "jq is not installed. Fix: install jq"
}

need_service() {
    [ -n "$NUMBERS_URL" ] || die "no copy to talk to. Fix: give --url http://<copy>:<port> or set NUMBERS_URL"
    [ -n "$NUMBERS_OPERATOR_TOKEN_REF" ] || die "no operator token. Fix: give --operator-token-ref env://NAME or file:///path"
}

# read_token prints the operator token from its reference using shell builtins only.
read_token() {
    local ref="$NUMBERS_OPERATOR_TOKEN_REF" tok
    case "$ref" in
        env://*) local name="${ref#env://}"; tok="${!name:-}" ;;
        file://*) [ -r "${ref#file://}" ] || die "cannot read the operator token file ${ref#file://}"; tok="$(<"${ref#file://}")" ;;
        *) die "the operator token reference is not env://NAME or file:///path. Fix: give a reference, never the token" ;;
    esac
    [ -n "$tok" ] || die "the operator token at $ref is empty"
    printf '%s' "$tok"
}

# call METHOD PATH [JSON] prints the door's JSON answer, or fails with it.
call() {
    local method="$1" path="$2" body="${3:-}" tok resp code
    tok="$(read_token)"
    local args=(-sS --config - -X "$method" -w '\n%{http_code}' --max-time 600)
    if [ -n "$body" ]; then
        args+=(-H 'Content-Type: application/json' --data "$body")
    fi
    resp="$(printf 'header = "Authorization: Bearer %s"\n' "$tok" | curl "${args[@]}" "$NUMBERS_URL$path")" ||
        die "$method $path: no answer from $NUMBERS_URL"
    code="${resp##*$'\n'}"
    resp="${resp%$'\n'*}"
    resp="${resp%$'\n'}"
    case "$code" in
        2*) printf '%s\n' "$resp" ;;
        *) echo "$(basename "$0"): $method $path answered $code: $resp" >&2; return 1 ;;
    esac
}

dry_run_footer() {
    if [ "$APPLY" -eq 0 ]; then
        echo
        echo "Dry run: nothing changed. Run again with --apply to make the change."
    fi
}
