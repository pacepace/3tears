"""Every name a host's production code uses is declared: ``host-contract`` or ``stable``, never ``provisional``.

A host's production code binds to what it uses, so a package that exports a name a host uses promises it. Each file
under ``tests/fixtures/host_imports/`` is one host's list, one fully qualified ``threetears.evals.<module>.<name>`` per
line, generated from a checkout of the host by ``scripts/record_host_imports.py``, which states what counts as the
host's production code (never its tests) and heads the file with the host's commit and date. A line naming a module
rather than a name in one (``threetears.evals``, ``threetears.evals.ops``) is skipped. Every other line must be a
public name the snapshot records, tiered ``host-contract`` or ``stable``; the failure names the host's file and the
name.

A name the package removed while a host's recorded list still carries it is listed in :data:`REMOVED_BEFORE_REPIN`,
by host file, with the date and the host's word that it drops each import before it moves its pin. Each listed name
must still be in that host's file and must be gone from the snapshot, so the set empties as the host re-records its
list. A name only a host's tests import is on no list, so nothing here holds it.

**A recorded list goes stale in silence**, since the host moves on and nothing here follows it. Where ``<HOST>_CHECKOUT``
names a checkout of a host (``DISCODON_CHECKOUT``), both its lists are recorded again from its develop and compared
with the ones held here; unset, as in CI and on the test pool, that comparison skips. The release checklist runs it
(``docs/releasing.md``). It is asked for by name rather than found on disk, so a host moving its develop never fails a
run that is about something else.
"""

from __future__ import annotations

import importlib
import os
import subprocess
from pathlib import Path

import pytest

from packages.evals.tests.script_loader import load_script

surface = load_script("public_surface.py")
host_record = load_script("record_host_imports.py")

HOST_IMPORTS = Path(__file__).resolve().parent / "fixtures" / "host_imports"
HOST_TEST_IMPORTS = HOST_IMPORTS.parent / "host_test_imports"

#: Names removed from the package that a host's recorded list still carries, by host file, each with the date and the
#: host's word. None: Discodon's list, re-recorded on 2026-11-16 at the commit its header names, carries none of the
#: names removed. (The list recorded on 2026-11-15 was taken at a78b15b66, two days stale, and missed the host's
#: production use of ``schema.check_after``, which was removed on it and is restored.)
REMOVED_BEFORE_REPIN: dict[str, frozenset[str]] = {}


def _is_module(line: str) -> bool:
    try:
        importlib.import_module(line)
    except ImportError:
        return False
    return True


def host_imports() -> list[tuple[str, str]]:
    """Each ``(host file, name)`` the host import lists carry, modules skipped."""
    found: list[tuple[str, str]] = []
    for path in sorted(HOST_IMPORTS.glob("*.txt")):
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#"):
                found.append((path.name, line))
    return found


def _names(path: Path) -> set[str]:
    """The names one recorded list carries, its header left out."""
    return {line for line in path.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")}


def moved_since_recorded(host: str, checkout: Path, *, held: tuple[Path, Path], scratch: Path) -> list[str]:
    """What recording ``host``'s two lists again from its checkout's develop would change.

    :param host: The host's name, as its lists are filed.
    :param checkout: A git checkout of the host, read and never written.
    :param held: The directories holding its production list and its tests' list.
    :param scratch: Where the lists recorded now are written.
    :return: One line per name a list would gain or lose.
    """
    ref = host_record.develop_ref(checkout)
    assert ref is not None, f"{checkout} is no git checkout with a develop branch"
    recorded = host_record.record(host, checkout, ref=ref, into=scratch / "imports", tests_into=scratch / "tests")
    moved = []
    for now, before in zip(recorded, (directory / f"{host}.txt" for directory in held), strict=True):
        moved += [
            f"{before.parent.name}/{before.name} would gain {name}" for name in sorted(_names(now) - _names(before))
        ]
        moved += [
            f"{before.parent.name}/{before.name} would lose {name}" for name in sorted(_names(before) - _names(now))
        ]
    return moved


@pytest.mark.parametrize("host", sorted(path.stem for path in HOST_IMPORTS.glob("*.txt")))
def test_each_host_list_is_what_the_host_s_develop_records_today(host: str, tmp_path: Path) -> None:
    variable = f"{host.upper()}_CHECKOUT"
    checkout = os.environ.get(variable)
    if not checkout:
        pytest.skip(f"no checkout of {host} to read: {variable} is unset (docs/releasing.md says when to set it)")
    moved = moved_since_recorded(host, Path(checkout), held=(HOST_IMPORTS, HOST_TEST_IMPORTS), scratch=tmp_path)
    assert not moved, (
        f"{host}'s develop has moved since its lists were recorded: record them again with "
        f"packages/evals/scripts/record_host_imports.py {host} {checkout} --ref "
        f"{host_record.develop_ref(Path(checkout))}\n  " + "\n  ".join(moved)
    )


def test_a_host_s_develop_is_read_whatever_its_checkout_has_checked_out(tmp_path: Path) -> None:
    """The comparison reads develop: a name added there is reported, and one only on the checked-out branch is not."""
    checkout, held = tmp_path / "host", (tmp_path / "held", tmp_path / "held_tests")

    def git(*command: str) -> None:
        subprocess.run(
            ["git", "-C", str(checkout), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *command],
            check=True,
        )

    def commit(path: str, source: str) -> None:
        (checkout / path).write_text(source, encoding="utf-8")
        git("add", path)
        git("commit", "-q", "-m", path)

    for directory in ("app", "tools", "tests"):
        (checkout / directory).mkdir(parents=True)
    git("init", "-q", "-b", "develop")
    commit("app/wiring.py", "from threetears.evals.kernel import extract_json\n")
    # A tool the host's documentation points at is production; one only a test names is not.
    commit("tools/documented.py", "from threetears.evals.kernel import confusion_of\n")
    commit("tools/tried.py", "from threetears.evals.kernel import confusion_cell\n")
    commit("RUNBOOK.md", "Run `python tools/documented.py`.\n")
    commit("tests/test_tried.py", "# tools/tried.py\n")
    host_record.record("host", checkout, into=held[0], tests_into=held[1])
    assert _names(held[0] / "host.txt") == {
        "threetears.evals.kernel.confusion_of",
        "threetears.evals.kernel.extract_json",
    }
    assert moved_since_recorded("host", checkout, held=held, scratch=tmp_path / "same") == []

    commit("app/later.py", "from threetears.evals.kernel import seed_digest\n")
    git("switch", "-q", "-c", "feature", "HEAD~1")
    commit("app/unmerged.py", "from threetears.evals.kernel import unmerged\n")

    assert moved_since_recorded("host", checkout, held=held, scratch=tmp_path / "moved") == [
        "held/host.txt would gain threetears.evals.kernel.seed_digest"
    ]


def test_there_is_a_host_import_list() -> None:
    assert host_imports(), f"no host import list under {HOST_IMPORTS}, so the test below says nothing"


def test_each_host_list_is_generated() -> None:
    """Never edited by hand: each list opens with the generator's header, naming the host's commit and date."""
    for path in sorted(HOST_IMPORTS.glob("*.txt")):
        head = path.read_text(encoding="utf-8").splitlines()[:4]
        assert head and "generated by packages/evals/scripts/record_host_imports.py" in head[0], (
            f"{path.name} was not written by scripts/record_host_imports.py: re-record it from the host's checkout"
        )
        assert any(line.startswith(f"# From {path.stem} ") for line in head), f"{path.name} names no host commit"


def test_each_name_a_host_imports_imports_from_its_root() -> None:
    """Each listed name imports from the root the host names it on, as the host's ``from root import name`` does.

    Driven by the recorded list alone, so it holds wherever the package's tests run, the host's checkout absent: a
    name a host's production code imports cannot leave its root while the host's recorded list still carries it.
    """
    missing: list[str] = []
    for host_file, line in host_imports():
        if line in REMOVED_BEFORE_REPIN.get(host_file, frozenset()) or _is_module(line):
            continue
        root, _, name = line.rpartition(".")
        module = importlib.import_module(root)
        if not hasattr(module, name) or name not in getattr(module, "__all__", ()):
            missing.append(f"{host_file}: from {root} import {name}")
    assert not missing, (
        "a host's production code imports these and they do not import from that root: restore each to its root's "
        "__all__, or list it in REMOVED_BEFORE_REPIN with the host's word that it drops the import\n  "
        + "\n  ".join(missing)
    )


def test_no_name_a_host_imports_is_provisional_or_missing() -> None:
    recorded = surface.load_snapshot()
    problems: list[str] = []
    for host_file, name in host_imports():
        if name in REMOVED_BEFORE_REPIN.get(host_file, frozenset()):
            continue
        if name in recorded:
            if not surface.declared(recorded[name].tier):
                problems.append(f"{host_file}: {name} is {recorded[name].tier}")
        elif not _is_module(name):
            problems.append(f"{host_file}: {name} is not a public name of any root")
    assert not problems, (
        "a host's production code uses these, so each must be host-contract or stable: add it to HOST_CONTRACT or STABLE in "
        f"packages/evals/scripts/public_surface.py and run `{surface.REGENERATE_SNAPSHOT}`:\n  " + "\n  ".join(problems)
    )


def test_a_name_removed_before_its_host_re_pins_is_gone_and_still_on_the_host_s_list() -> None:
    """The exception covers only what it says: a name the package no longer exports that the host's file still lists."""
    recorded = surface.load_snapshot()
    listed = set(host_imports())
    stale = [
        f"{host_file}: {name} ({'still public' if name in recorded else 'no longer on the host list'})"
        for host_file, names in REMOVED_BEFORE_REPIN.items()
        for name in sorted(names)
        if name in recorded or (host_file, name) not in listed
    ]
    assert not stale, "drop these from REMOVED_BEFORE_REPIN:\n  " + "\n  ".join(stale)
