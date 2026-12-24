"""The Postgres store's own nearest-vector read, which the no-whole-reads walk passes, beside the same read written
anywhere else, without the store's check, or before it, which it still names."""

from __future__ import annotations

import re
import textwrap
from pathlib import Path

from threetears.enforcement.no_whole_reads import NoWholeReadsConfig, no_whole_reads_findings

#: the ledger's name, beside each repo's gate
_EXEMPTIONS_NAME = "_no_whole_reads_exemptions.txt"

#: a finding naming one read: ``<path>:<line> in <function>: <kind> <what> -- ...``
_HIT: re.Pattern[str] = re.compile(r"^\S+:\d+ in (\S+): (\S+ \S+) -- ")

_STORE = "threetears/core/backends/sql.py"


def _flagged(tmp_path: Path, modules: dict[str, str]) -> set[str]:
    """the functions the gate names a read in, over synthesised modules.

    :param tmp_path: the repo root
    :ptype tmp_path: Path
    :param modules: module path under ``src`` onto its source
    :ptype modules: dict[str, str]
    :return: the functions
    :rtype: set[str]
    """
    src = tmp_path / "src"
    for name, source in modules.items():
        path = src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source), encoding="utf-8")
    (tmp_path / _EXEMPTIONS_NAME).write_text("", encoding="utf-8")
    config = NoWholeReadsConfig(repo_root=tmp_path, src_roots=(src,), ledger_dir=tmp_path, dependency_schema=False)
    return {
        match.group(1)
        for match in (_HIT.match(finding) for finding in no_whole_reads_findings(config))
        if match is not None
    }


_READS = """
    from threetears.core.backends.row_filter import nearest_checked
    from threetears.core.keyed.point import read_nearest
    from threetears.interfaces.keyed.point import Nearest


    class SqlL3Backend:
        async def fetch_nearest(self, table, column, vector, where, *, limit):
            query = nearest_checked(self._schemas[table], self._schemas.get, column, vector, where, limit=limit)
            pinned = {name: value for name, value in where.equals.items() if value is not None}
            return await read_nearest(self, table, by=pinned, nearest=Nearest(column, str(query)), limit=limit)

        async def fetch_unchecked(self, table, column, vector, where, *, limit):
            pinned = {name: value for name, value in where.equals.items() if value is not None}
            return await read_nearest(self, table, by=pinned, nearest=Nearest(column, str(vector)), limit=limit)


    class Other:
        async def fetch_nearest(self, table, column, vector, where, *, limit):
            query = nearest_checked(self._schemas[table], self._schemas.get, column, vector, where, limit=limit)
            pinned = {name: value for name, value in where.equals.items() if value is not None}
            return await read_nearest(self, table, by=pinned, nearest=Nearest(column, str(query)), limit=limit)
"""

_CHECKED_AFTER = """
    from threetears.core.backends.row_filter import nearest_checked
    from threetears.core.keyed.point import read_nearest
    from threetears.interfaces.keyed.point import Nearest


    class SqlL3Backend:
        async def fetch_nearest(self, table, column, vector, where, *, limit):
            pinned = {name: value for name, value in where.equals.items() if value is not None}
            rows = await read_nearest(self, table, by=pinned, nearest=Nearest(column, str(vector)), limit=limit)
            nearest_checked(self._schemas[table], self._schemas.get, column, vector, where, limit=limit)
            return rows
"""

_UNREAD_ORDER = """
    from threetears.core.backends.row_filter import nearest_checked
    from threetears.core.keyed.point import read_nearest


    class SqlL3Backend:
        async def fetch_nearest(self, table, column, vector, where, *, limit, ranked):
            nearest_checked(self._schemas[table], self._schemas.get, column, vector, where, limit=limit)
            pinned = {name: value for name, value in where.equals.items() if value is not None}
            return await read_nearest(self, table, by=pinned, nearest=ranked, limit=limit)
"""


def test_the_store_s_nearest_read_passes_after_its_check_and_nowhere_else(tmp_path: Path) -> None:
    """Flips if the store's nearest-vector read, its pins made at run time, is named after the store's check has
    run; or if the same read passes in a function that calls no check, or in another class's function of the
    same name."""
    flagged = _flagged(tmp_path, {_STORE: _READS})
    assert "SqlL3Backend.fetch_nearest" not in flagged, flagged
    assert {"SqlL3Backend.fetch_unchecked", "Other.fetch_nearest"} <= flagged, flagged


def test_the_same_read_in_another_module_is_named(tmp_path: Path) -> None:
    """Flips if the read passes by its class and function names alone, in a module that is not the store's."""
    assert "SqlL3Backend.fetch_nearest" in _flagged(tmp_path, {"app/store.py": _READS})


def test_a_read_before_the_check_is_named(tmp_path: Path) -> None:
    """Flips if a check called after the read lets the read pass: nothing was refused before the statement."""
    assert "SqlL3Backend.fetch_nearest" in _flagged(tmp_path, {_STORE: _CHECKED_AFTER})


def test_an_order_the_walk_cannot_read_is_named(tmp_path: Path) -> None:
    """Flips if the read passes ordered by something other than a ``Nearest`` written at the call (a text rank,
    which no index serves, handed in at run time)."""
    assert "SqlL3Backend.fetch_nearest" in _flagged(tmp_path, {_STORE: _UNREAD_ORDER})
