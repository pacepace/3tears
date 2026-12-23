#!/usr/bin/env python3
"""A commit about to be tagged carries a statistics certificate of the files its claims are counted over.

    python3 scripts/check-stats-certificate.py <commit>

The certified newcomers are drawn from fixed seeds, so while the files they are counted over stand, certifying again
tells nothing new. Those files are COUNTED in the commit's own packages/evals/tests/stats_certificate.py, or DECIDES
where it names no COUNTED: the list the unit suite holds the certificate to
(packages/evals/tests/test_stats_certificate.py). Each must be, in the commit, byte for byte the one certified, and
every claim must hold; any other file the certification imported may have changed since. The release workflow runs this
on the commit it publishes, and the pre-push hook (scripts/install-hooks.sh) on every commit a tag is pushed for.

It reads the commit through git, so it needs no checkout of it and nothing but the standard library: the list is read off
the module's text, never imported. A commit from before the certificate existed has nothing to check.

Exit 0: current, or nothing to check. Exit 1: refused, saying what moved. Exit 2: the commit, its certificate or its
list of files is unreadable.
"""

import ast
import hashlib
import json
import subprocess
import sys

CERTIFICATE = "packages/evals/tests/fixtures/stats_certificate.json"
#: The module that lists the files the claims are counted over.
STATES = "packages/evals/tests/stats_certificate.py"
COMMAND = "uv run python packages/evals/scripts/certify_stats.py"
#: How many moved files a refusal names before it counts the rest.
NAMED = 20


def git(*args: str) -> "subprocess.CompletedProcess[bytes]":
    return subprocess.run(["git", *args], capture_output=True, check=False)


def counted(source: bytes) -> "list[str]":
    """The files ``source`` says its certified claims are counted over: its COUNTED, or its DECIDES where it names no
    COUNTED.

    Each is a tuple of paths, a path being strings and named strings joined by ``+``; such tuples may be joined by ``+``
    or unpacked in one another. Raises ValueError naming what is absent, empty or written any other way: a list that
    cannot be read is never skipped, nor read as a shorter one.
    """
    tree = ast.parse(source)
    known: "dict[str, str | list[str] | ValueError]" = {}

    def value(node: ast.expr) -> "str | list[str]":
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            found = known.get(node.id, ValueError(f"{node.id} (line {node.lineno}) is bound to nothing it can read"))
            if isinstance(found, ValueError):
                raise found
            return found
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = value(node.left), value(node.right)
            if isinstance(left, str) and isinstance(right, str):
                return left + right
            if isinstance(left, list) and isinstance(right, list):
                return left + right
        if isinstance(node, ast.Tuple):
            paths: "list[str]" = []
            for element in node.elts:
                unpacked = isinstance(element, ast.Starred)
                held = value(element.value if isinstance(element, ast.Starred) else element)
                if unpacked and isinstance(held, list):
                    paths += held
                elif not unpacked and isinstance(held, str):
                    paths.append(held)
                else:
                    raise ValueError(f"line {element.lineno} is not a path")
            return paths
        raise ValueError(f"line {node.lineno} is neither a path nor a tuple of paths")

    plain: "set[ast.AST]" = set()
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign):
            targets = [statement.target]
        else:
            continue
        if statement.value is None:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                plain.add(target)
                try:
                    known[target.id] = value(statement.value)
                except ValueError as unreadable:
                    known[target.id] = ValueError(f"{target.id}: {unreadable}")
    # A name bound any other way too (under an ``if``, by ``+=``, by an import) holds what the text alone does not say.
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node not in plain:
            known[node.id] = ValueError(f"{node.id} (line {node.lineno}) is bound by more than a plain assignment")
        elif isinstance(node, ast.alias) and (node.asname or node.name) in ("COUNTED", "DECIDES"):
            name = node.asname or node.name
            known[name] = ValueError(f"{name} (line {node.lineno}) is imported")

    name = "COUNTED" if "COUNTED" in known else "DECIDES"
    paths = known.get(name, ValueError("it states no DECIDES"))
    if isinstance(paths, ValueError):
        raise paths
    if not isinstance(paths, list) or not paths:
        raise ValueError(f"{name} is not a tuple of paths")
    return paths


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
        recorded = document["digest"]
    except (ValueError, KeyError, TypeError) as unreadable:
        print(f"error: {commit[:12]}'s certificate cannot be read: {unreadable!r}", file=sys.stderr)
        return 2
    if not files or not claims:
        print(f"error: {commit[:12]}'s certificate names no files or no claims", file=sys.stderr)
        return 2
    if STATES not in blobs:
        print(f"error: {commit[:12]} has a certificate and no {STATES} to say what it is counted over", file=sys.stderr)
        return 2
    try:
        held = counted(git("cat-file", "blob", blobs[STATES]).stdout)
    except (ValueError, SyntaxError) as unreadable:
        print(
            f"error: {commit[:12]}'s list of files counted over cannot be read from {STATES}: {unreadable}",
            file=sys.stderr,
        )
        return 2
    moved = []
    for path in sorted(held):
        blob = git("cat-file", "blob", blobs[path]) if path in blobs else None
        if path not in files:
            moved.append(f"{path} (not certified)")
        elif blob is None or blob.returncode != 0:
            moved.append(f"{path} (not in the commit)")
        elif hashlib.sha256(blob.stdout).hexdigest() != files[path]:
            moved.append(path)
    record = hashlib.sha256("".join(f"{path}\0{files[path]}\n" for path in sorted(files)).encode()).hexdigest()
    altered = record != recorded
    if not moved and not failing and not altered:
        print(
            f"{commit[:12]}: the statistics certificate is current ({claims} claims, {len(held)} files they are counted over)."
        )
        return 0
    print(f"error: {commit[:12]} may not be tagged on its statistics certificate.", file=sys.stderr)
    if failing:
        print(f"  {len(failing)} claims do not hold: {', '.join(failing[:NAMED])}", file=sys.stderr)
    if altered:
        print("  its record of the files certified is not the one it was written with.", file=sys.stderr)
    if moved:
        print(f"  {len(moved)} files the claims are counted over differ from those certified:", file=sys.stderr)
        for path in moved[:NAMED]:
            print(f"    {path}", file=sys.stderr)
        if len(moved) > NAMED:
            print(f"    and {len(moved) - NAMED} more", file=sys.stderr)
    print(f"  Certify the code being tagged, commit the certificate and tag that commit: {COMMAND}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
