"""the API-growth gate: a release whose public API grew may not be a patch.

**The rule** (3tears backlog BLD-7QM3, 2026-07-26; extended to every aibots repo
by owner ruling, 2026-09-30): a **minor** bump for any new public API or new
feature, a **patch** for everything else, a **major** only on the owner's word.
3tears v0.24.7 shipped eleven new public names as a patch with every gate green;
this is the guard that would have refused it.

**The comparison.** The public surface (:mod:`threetears.enforcement.release.surface`)
at a baseline release tag against the WORKING TREE. Growth while the declared
version is still on that tag's minor line is a finding. A minor or major bump
moves the line, so growth there is what the bump is for.

**Where a version is chosen.** The gate works out which of three states the
checkout is in from git alone -- no environment variable, flag or branch name
can move it:

- ``chosen``: the declared version is not the newest tag's (the version-bump PR,
  every PR after the bump until the tag, a hotfix). Baseline: the newest tag.
- ``release``: the tag ``v<declared>`` exists, its tree is ``HEAD``'s tree, and no
  source root differs from ``HEAD`` (the tag's own run; a tree, not a commit, so a
  synthetic commit of the same tree matches too). Baseline: the newest tag BELOW
  the declared version, since comparing a release against its own tag could never
  find anything.
- ``between``: the declared version is the newest tag's, and ``HEAD``'s tree is
  not that tag's (work after a release, before the next bump). Baseline: the
  newest tag. Growth here is what the next bump must answer for: a finding by
  default, and only listed (:attr:`ApiGrowthReport.pending`) for a repository that
  sets :attr:`ApiGrowthConfig.fail_between_releases` to ``False``, because no
  version has been chosen yet. ``threetears-release patch`` refuses it either way.

**The baseline is never optional.** With no tag visible, the gate passes in ONE
state only: the declared version IS the repo's first release, so nothing was ever
released to compare against (in ``release``, the same holds for no tag below the
declared one). Past it, a missing tag means a release was never
tagged or the clone cannot see tags (a CI checkout needs ``fetch-depth: 0``), and
the gate refuses rather than passing. A version BELOW the latest tag is refused.
A tag whose tree or objects this clone lacks is refused, not read as empty.
A declared version carrying a PEP 440 local label (``0.80.0+analyst.1``, a line
pinned between releases) is read as its public part: the label orders above the
plain release, so the gate holds it to that release's minor line.

**It is never vacuous.** Every run reads the working tree and requires each
configured anchor -- a name the repo is known to export -- so a reader that stops
matching fails here rather than comparing two empty sets. A module whose surface
cannot be read (see :class:`~threetears.enforcement.release.surface.SurfaceReadError`)
is a finding naming it, on either side of the comparison.

**What it cannot see**, recorded rather than papered over: a new field on an
existing model, a route added without a decorator, a NATS subject, and a method
added to a private class a public function returns. A repo whose API lives
somewhere else supplies an extractor for it.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from threetears.enforcement.release.surface import (
    BaselineUnreadableError,
    SurfaceExtractor,
    TreeSurface,
    surface_at,
    surface_now,
)
from threetears.enforcement.release.versions import (
    Version,
    format_version,
    parse_version,
    release_tags,
    run_git,
)

__all__ = ["ApiGrowthConfig", "ApiGrowthReport", "api_growth_findings", "api_growth_report"]


@dataclass(frozen=True)
class ApiGrowthConfig:
    """one repository's API-growth gate.

    :param repo_root: repository root
    :ptype repo_root: Path
    :param source_roots: repo-relative source trees whose public surface is the API
    :ptype source_roots: tuple[str, ...]
    :param first_release: the version this repo first released; the only version at
        which no release tag is an acceptable state
    :ptype first_release: Version
    :param known_exports: ``(module path, name)`` anchors the working tree must
        export; at least one is required
    :ptype known_exports: tuple[tuple[str, str], ...]
    :param version_file: repo-relative ``pyproject.toml`` declaring the version
    :ptype version_file: str
    :param extractors: extra surface readers (routes, tool actions, ...)
    :ptype extractors: Sequence[SurfaceExtractor]
    :param remedy: the command a finding tells the developer to run
    :ptype remedy: str
    :param fail_between_releases: whether growth in the ``between`` state is a finding;
        ``False`` lists it as pending instead, for a repository whose work PRs never
        choose a version. Every other state and check is unaffected.
    :ptype fail_between_releases: bool
    """

    repo_root: Path
    source_roots: tuple[str, ...]
    first_release: Version
    known_exports: tuple[tuple[str, str], ...]
    version_file: str = "pyproject.toml"
    extractors: Sequence[SurfaceExtractor] = field(default_factory=tuple)
    remedy: str = "./scripts/bump-version.sh minor"
    fail_between_releases: bool = True


@dataclass(frozen=True)
class ApiGrowthReport:
    """what the gate found, and where it stood to find it.

    :param state: ``chosen``, ``release`` or ``between`` (see the module docstring)
    :ptype state: str
    :param baseline: the release tag the working tree was compared against, if any
    :ptype baseline: str | None
    :param findings: everything that fails the gate
    :ptype findings: tuple[str, ...]
    :param pending: in ``between``, one ``  <module>: <names>`` line per module that
        grew since the newest release: what a patch would carry, so the next bump
        must be a minor. Listed whether or not it is also a finding.
    :ptype pending: tuple[str, ...]
    """

    state: str
    baseline: str | None
    findings: tuple[str, ...]
    pending: tuple[str, ...]


def _working_tree(config: ApiGrowthConfig) -> tuple[dict[str, TreeSurface], list[str]]:
    """the working tree's surface per source root, and every finding about reading it.

    :param config: the gate's configuration
    :ptype config: ApiGrowthConfig
    :return: surfaces by source root, and findings
    :rtype: tuple[dict[str, TreeSurface], list[str]]
    """
    findings: list[str] = []
    surfaces: dict[str, TreeSurface] = {}
    for source_root in config.source_roots:
        tree = surface_now(config.repo_root, source_root, config.extractors)
        surfaces[source_root] = tree
        if not tree.present:
            findings.append(
                f"the source root {source_root} does not exist in the working tree; the gate's config is wrong."
            )
        findings.extend(f"cannot read the public surface of {error}" for error in tree.errors)
    if not config.known_exports:
        findings.append("the gate's config names no known export, so nothing proves the surface reader still matches.")
    for module_path, name in config.known_exports:
        found = any(name in tree.modules.get(module_path, set()) for tree in surfaces.values())
        if not found:
            findings.append(
                f"the surface reader no longer sees {name!r} in {module_path} -- it has stopped matching, so every "
                f"comparison would be between empty sets. Fix the reader (or this anchor) before trusting a green run."
            )
    return surfaces, findings


def _compare(config: ApiGrowthConfig, tag_name: str, now: dict[str, TreeSurface]) -> tuple[list[str], list[str]]:
    """what could not be read at *tag_name*, and the public surface added since it.

    A source root absent at the tag is wholly new, so all of its surface is growth.

    :param config: the gate's configuration
    :ptype config: ApiGrowthConfig
    :param tag_name: the baseline release tag
    :ptype tag_name: str
    :param now: the working tree's surfaces by source root
    :ptype now: dict[str, TreeSurface]
    :return: findings about reading the baseline, and one ``  <module>: <names>`` line per module that grew
    :rtype: tuple[list[str], list[str]]
    """
    findings: list[str] = []
    grown: list[str] = []
    for source_root in config.source_roots:
        try:
            before = surface_at(config.repo_root, tag_name, source_root, config.extractors)
        except BaselineUnreadableError as exc:
            findings.append(
                f"{source_root} could not be read at {tag_name}: {exc}. Fetch the full history (`git fetch --tags "
                f"--unshallow`; CI needs fetch-depth: 0). Nothing was compared, so this is a refusal, not a pass."
            )
            continue
        findings.extend(
            f"cannot read the public surface at {tag_name} of {error}. That module cannot be compared on this "
            f"minor line; a minor bump moves the baseline past it."
            for error in before.errors
        )
        for module_path, names in sorted(now[source_root].modules.items()):
            added = names - before.modules.get(module_path, set())
            if added:
                grown.append(f"  {module_path}: {', '.join(sorted(added))}")
    return findings, grown


def _growth_finding(config: ApiGrowthConfig, tag_name: str, shown: str, grown: list[str]) -> str:
    """the finding for public surface added since *tag_name* on the declared version's minor line.

    :param config: the gate's configuration
    :ptype config: ApiGrowthConfig
    :param tag_name: the baseline release tag
    :ptype tag_name: str
    :param shown: the declared version, for the message
    :ptype shown: str
    :param grown: one line per module that grew
    :ptype grown: list[str]
    :return: the finding
    :rtype: str
    """
    return (
        f"the public API grew since {tag_name}, but the version {shown} is on the same minor line. New public "
        f"API or a new feature is a MINOR release: run `{config.remedy}`.\n" + "\n".join(grown)
    )


def _sources_match_head(config: ApiGrowthConfig) -> bool:
    """whether the working tree's source roots are ``HEAD``'s: nothing edited, added or removed.

    The gate reads the working tree, so a checkout of a release tag with uncommitted source
    edits is not that release: its surface has moved on, as in ``between``.

    :param config: the gate's configuration
    :ptype config: ApiGrowthConfig
    :return: ``True`` when every source root is clean against ``HEAD``
    :rtype: bool
    """
    roots = config.source_roots
    edited = run_git(config.repo_root, "diff", "--quiet", "HEAD", "--", *roots)
    untracked = run_git(config.repo_root, "ls-files", "--others", "--exclude-standard", "--", *roots)
    return edited.ok and untracked.ok and not untracked.text


def _tree(root: Path, ref: str) -> str | None:
    """the tree object *ref* points at, or ``None`` when this clone cannot resolve it.

    :param root: repository root
    :ptype root: Path
    :param ref: a tag, commit or ``HEAD``
    :ptype ref: str
    :return: the tree's object name
    :rtype: str | None
    """
    resolved = run_git(root, "rev-parse", "--verify", "-q", f"{ref}^{{tree}}")
    return resolved.text if resolved.ok and resolved.text else None


#: a PEP 440 local label on a declared version: ``+`` then dot-separated letters and digits.
_LOCAL_LABEL = re.compile(r"\+[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*$")


def _public_version(pyproject_text: str) -> Version:
    """the ``[project] version`` a pyproject declares, read past any PEP 440 local label.

    ``0.80.0+analyst.1`` reads ``(0, 80, 0)``: a local label marks a build of that public version, never a
    release of its own, so growth is measured on that version's minor line. Anything else that is not
    ``X.Y.Z`` is refused as :func:`~threetears.enforcement.release.versions.project_version` refuses it.

    :param pyproject_text: ``pyproject.toml`` contents
    :ptype pyproject_text: str
    :return: the declared version's public part
    :rtype: Version
    :raises ValueError: if there is no ``[project] version`` or its public part is not ``X.Y.Z``
    """
    project = tomllib.loads(pyproject_text).get("project", {})
    if "version" not in project:
        raise ValueError("no [project] version is declared")
    return parse_version(_LOCAL_LABEL.sub("", str(project["version"]).strip()))


def api_growth_report(config: ApiGrowthConfig) -> ApiGrowthReport:
    """the gate's state, baseline, findings and pending growth for one repository.

    :param config: the gate's configuration
    :ptype config: ApiGrowthConfig
    :return: the report; its findings are empty when the version is honest about the surface
    :rtype: ApiGrowthReport
    """
    now, findings = _working_tree(config)
    current = _public_version((config.repo_root / config.version_file).read_text(encoding="utf-8"))
    shown = format_version(current)
    tags = release_tags(config.repo_root)
    own_tag = f"v{shown}"
    head_tree = _tree(config.repo_root, "HEAD")
    if (
        own_tag in tags
        and head_tree is not None
        and _tree(config.repo_root, own_tag) == head_tree
        and _sources_match_head(config)
    ):
        state = "release"
        below = {name: version for name, version in tags.items() if version < current}
    else:
        state = "chosen" if not tags or max(tags.values()) != current else "between"
        below = tags
    baseline = max(below, key=below.__getitem__) if below else None
    pending: list[str] = []
    if tags and current < max(tags.values()):
        newest = max(tags, key=tags.__getitem__)
        findings.append(f"the version {shown} is BELOW the latest release {newest}; versions only move forward.")
    elif baseline is None and current != config.first_release:
        findings.append(
            f"no vX.Y.Z release tag {'below ' + own_tag + ' ' if state == 'release' else ''}is visible, but the "
            f"version {shown} is past the first release {format_version(config.first_release)}. Either a release "
            f"was never tagged (tag its main merge commit) or this clone cannot see tags (`git fetch --tags`; a CI "
            f"checkout needs fetch-depth: 0). Without a baseline this gate cannot tell a patch from a minor, so it "
            f"refuses rather than passing."
        )
    elif baseline is not None and current[:2] == tags[baseline][:2]:
        unreadable, grown = _compare(config, baseline, now)
        findings.extend(unreadable)
        if state == "between":
            pending = grown
        if grown and (state != "between" or config.fail_between_releases):
            findings.append(_growth_finding(config, baseline, shown, grown))
    return ApiGrowthReport(state=state, baseline=baseline, findings=tuple(findings), pending=tuple(pending))


def api_growth_findings(config: ApiGrowthConfig) -> list[str]:
    """everything wrong with a repository's declared version against its public surface.

    :param config: the gate's configuration
    :ptype config: ApiGrowthConfig
    :return: findings; empty when the version is honest about the surface
    :rtype: list[str]
    """
    return list(api_growth_report(config).findings)
