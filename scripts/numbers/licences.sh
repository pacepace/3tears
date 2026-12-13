#!/usr/bin/env bash
set -euo pipefail

# Refuse any module compiled into the number service whose licence is not on the allow list.
#
#   scripts/numbers/licences.sh                 # scan the service binary's modules; exit 1 on any refusal
#   scripts/numbers/licences.sh classify FILE…  # print the licence this script reads in each file
#
# Allowed: Apache-2.0, MIT, BSD-2-Clause, BSD-3-Clause, ISC. Everything else is refused, and so is a module with
# no licence file at its root, a licence file this script cannot read as one of the five, or a copyleft text
# (GPL, LGPL, AGPL, MPL, EPL, CDDL, EUPL, SSPL, OSL, CC BY-SA) in any of a module's licence files.
#
# "Compiled in" means exactly the `dep` lines `go version -m` prints for the built binary (cmd/numbers): the
# modules the linker took, not every module go.mod or go.sum names. The rig and the tests are not in the image and
# are not scanned. The Go standard library and runtime (BSD-3-Clause, the Go authors) are not a module and are
# not listed. The service's own module is this repository's (MIT, LICENSE at the root) and is skipped.
#
# A module's licence files are the files at its root named LICENSE, LICENCE, COPYING or UNLICENSE, with any
# suffix (LICENSE.txt, LICENSE-MIT, LICENSE.libyaml). Every one of them must read as an allowed licence: a dual
# licence offered in two files with one copyleft is refused, not chosen between. If a module that must stay is
# refused, change this script with the reason next to the rule, in its own reviewed commit; there is no
# exceptions file to slip one into.
#
# Run by scripts/numbers/check.sh, locally and in CI (.github/workflows/numbers.yml). Needs go and jq.

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SERVICE="$REPO_ROOT/services/numbers"

# copyleft TEXT prints the copyleft licence TEXT names, or nothing.
copyleft() {
    case "$1" in
        *"gnu affero general public license"*) echo "copyleft:AGPL" ;;
        *"gnu lesser general public license"* | *"gnu library general public license"*) echo "copyleft:LGPL" ;;
        *"gnu general public license"*) echo "copyleft:GPL" ;;
        *"mozilla public license"*) echo "copyleft:MPL" ;;
        *"eclipse public license"*) echo "copyleft:EPL" ;;
        *"common development and distribution license"*) echo "copyleft:CDDL" ;;
        *"european union public licence"*) echo "copyleft:EUPL" ;;
        *"server side public license"*) echo "copyleft:SSPL" ;;
        *"open software license"*) echo "copyleft:OSL" ;;
        *"attribution-sharealike"* | *"attribution share alike"*) echo "copyleft:CC-BY-SA" ;;
    esac
}

# classify FILE prints one licence id, or `copyleft:<name>` or `unknown`.
classify() {
    local text named
    # lower case, every run of white space one space, comment marks gone: the phrases below then match however
    # the file wraps its lines
    text="$(tr '[:upper:]' '[:lower:]' <"$1" | tr -d '*#' | tr -s '[:space:]' ' ')"
    # Any copyleft name anywhere refuses the file. The name in the title (the first 300 characters) is the one
    # reported, because the GPL's own text names the AGPL and the LGPL further down.
    named="$(copyleft "$text")"
    if [ -n "$named" ]; then
        local title
        title="$(copyleft "${text:0:300}")"
        echo "${title:-$named}"
        return
    fi
    case "$text" in
        *"apache license"*"version 2.0"*) echo "Apache-2.0" ;;
        *"permission is hereby granted, free of charge, to any person obtaining a copy"*) echo "MIT" ;;
        *"permission to use, copy, modify, and/or distribute this software for any purpose with or without fee is hereby granted"* | \
            *"permission to use, copy, modify, and distribute this software for any purpose with or without fee is hereby granted"*)
            echo "ISC" ;;
        *"redistribution and use in source and binary forms, with or without modification, are permitted"*)
            case "$text" in
                # the 4-clause licence's advertising clause is not on the allow list
                *"all advertising materials mentioning"*) echo "unknown" ;;
                *"neither the name"* | *"names of its contributors may not be used"* | *"name of the author may not be used"* | \
                    *"names of the copyright holders nor the names of"*) echo "BSD-3-Clause" ;;
                *) echo "BSD-2-Clause" ;;
            esac ;;
        *) echo "unknown" ;;
    esac
}

if [ "${1:-}" = "classify" ]; then
    shift
    for f in "$@"; do
        printf '%s\t%s\n' "$(classify "$f")" "$f"
    done
    exit 0
fi

command -v go >/dev/null || { echo "licences.sh: go is not installed. Fix: install Go (services/numbers/go.mod names the version)" >&2; exit 1; }
command -v jq >/dev/null || { echo "licences.sh: jq is not installed. Fix: install jq" >&2; exit 1; }

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

cd "$SERVICE"
go build -trimpath -o "$work/numbers" ./cmd/numbers
# `dep` lines carry path and version; a `=>` line under one names the replacement that was compiled in instead
go version -m "$work/numbers" | awk '
    $1 == "dep" { if (p != "") print p; p = $2 "@" $3; next }
    $1 == "=>" { p = ($3 ~ /^v/) ? $2 "@" $3 : ""; if ($3 !~ /^v/) { print "LOCAL " $2 } next }
    END { if (p != "") print p }
' >"$work/modules"

if grep -n '^LOCAL ' "$work/modules" >/dev/null; then
    echo "licences.sh: a module is replaced by a local directory, which this scan cannot place: $(grep '^LOCAL ' "$work/modules" | tr '\n' ' ')" >&2
    echo "Fix: replace it with a published version, or teach this script to read that directory" >&2
    exit 1
fi
[ -s "$work/modules" ] || { echo "licences.sh: go version -m listed no modules; the scan read nothing" >&2; exit 1; }

# shellcheck disable=SC2046  # one argument per module, none with spaces
go mod download -json $(cat "$work/modules") | jq -r '"\(.Path)@\(.Version)\t\(.Dir // "")\t\(.Error // "")"' >"$work/dirs"

refused=0
count=0
while IFS=$'\t' read -r mod dir err; do
    count=$((count + 1))
    if [ -n "$err" ] || [ -z "$dir" ]; then
        printf 'REFUSED\t%s\tcannot download: %s\n' "$mod" "$err"
        refused=$((refused + 1))
        continue
    fi
    ids=""
    bad=""
    found=0
    for f in "$dir"/*; do
        [ -f "$f" ] || continue
        base="$(basename "$f" | tr '[:upper:]' '[:lower:]')"
        case "$base" in
            license | license[._-]* | licence | licence[._-]* | copying | copying[._-]* | unlicense | unlicense[._-]*) ;;
            *) continue ;;
        esac
        found=$((found + 1))
        id="$(classify "$f")"
        case "$id" in
            Apache-2.0 | MIT | BSD-2-Clause | BSD-3-Clause | ISC)
                case " $ids " in *" $id "*) ;; *) ids="${ids:+$ids }$id" ;; esac ;;
            *) bad="${bad:+$bad, }$(basename "$f"): $id" ;;
        esac
    done
    if [ "$found" -eq 0 ]; then
        printf 'REFUSED\t%s\tno licence file at the module root (unlicensed)\n' "$mod"
        refused=$((refused + 1))
    elif [ -n "$bad" ]; then
        printf 'REFUSED\t%s\t%s\n' "$mod" "$bad"
        refused=$((refused + 1))
    else
        printf 'ok\t%s\t%s\n' "$mod" "$ids"
    fi
done <"$work/dirs"

echo
if [ "$refused" -gt 0 ]; then
    echo "licences.sh: $refused of $count compiled-in modules refused (allowed: Apache-2.0, MIT, BSD-2-Clause, BSD-3-Clause, ISC)" >&2
    exit 1
fi
echo "licences.sh: all $count compiled-in modules are Apache-2.0, MIT, BSD-2-Clause, BSD-3-Clause or ISC"
