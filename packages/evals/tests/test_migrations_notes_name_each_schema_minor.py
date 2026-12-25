"""The newest release's migration notes name every core and durable minor it ships.

A host that pins evals and reads its stored documents learns what moved from ``MIGRATIONS.toml``'s ``notes``. They
are written by hand, one per version, so a version can be shipped with none (core 15.34 and durable 17.11 were, in
0.101.0). The versions a release ships are read from :mod:`threetears.evals.schema.versioning`: every
``**v<major>.<minor>**`` its core and durable histories list, newer than the newest of that space an earlier
release's notes name, up to the minor this build writes.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any, Final

from threetears.evals.schema import versioning

PACKAGE: Final = Path(__file__).resolve().parents[1]
MIGRATIONS: Final = PACKAGE / "MIGRATIONS.toml"
VERSIONING: Final = Path(versioning.__file__)

#: One history entry's version, as the history writes it.
_ENTRY: Final = re.compile(r"\*\*v(\d+)\.(\d+)\*\*")

Version = tuple[int, int]


def _history(text: str, opens: str, closes: str) -> list[Version]:
    """The versions a history lists between the line defining ``opens`` and the one defining ``closes``."""
    start = text.index(f"\n{opens}")
    end = text.index(f"\n{closes}", start)
    return sorted({(int(major), int(minor)) for major, minor in _ENTRY.findall(text[start:end])})


def _named(notes: str, space: str, version: Version) -> bool:
    """Whether ``notes`` hold a note for ``version`` of ``space``: ``Core minor 15.34``, ``core v15.20``, or
    ``durable v17`` for a major's first version. A version an older build is named by (``a 15.34 build``) is none."""
    major, minor = version
    if minor:
        spelled = rf"\b{space}(?:\s+minor)?\s+v?{major}\.{minor}(?!\d)"
    else:
        spelled = rf"\b{space}(?:\s+major)?\s+v?{major}(?:\.0)?\b(?!\.\d)"
    return re.search(spelled, notes, re.IGNORECASE) is not None


def _shipped(histories: dict[str, list[Version]], releases: list[dict[str, Any]]) -> dict[str, list[Version]]:
    """Each space's versions the newest release ships: those its history lists newer than the newest one an earlier
    release's notes name."""
    earlier = " ".join(" ".join(release.get("notes", [])) for release in releases[1:])
    found: dict[str, list[Version]] = {}
    for space, versions in histories.items():
        before = max((version for version in versions if _named(earlier, space, version)), default=(-1, -1))
        found[space] = [version for version in versions if version > before]
    return found


def _histories() -> dict[str, list[Version]]:
    text = VERSIONING.read_text(encoding="utf-8")
    core = _history(text, "CORE_SCHEMA_VERSION:", "CORE_SCHEMA_MINOR:")
    durable = _history(text, "DURABLE_SCHEMA_VERSION:", "DURABLE_SCHEMA_MINOR:")
    return {
        "core": [v for v in core if v <= (versioning.CORE_SCHEMA_VERSION, versioning.CORE_SCHEMA_MINOR)],
        "durable": [v for v in durable if v <= (versioning.DURABLE_SCHEMA_VERSION, versioning.DURABLE_SCHEMA_MINOR)],
    }


def test_the_newest_release_s_notes_name_every_minor_it_ships() -> None:
    releases = tomllib.loads(MIGRATIONS.read_text(encoding="utf-8"))["release"]
    notes = " ".join(releases[0]["notes"])
    unnoted = {
        space: [f"{major}.{minor}" for major, minor in versions if not _named(notes, space, (major, minor))]
        for space, versions in _shipped(_histories(), releases).items()
    }

    assert unnoted == {"core": [], "durable": []}, (
        f"{releases[0]['version']}'s notes in MIGRATIONS.toml name none of these versions versioning.py lists: "
        f"{unnoted}; add a note for each"
    )


def test_the_shipped_versions_reach_what_this_build_writes() -> None:
    """The walk reads something: each space's history ends at the minor this build writes, and that minor is either
    shipped by the newest release or named by an earlier release's notes. A release that moves no minor ships none,
    so its list is empty; the minor it writes is then one an earlier release shipped and noted."""
    releases = tomllib.loads(MIGRATIONS.read_text(encoding="utf-8"))["release"]
    histories = _histories()
    found = _shipped(histories, releases)
    earlier = " ".join(" ".join(release.get("notes", [])) for release in releases[1:])
    writes = {
        "core": (versioning.CORE_SCHEMA_VERSION, versioning.CORE_SCHEMA_MINOR),
        "durable": (versioning.DURABLE_SCHEMA_VERSION, versioning.DURABLE_SCHEMA_MINOR),
    }

    for space, current in writes.items():
        assert histories[space] and histories[space][-1] == current, (space, histories[space][-1:], current)
        if found[space]:
            assert found[space][-1] == current, (space, found[space], current)
        else:
            assert _named(earlier, space, current), f"no release ships or names {space} {current}"


def test_a_version_is_named_only_by_a_note_for_it() -> None:
    assert _named("Core minor 15.34, additive", "core", (15, 34))
    assert _named("(core v15.20 and durable v17.1, where", "durable", (17, 1))
    assert not _named("core minor 15.341 and core minor 115.34", "core", (15, 34))
    assert not _named("core minor 15.3", "core", (15, 34))
    assert not _named("A 15.34 build reads it", "core", (15, 34))
    assert not _named("durable minor 15.34", "core", (15, 34))
    assert _named("durable v17, a major", "durable", (17, 0))
    assert not _named("durable v17.1", "durable", (17, 0))
