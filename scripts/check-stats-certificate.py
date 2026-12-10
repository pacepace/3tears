#!/usr/bin/env python3
"""A commit about to be tagged carries a statistics certificate of exactly its own code.

    python3 scripts/check-stats-certificate.py <commit>

Between tags a change makes the certificate stale only where it touches the statistics or the claims
(packages/evals/tests/test_stats_certificate.py). A tag is held to all of it: every file the certification imported
must be, in the commit, byte for byte the one it counted, and every claim must hold. The release workflow runs this on
the commit it publishes, and the pre-push hook (scripts/install-hooks.sh) on every commit a tag is pushed for.

It reads the commit through git, so it needs no checkout of it and nothing but the standard library. A file that came to
be imported since is caught by the file that imports it, which the certificate names, unless the import was already
there and only now resolves to a file of this repository. A commit from before the certificate existed has nothing to
check.

Exit 0: current, or nothing to check. Exit 1: refused, saying what moved. Exit 2: the commit or certificate is unreadable.
"""

import hashlib
import json
import subprocess
import sys

CERTIFICATE = "packages/evals/tests/fixtures/stats_certificate.json"
COMMAND = "uv run python packages/evals/scripts/certify_stats.py"
#: How many moved files a refusal names before it counts the rest.
NAMED = 20


def git(*args: str) -> "subprocess.CompletedProcess[bytes]":
    return subprocess.run(["git", *args], capture_output=True, check=False)


def main(argv: "list[str]") -> int:
    if len(argv) != 2:
        print("usage: check-stats-certificate.py <commit>", file=sys.stderr)
        return 2
    resolved = git("rev-parse", "--verify", "--quiet", f"{argv[1]}^{{commit}}")
    if resolved.returncode != 0:
        print(f"error: {argv[1]!r} names no commit", file=sys.stderr)
        return 2
    commit = resolved.stdout.decode().strip()
    listed = git("ls-tree", "-r", "-z", "--full-tree", commit)
    if listed.returncode != 0:
        print(f"error: cannot list {commit}: {listed.stderr.decode(errors='replace')}", file=sys.stderr)
        return 2
    blobs = {}
    for entry in listed.stdout.split(b"\0"):
        if entry:
            meta, _, path = entry.partition(b"\t")
            blobs[path.decode("utf-8", "surrogateescape")] = meta.split()[2].decode()
    if CERTIFICATE not in blobs:
        print(f"{commit[:12]} carries no statistics certificate; nothing to check.")
        return 0
    try:
        document = json.loads(git("cat-file", "blob", blobs[CERTIFICATE]).stdout)
        files = dict(document["files"])
        failing = [claim["id"] for claim in document["claims"] if claim["holds"] is not True]
        claims = len(document["claims"])
    except (ValueError, KeyError, TypeError) as unreadable:
        print(f"error: {commit[:12]}'s certificate cannot be read: {unreadable!r}", file=sys.stderr)
        return 2
    if not files or not claims:
        print(f"error: {commit[:12]}'s certificate names no files or no claims", file=sys.stderr)
        return 2
    moved = []
    for path, digest in sorted(files.items()):
        blob = git("cat-file", "blob", blobs[path]) if path in blobs else None
        if blob is None or blob.returncode != 0:
            moved.append(f"{path} (not in the commit)")
        elif hashlib.sha256(blob.stdout).hexdigest() != digest:
            moved.append(path)
    if not moved and not failing:
        print(f"{commit[:12]}: the statistics certificate is current ({claims} claims, {len(files)} files).")
        return 0
    print(f"error: {commit[:12]} may not be tagged on its statistics certificate.", file=sys.stderr)
    if failing:
        print(f"  {len(failing)} claims do not hold: {', '.join(failing[:NAMED])}", file=sys.stderr)
    if moved:
        print(f"  {len(moved)} files differ from those certified:", file=sys.stderr)
        for path in moved[:NAMED]:
            print(f"    {path}", file=sys.stderr)
        if len(moved) > NAMED:
            print(f"    and {len(moved) - NAMED} more", file=sys.stderr)
    print(f"  Certify the code being tagged, commit the certificate and tag that commit: {COMMAND}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
