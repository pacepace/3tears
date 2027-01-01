"""Enforcement: the test scripts expand an array only through the ``${ARR+"${ARR[@]}"}`` guard.

Under ``set -u``, bash before 4.4 takes an empty array for an unset variable: ``"${ARR[@]}"`` and ``${ARR[*]}`` of
``ARR=()`` stop the script with ``ARR[@]: unbound variable``. macOS's own ``/bin/bash`` is 3.2, and these scripts start
with ``#!/usr/bin/env bash``, so a Mac without a newer bash on PATH runs them there. A whole run of
``test-integration.sh`` under ``--changed-since`` on a manifest with no follow-up suite stopped this way. The guard
expands to nothing when the array is empty and to the array otherwise (``${ARR+"${!ARR[@]}"}`` for its indices).

The rule is every expansion, not only the ones that can be empty, so that no reader has to prove an array non-empty and
no later edit that lets one go empty turns into a red on a Mac alone. ``${#ARR[@]}`` (the length) and ``${ARR[i]}`` (one
element) are not array expansions and are fine bare.

The scripts held (``_SCRIPTS``) are the ones a developer's machine runs a test suite through: ``test.sh``,
``test-integration.sh``, the two dependency-floor scripts, ``check-all.sh`` that runs them, and ``ci-unit-pool.sh``
beside them.
"""

from __future__ import annotations

import re
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"

#: the scripts held to the guard
_SCRIPTS = (
    "check-all.sh",
    "ci-unit-pool.sh",
    "test-integration.sh",
    "test-mcp-floor.sh",
    "test-otel-floor.sh",
    "test.sh",
)

#: an array expansion: ``${ARR[@]}``, ``${ARR[*]}`` or ``${!ARR[@]}``, with any slice after it
_EXPANSION = re.compile(r"\$\{(?P<bang>!?)(?P<name>[A-Za-z_]\w*)\[[@*]\]")


def _unguarded(text: str) -> list[tuple[int, str]]:
    """The array expansions in a script that the guard does not wrap: ``${ARR+"`` (or ``${ARR+`` inside a string)
    directly before each.

    :param text: the script
    :ptype text: str
    :return: each one's line number and line
    :rtype: list[tuple[int, str]]
    """
    found: list[tuple[int, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("#"):
            continue
        for match in _EXPANSION.finditer(line):
            before = line[: match.start()]
            if not (before.endswith(f'${{{match["name"]}+"') or before.endswith(f"${{{match['name']}+")):
                found.append((number, line.strip()))
    return found


def test_every_array_expansion_is_guarded() -> None:
    """
    :return: nothing
    :rtype: None
    """
    offenders = [
        f"scripts/{name}:{number}: {line}"
        for name in _SCRIPTS
        for number, line in _unguarded((_SCRIPTS_DIR / name).read_text(encoding="utf-8"))
    ]
    assert not offenders, (
        'expand an array as ${ARR+"${ARR[@]}"} (or ${ARR+"${!ARR[@]}"}, or ${ARR+${ARR[*]}} inside a string): under '
        "set -u, bash before 4.4 (macOS's /bin/bash is 3.2) stops at an empty one:\n  " + "\n  ".join(offenders)
    )


def test_the_check_sees_what_it_should() -> None:
    """the reader itself: bare expansions are found, guarded ones and lengths are not.

    :return: nothing
    :rtype: None
    """
    script = "\n".join(
        [
            'for x in "${A[@]}"; do :; done',
            'for i in "${!B[@]}"; do :; done',
            'echo "all: ${C[*]}"',
            'D=(x ${E+"${E[@]}"})',
            'for i in ${F+"${!F[@]}"}; do :; done',
            'echo "all: ${G+${G[*]}}"',
            "[ ${#H[@]} -eq 0 ]",
            'echo "${I[0]}"',
            '# a comment naming "${J[@]}"',
            'K=(${L+"${M[@]}"})',
        ]
    )
    assert [number for number, _ in _unguarded(script)] == [1, 2, 3, 10]
