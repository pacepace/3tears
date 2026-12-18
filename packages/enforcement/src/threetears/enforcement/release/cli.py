"""``threetears-release``: the one release tool every 3tears and aibots repository runs.

Each repository's ``scripts/bump-version.sh`` is a one-line wrapper around this
entry point, so the logic has exactly one owner and no copy to drift::

    threetears-release [--root DIR] patch|minor|major|release|sync
    threetears-release [--root DIR] verify X.Y.Z
    threetears-release [--root DIR] growth [--expect release]

Exit status: 0 done, 1 refused or failed (nothing changed), 2 a wrong invocation.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, tzinfo
from pathlib import Path

from typing import TextIO

from threetears.enforcement.release.bump import BUMP_KINDS, run_release
from threetears.enforcement.release.config import ConfigError, ReleaseConfig, load_growth_config, load_release_config
from threetears.enforcement.release.growth import ApiGrowthReport, api_growth_report
from threetears.enforcement.release.versions import parse_version

__all__ = ["main", "release_date"]

_ACTIONS = (*BUMP_KINDS, "release", "sync", "verify", "growth")

_EPILOG = """\
  patch      everything that is not new public API or a new feature
  minor      any new public API or new feature
  major      only when the owner says so
  release    release the version already declared (dates its notes; no version change)
  sync       bring every lockstep location back to the declared version
  verify     check every lockstep location says VERSION; edits nothing
  growth     run the API-growth gate growth-config names: its state (chosen, release
             or between), its baseline tag, any growth; exits 1 on a finding, and with
             --expect release also unless the state is release (the tag's own run)

It checks everything before it edits anything, and restores every file it touched
if a step fails. See threetears.enforcement.release.bump for what it refuses.
"""


def _parser() -> argparse.ArgumentParser:
    """the command-line parser.

    :return: parser
    :rtype: argparse.ArgumentParser
    """
    parser = argparse.ArgumentParser(
        prog="threetears-release",
        description="Bump a release version and release its notes, in one step.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="repository root (default: the cwd)")
    parser.add_argument("action", choices=_ACTIONS)
    parser.add_argument("version", nargs="?", help="X.Y.Z, for verify only")
    parser.add_argument(
        "--expect", choices=("release",), help="growth only: also fail unless the gate's state is this one"
    )
    return parser


def _growth(config: ReleaseConfig, expect: str | None, out: TextIO, err: TextIO) -> int:
    """runs the API-growth gate and says where it stood, what it compared and what it found.

    :param config: the repository's release configuration
    :ptype config: ReleaseConfig
    :param expect: the state the gate must be in, if any
    :ptype expect: str | None
    :param out: the state, baseline and pending growth
    :ptype out: TextIO
    :param err: findings and a wrong state
    :ptype err: TextIO
    :return: exit status: 0 clean, 1 a finding or a wrong state
    :rtype: int
    """
    report: ApiGrowthReport = api_growth_report(load_growth_config(config))
    out.write(f"state: {report.state}\nbaseline: {report.baseline or '(none: the first release)'}\n")
    if report.pending:
        out.write(
            f"growth since {report.baseline}, which the next bump must answer with a minor:\n"
            + "\n".join(report.pending)
            + "\n"
        )
    for finding in report.findings:
        err.write(f"finding: {finding}\n")
    status = 1 if report.findings else 0
    if expect is not None and report.state != expect:
        err.write(f"error: the gate's state is {report.state}, and this run expects {expect}\n")
        status = 1
    return status


def release_date(now: datetime, zone: tzinfo | None = None) -> str:
    """the calendar date a release cut at ``now`` is headed with.

    the operator's calendar date, as every release heading before this tool used:
    a release cut in the evening west of UTC is dated the day it was cut, not the
    UTC day that has already begun.

    :param now: an aware instant, normally ``datetime.now(UTC)``
    :ptype now: datetime
    :param zone: the operator's zone; ``None`` means this machine's local zone
    :ptype zone: tzinfo | None
    :return: the date as ``YYYY-MM-DD``
    :rtype: str
    :raises ValueError: if ``now`` is naive
    """
    if now.tzinfo is None:
        msg = "release_date needs an aware instant; a naive one has no calendar day"
        raise ValueError(msg)
    return now.astimezone(zone).strftime("%Y-%m-%d")


def main(argv: Sequence[str] | None = None) -> int:
    """runs the tool.

    :param argv: arguments, without the program name; ``sys.argv[1:]`` when ``None``
    :ptype argv: Sequence[str] | None
    :return: exit status
    :rtype: int
    """
    parser = _parser()
    args = parser.parse_args(argv)
    if (args.action == "verify") != (args.version is not None):
        parser.error("verify takes one X.Y.Z, and no other action takes a version")
    if args.expect is not None and args.action != "growth":
        parser.error("--expect goes with growth only")
    if args.version is not None:
        try:
            parse_version(args.version)
        except ValueError as exc:
            parser.error(str(exc))
    status = 1
    try:
        config = load_release_config(args.root.resolve())
    except (ConfigError, OSError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
    else:
        if args.action == "growth":
            try:
                status = _growth(config, args.expect, sys.stdout, sys.stderr)
            except ConfigError as exc:
                sys.stderr.write(f"error: {exc}\n")
        else:
            today = release_date(datetime.now(UTC))
            status = run_release(config, args.action, today, sys.stdout, sys.stderr, args.version)
    return status
