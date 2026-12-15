"""Whether a file or a directory is on the delta files' volume, answered only by the volume's "not there".

**Why a module of its own.** ``Path.is_file``, ``Path.is_dir`` and ``Path.exists`` are, since Python 3.13,
``os.path.isfile`` / ``isdir`` / ``exists``, which answer False on ANY ``OSError``. During a volume outage (EIO, ESTALE,
a mount gone) every file then reads as gone, and a caller that acts on gone (a recovery by key, a back fill's replan, a
stage forgotten and read again, a pinned full's parts listed for delete) acts on files still on the volume. Here gone
is only ``FileNotFoundError`` (ENOENT) or ``NotADirectoryError`` (ENOTDIR: a directory of the path is a file, so
nothing can be under it); any other error of the lookup is the volume's, raised, for the caller's retry. The fold
(``delta_fold``), the copy (``copy_follower``) and the fulls (``volume_fulls``) look files up the same way; a leaf
holding only the lookups lets each import them without the others' modules.

Each lookup is one ``os.stat`` of the path by its name, never a listing; blocking (run it on a thread).
"""

from __future__ import annotations

import os
import stat
from collections.abc import Sequence
from pathlib import Path

__all__ = ["directory_on_volume", "file_on_volume", "files_on_volume", "on_volume"]


def _mode(path: Path) -> int | None:
    """the mode of what is at ``path``, or None when the volume answers nothing is there.

    :param path: the path
    :ptype path: Path
    :return: ``st_mode``, or None
    :rtype: int | None
    :raises OSError: when the volume fails the lookup with anything but "not there"
    """
    try:
        return os.stat(path).st_mode
    except FileNotFoundError, NotADirectoryError:
        return None  # NOSILENT: "not there" is the answer asked for; each caller says what it does with it


def on_volume(path: Path) -> bool:
    """whether anything (a file, a directory) is at ``path``: :meth:`Path.exists` that raises a volume error.

    :param path: the path
    :ptype path: Path
    :return: whether something is there
    :rtype: bool
    :raises OSError: when the volume fails the lookup with anything but "not there"
    """
    return _mode(path) is not None


def file_on_volume(path: Path) -> bool:
    """whether a regular file is at ``path``: :meth:`Path.is_file` that raises a volume error.

    :param path: the path
    :ptype path: Path
    :return: whether a file is there
    :rtype: bool
    :raises OSError: when the volume fails the lookup with anything but "not there"
    """
    mode = _mode(path)
    return mode is not None and stat.S_ISREG(mode)


def directory_on_volume(path: Path) -> bool:
    """whether a directory is at ``path``: :meth:`Path.is_dir` that raises a volume error.

    :param path: the path
    :ptype path: Path
    :return: whether a directory is there
    :rtype: bool
    :raises OSError: when the volume fails the lookup with anything but "not there"
    """
    mode = _mode(path)
    return mode is not None and stat.S_ISDIR(mode)


def files_on_volume(root: Path, files: Sequence[str]) -> list[str]:
    """each of ``files`` (relative to ``root``) that is a file on the volume, in order: one lookup each by its name.

    :param root: the delta files' root
    :ptype root: Path
    :param files: the files, relative to the root
    :ptype files: Sequence[str]
    :return: those present
    :rtype: list[str]
    :raises OSError: when the volume fails a lookup with anything but "not there"
    """
    return [file for file in files if file_on_volume(root / file)]
