"""Roll and check the release records ``3tears-evals`` carries: ``threetears-release``'s records hook.

Dev tooling for ``3tears-evals``: it lives beside the package, not in it, and is not installed. The root
``pyproject.toml`` names it as ``[tool.threetears-release] records-hook``, so ``./scripts/bump-version.sh`` runs
``roll`` inside the bump's all-or-nothing transaction, and ``bump-version.sh verify`` (the release workflow's
``build``) runs ``check``::

    uv run python packages/evals/scripts/release_records.py roll  --version 0.99.0 --since v0.98.0 --root .
    uv run python packages/evals/scripts/release_records.py check --version 0.99.0 --since v0.98.0 --root .

``--since`` is the release tag before ``--version`` (the newest below it). Two records follow it:

- ``MIGRATIONS.toml``'s first section is the release being prepared, ``since`` that tag. ``roll`` names it for the
  version: the section since the tag (``unreleased``, or an untagged version a minor takes over) is renamed; with no
  section since the tag, an empty one is inserted. It refuses an ``unreleased`` section, or a section for the
  version, since another tag, naming both, and any other first section that is not the tag's own.
- ``tests/test_judge_identity_pins.py``'s ``RELEASED_AT`` is the tag and ``RELEASED_JUDGE_IDENTITIES`` the
  ``JUDGE_IDENTITIES`` that tag's tree pins (empty when it shipped no ``3tears-evals``). ``roll`` rewrites only those
  two assignments, found by their line ranges in the parsed file.

``check`` writes nothing and exits 1 when ``roll`` would refuse or change either file, or when ``RELEASED_AT`` is not
the first section's ``since``, saying which on stderr. ``roll`` run twice changes nothing the second time.
"""

from __future__ import annotations

import argparse
import ast
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from public_surface import PINS_PATH, UNRELEASED, Migrations, assigned_names, judge_table_in

#: ``MIGRATIONS.toml``, as a path inside the repository.
MIGRATIONS_PATH = "packages/evals/MIGRATIONS.toml"

#: The package's own module, as a path inside the repository: present in every tree that shipped the package.
_PACKAGE_INIT = "packages/evals/src/threetears/evals/__init__.py"

#: The two assignments of the pins file a roll rewrites, in the order they are written.
_PINNED = ("RELEASED_AT", "RELEASED_JUDGE_IDENTITIES")


class RecordsRefusal(Exception):
    """The records cannot be rolled for this release as they stand; the message says why and what to do."""


@dataclass(frozen=True)
class Rolled:
    """Both records as a roll leaves them, and what the files say now.

    :param migrations: ``MIGRATIONS.toml`` after the roll.
    :ptype migrations: str
    :param pins: the pins file after the roll.
    :ptype pins: str
    :param migrations_now: ``MIGRATIONS.toml`` as it stands.
    :ptype migrations_now: str
    :param pins_now: the pins file as it stands.
    :ptype pins_now: str
    """

    migrations: str
    pins: str
    migrations_now: str
    pins_now: str


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """One git read in the repository at ``root``; the caller reads its return code."""
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)


def released_table(root: Path, since: str) -> dict[str, str]:
    """The ``JUDGE_IDENTITIES`` the release ``since`` shipped, read from its tree; empty when it shipped no package.

    :param root: The repository.
    :ptype root: Path
    :param since: A final release tag.
    :ptype since: str
    :return: The table.
    :rtype: dict[str, str]
    :raises RecordsRefusal: This clone lacks the tag, or the tag shipped the package with no readable table.
    """
    if _git(root, "rev-parse", "--verify", "--quiet", f"refs/tags/{since}").returncode != 0:
        raise RecordsRefusal(f"{since} is not a tag in this clone: fetch the tags (git fetch --tags).")
    if _git(root, "cat-file", "-e", f"{since}:{_PACKAGE_INIT}").returncode != 0:
        return {}
    shown = _git(root, "show", f"{since}:{PINS_PATH}")
    table = judge_table_in(shown.stdout) if shown.returncode == 0 else None
    if table is None:
        raise RecordsRefusal(
            f"{since} shipped 3tears-evals, and its tree holds no JUDGE_IDENTITIES literal at {PINS_PATH}, so the "
            "fingerprints it shipped cannot be read."
        )
    return table


def _sections(lines: list[str]) -> list[int]:
    """The index of each ``[[release]]`` header line."""
    return [index for index, line in enumerate(lines) if line.strip() == "[[release]]"]


def rolled_migrations(text: str, version: str, since: str) -> str:
    """``MIGRATIONS.toml`` with its first section named for ``version``, since ``since``.

    :param text: The file as it stands.
    :ptype text: str
    :param version: The version being released, ``x.y.z``.
    :ptype version: str
    :param since: The release tag before it.
    :ptype since: str
    :return: The file after the roll; ``text`` itself when it is rolled already.
    :rtype: str
    :raises RecordsRefusal: A section disagrees with ``since`` in a way only a person can settle.
    """
    releases = Migrations.model_validate(tomllib.loads(text)).releases
    first = releases[0]
    own = next((release for release in releases if release.version == version), None)
    if own is not None and own.since != since:
        raise RecordsRefusal(
            f"MIGRATIONS.toml's section for {version} is since {own.since}, and the release before {version} is "
            f"{since}: set its since to {since!r}, or check which release it was written against."
        )
    if own is not None:
        if own is not first:
            raise RecordsRefusal(f"MIGRATIONS.toml's section for {version} is not its first: move it to the top.")
        return text
    lines = text.splitlines(keepends=True)
    headers = _sections(lines)
    if first.since == since:
        end = headers[1] if len(headers) > 1 else len(lines)
        for index in range(headers[0], end):
            key, _, _ = lines[index].partition("=")
            if key.strip() == "version":
                lines[index] = f'version = "{version}"\n'
                return "".join(lines)
        raise RecordsRefusal("MIGRATIONS.toml's first section has no `version = ...` line of its own to rename.")
    if first.version == UNRELEASED:
        raise RecordsRefusal(
            f"MIGRATIONS.toml's unreleased section is since {first.since}, and the release before {version} is "
            f"{since}: the records since {since} belong in a section since {since}."
        )
    if first.version != since.removeprefix("v"):
        raise RecordsRefusal(
            f"MIGRATIONS.toml's first section, {first.version} since {first.since}, is neither {since}'s own section "
            f"nor since {since}: settle which release it records before rolling."
        )
    inserted = f'[[release]]\nversion = "{version}"\nsince = "{since}"\nnotes = []\n\n'
    return "".join([*lines[: headers[0]], inserted, *lines[headers[0] :]])


def _render(name: str, node: ast.stmt, source: str, value: str | dict[str, str]) -> str:
    """One assignment, written as the file writes it: its annotation kept, a table one entry a line."""
    if isinstance(value, dict):
        rows = "".join(f'    "{key}": "{entry}",\n' for key, entry in value.items())
        literal = f"{{\n{rows}}}" if value else "{}"
    else:
        literal = f'"{value}"'
    if isinstance(node, ast.AnnAssign):
        return f"{name}: {ast.get_source_segment(source, node.annotation)} = {literal}\n"
    return f"{name} = {literal}\n"


def pinned_assignments(source: str) -> dict[str, ast.stmt]:
    """The module-level statements assigning :data:`_PINNED` in the pins file.

    :param source: The pins file.
    :ptype source: str
    :return: Each name's statement.
    :rtype: dict[str, ast.stmt]
    :raises RecordsRefusal: One of them is not assigned exactly once.
    """
    found: dict[str, list[ast.stmt]] = {name: [] for name in _PINNED}
    for node in ast.parse(source).body:
        for name in assigned_names(node):
            if name in found:
                found[name].append(node)
    wrong = [name for name, nodes in found.items() if len(nodes) != 1]
    if wrong:
        raise RecordsRefusal(f"{PINS_PATH} must assign {' and '.join(wrong)} once, at module level, to be rolled.")
    return {name: nodes[0] for name, nodes in found.items()}


def rolled_pins(source: str, since: str, table: dict[str, str]) -> str:
    """The pins file with ``RELEASED_AT`` set to ``since`` and ``RELEASED_JUDGE_IDENTITIES`` to ``table``.

    :param source: The pins file as it stands.
    :ptype source: str
    :param since: The release tag the released table is taken at.
    :ptype since: str
    :param table: What that release shipped.
    :ptype table: dict[str, str]
    :return: The file after the roll; every other line as it was.
    :rtype: str
    """
    nodes = pinned_assignments(source)
    values: dict[str, str | dict[str, str]] = {"RELEASED_AT": since, "RELEASED_JUDGE_IDENTITIES": table}
    lines = source.splitlines(keepends=True)
    for name in sorted(_PINNED, key=lambda pinned: nodes[pinned].lineno, reverse=True):
        node = nodes[name]
        lines[node.lineno - 1 : node.end_lineno] = [_render(name, node, source, values[name])]
    return "".join(lines)


def roll(root: Path, version: str, since: str) -> Rolled:
    """Both records as a roll for ``version`` after ``since`` leaves them, read from the tree at ``root``.

    :param root: The tree whose records are rolled.
    :ptype root: Path
    :param version: The version being released.
    :ptype version: str
    :param since: The release tag before it.
    :ptype since: str
    :return: The records now and after.
    :rtype: Rolled
    :raises RecordsRefusal: The records cannot be rolled as they stand.
    """
    migrations_now = (root / MIGRATIONS_PATH).read_text(encoding="utf-8")
    pins_now = (root / PINS_PATH).read_text(encoding="utf-8")
    return Rolled(
        migrations=rolled_migrations(migrations_now, version, since),
        pins=rolled_pins(pins_now, since, released_table(root, since)),
        migrations_now=migrations_now,
        pins_now=pins_now,
    )


#: How to roll the records by hand, as a finding says it.
_ROLL_HINT = "uv run python packages/evals/scripts/release_records.py roll --version <x.y.z> --since <tag> --root ."


def _value(node: ast.stmt) -> ast.expr:
    """The value an assignment the roll reads assigns; a refusal when it assigns none."""
    value = node.value if isinstance(node, (ast.Assign, ast.AnnAssign)) else None
    if value is None:
        raise RecordsRefusal(f"{PINS_PATH}: an assignment the roll reads has no value.")
    return value


def check_findings(root: Path, version: str, since: str) -> list[str]:
    """Why the records at ``root`` are not the ones releasing ``version`` after ``since`` needs; empty when they are.

    :param root: The tree to check.
    :ptype root: Path
    :param version: The version being released.
    :ptype version: str
    :param since: The release tag before it.
    :ptype since: str
    :return: One sentence per disagreement.
    :rtype: list[str]
    """
    try:
        rolled = roll(root, version, since)
        pins = pinned_assignments(rolled.pins_now)
        released_at = ast.literal_eval(_value(pins["RELEASED_AT"]))
        typed = ast.literal_eval(_value(pins["RELEASED_JUDGE_IDENTITIES"]))
        shipped = released_table(root, since)
    except RecordsRefusal as refusal:
        return [str(refusal)]
    findings: list[str] = []
    first = Migrations.model_validate(tomllib.loads(rolled.migrations_now)).releases[0]
    if rolled.migrations != rolled.migrations_now:
        findings.append(
            f"MIGRATIONS.toml's first section is {first.version} since {first.since}; releasing {version} needs it "
            f"named {version}, since {since}."
        )
    if released_at != first.since:
        findings.append(f"RELEASED_AT is {released_at!r}, and MIGRATIONS.toml's first section is since {first.since}.")
    if typed != shipped:
        findings.append(f"RELEASED_JUDGE_IDENTITIES is not the JUDGE_IDENTITIES {since} shipped: {shipped}.")
    if findings:
        findings.append(f"Run the bump (./scripts/bump-version.sh), which rolls them, or roll them: {_ROLL_HINT}")
    return findings


def main(argv: list[str] | None = None) -> int:
    """Roll or check the records; exit 0 done, 1 refused or not rolled, 2 a wrong invocation."""
    parser = argparse.ArgumentParser(description="Roll or check 3tears-evals' release records.")
    parser.add_argument("command", choices=("roll", "check"))
    parser.add_argument("--version", required=True, help="the version being released, x.y.z")
    parser.add_argument("--since", help="the release tag before it; the release tool omits it when it sees none")
    parser.add_argument("--root", type=Path, required=True, help="the tree whose records are read and written")
    args = parser.parse_args(argv)
    if args.since is None:
        print(
            f"no release tag below {args.version} is visible, and 3tears-evals' records follow the release before "
            "this one: fetch the tags (git fetch --tags; fetch-depth: 0 in CI).",
            file=sys.stderr,
        )
        return 1
    root = args.root.resolve()
    if args.command == "check":
        findings = check_findings(root, args.version, args.since)
        for finding in findings:
            print(finding, file=sys.stderr)
        if not findings:
            print(f"The 3tears-evals release records are rolled for {args.version} (since {args.since}).")
        return 1 if findings else 0
    try:
        rolled = roll(root, args.version, args.since)
    except RecordsRefusal as refusal:
        print(refusal, file=sys.stderr)
        return 1
    for path, after, before in (
        (MIGRATIONS_PATH, rolled.migrations, rolled.migrations_now),
        (PINS_PATH, rolled.pins, rolled.pins_now),
    ):
        if after != before:
            (root / path).write_text(after, encoding="utf-8")
            print(f"  rolled {path} for {args.version} (since {args.since})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
