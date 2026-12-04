"""A file or directory on the delta files' volume is gone only when the volume answers "not there".

Why: ``Path.is_file`` / ``is_dir`` / ``exists`` answer False on any ``OSError`` (Python 3.13+), so during a volume outage
(EIO, ESTALE) every file read as gone, and the fold, the copy and the fulls acted on files still there.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Any

import pytest

from threetears.core.collections.volume_lookup import (
    directory_on_volume,
    file_on_volume,
    files_on_volume,
    on_volume,
)


def _eio_at(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """the volume answers EIO to a lookup of ``path``; every other lookup as it is."""
    unreachable = os.fspath(path)
    real_stat = os.stat

    def stat(looked: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if os.fspath(looked) == unreachable:
            raise OSError(errno.EIO, "Input/output error", unreachable)
        return real_stat(looked, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)


def test_a_file_and_a_directory_are_told_apart_and_not_there_is_false(tmp_path: Path) -> None:
    """Flips if a lookup takes a directory for a file or the other way round, or answers other than False for a path
    that is not there (ENOENT) or that runs through a file (ENOTDIR)."""
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "a.arrow").write_bytes(b"x")
    assert file_on_volume(tmp_path / "t" / "a.arrow") and not directory_on_volume(tmp_path / "t" / "a.arrow")
    assert directory_on_volume(tmp_path / "t") and not file_on_volume(tmp_path / "t")
    assert on_volume(tmp_path / "t") and on_volume(tmp_path / "t" / "a.arrow")
    for gone in (tmp_path / "t" / "b.arrow", tmp_path / "t" / "a.arrow" / "under"):
        assert not on_volume(gone) and not file_on_volume(gone) and not directory_on_volume(gone)
    assert files_on_volume(tmp_path, ["t/b.arrow", "t/a.arrow", "t", "t/a.arrow/under"]) == ["t/a.arrow"]


@pytest.mark.parametrize("lookup", [on_volume, file_on_volume, directory_on_volume])
def test_a_volume_error_is_raised_never_read_as_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lookup: Any
) -> None:
    """Flips if a lookup the volume fails with anything but "not there" (EIO: an outage) answers False."""
    path = tmp_path / "a.arrow"
    path.write_bytes(b"x")
    _eio_at(monkeypatch, path)
    with pytest.raises(OSError) as raised:
        lookup(path)
    assert raised.value.errno == errno.EIO


def test_files_on_volume_raises_a_volume_error_for_any_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if one file's volume error (EIO) leaves it out of the files present instead of raising."""
    for name in ("a.arrow", "b.arrow"):
        (tmp_path / name).write_bytes(b"x")
    _eio_at(monkeypatch, tmp_path / "b.arrow")
    with pytest.raises(OSError):
        files_on_volume(tmp_path, ["a.arrow", "b.arrow"])
