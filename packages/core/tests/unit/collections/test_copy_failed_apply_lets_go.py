"""A change whose apply fails for want of room lets go, at once, of every file it wrote and mapped: after the failure
no process maps or holds open a store file that is gone, and what the store's directory holds is all the room in use.

Why (reports' dev pods, 2026-12-14): a change's apply failed in the apply worker with ``SharedArrowFullError`` (its
result's next piece refused) and its pieces and hand-off were deleted from the store, yet the worker kept them mapped:
93 deleted files, 1,632,870,400 bytes of result pieces and 95,125,504 bytes of hand-off, held until the next attempt.
The store's count did not see them, the memory-backed volume and the pod's memory did: the volume peaked at
9,939,296,256 bytes against its 10,737,418,240-byte limit, and every retry (about each 68 s) began with 1.7 GB less room
than the store believed it had.

The change here is a whole rewrite of a table in a part per state, in a store with room for the version and the
change's hand-off and about one result piece beside them: the apply writes parts into its first piece (each mapped
back for the hooks) and is refused the next. Seen in ``/proc/<pid>`` on Linux, with ``lsof`` elsewhere (a removed
file is listed by the name it had in both).
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import numpy as np
import pyarrow as pa  # type: ignore[import-untyped]
import pytest

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.shared_copy import ROWS, ChangePage, SharedCopyBackend
from threetears.core.shared_arrow import SharedArrowFullError, SharedArrowStore

_TABLE = "rows"
SCHEMA = pa.schema([("state", pa.string()), ("id", pa.int64()), ("value", pa.int64())])
_RULE = PartRule(_TABLE, ("state", "id"), scope_column="state")
_STATES = 40
#: each state's rows: about 2 MB a part, 80 MB the table
_STATE_ROWS = 80_000
#: room for the version (~80 MB) and the change's hand-off (~80 MB) and about one 32 MiB result piece beside them
_STORE_BYTES = 200 << 20


def _state_rows(state: int, value: int) -> pa.Table:
    """one state's rows, each key once, in key order."""
    ids = np.arange(_STATE_ROWS, dtype=np.int64)
    return pa.table(
        {
            "state": pa.array(np.full(_STATE_ROWS, f"S{state:02d}")),
            "id": pa.array(ids),
            "value": pa.array(np.full(_STATE_ROWS, value, dtype=np.int64)),
        },
        schema=SCHEMA,
    )


def _pages(value: int) -> list[ChangePage]:
    return [ChangePage(ROWS, _TABLE, _state_rows(state, value)) for state in range(_STATES)]


def _held(root: Path) -> dict[tuple[int, str], tuple[int, bool]]:
    """every file under ``root`` a process maps or holds open, by process and path: the bytes held of it, and whether
    it is gone from the store's directory. Linux's ``/proc/<pid>/maps`` and ``fd`` (a removed file named as it was,
    `` (deleted)`` after it), else ``lsof`` (a removed file listed by the name it had). Every process is looked at, the
    apply worker found by what it holds, never by asking its pool (a job run in it would be its next attempt).
    """
    found: dict[tuple[int, str], tuple[int, bool]] = {}
    proc = Path("/proc")
    if (proc / "self" / "maps").exists():
        for each in proc.iterdir():
            if not each.name.isdigit():
                continue
            pid = int(each.name)
            try:
                maps = (each / "maps").read_text().splitlines()
                descriptors = [os.readlink(fd) for fd in (each / "fd").iterdir()]
            except FileNotFoundError, PermissionError, ProcessLookupError:
                # NOSILENT: a process gone or not ours holds nothing of this test's store
                continue
            for line in maps:
                fields = line.split(maxsplit=5)
                if len(fields) == 6 and fields[5].startswith(f"{root}/"):
                    name = fields[5].removesuffix(" (deleted)")
                    start, end = (int(at, 16) for at in fields[0].split("-"))
                    held, _ = found.get((pid, name), (0, False))
                    found[(pid, name)] = (held + end - start, fields[5].endswith(" (deleted)"))
            for target in descriptors:
                if target.startswith(f"{root}/"):
                    name = target.removesuffix(" (deleted)")
                    found.setdefault((pid, name), (0, target.endswith(" (deleted)")))
        return found
    listed = subprocess.run(["lsof", "-n", "-P", "-F", "psn"], capture_output=True, text=True, check=False).stdout
    pid, size = 0, 0
    for line in listed.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("f"):
            size = 0
        elif line.startswith("s"):
            size = int(line[1:])
        elif line.startswith(f"n{root}/"):
            name = line[1:].removesuffix(" (deleted)")
            found[(pid, name)] = (size, not os.path.exists(name))
    return found


async def test_a_change_refused_for_room_leaves_no_file_of_its_own_held_by_any_process(tmp_path: Path) -> None:
    """Flips if a failed apply's worker keeps the result pieces it wrote and mapped, or the hand-off it mapped, after
    the store deleted them (dev 2026-12-14: 1.73 GB held so, unseen by the store's count). After the refusal, no
    process maps or holds open a store file that is gone, and the store's count is what its directory holds."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=_STORE_BYTES)
    root = store.root.resolve()
    backend = SharedCopyBackend(
        store, {_TABLE: SCHEMA}, {_TABLE: _RULE}, merges=copy_hooks.MergesNone(), preload=(copy_hooks.__name__,)
    )
    try:
        await backend.apply(await asyncio.to_thread(_pages, 1), whole={_TABLE})
        refused = await asyncio.to_thread(_pages, 2)
        with pytest.raises(SharedArrowFullError):
            await backend.apply(refused, whole={_TABLE})
        await asyncio.to_thread(store.settle)
        held = await asyncio.to_thread(_held, root)
        # the apply worker is alive and seen: it keeps the current version mapped for its next job
        assert any(pid != os.getpid() and not gone for (pid, _), (_, gone) in held.items()), (
            "no worker maps the store's current version: the apply worker was not found"
        )
        gone_held = {where: size for where, (size, gone) in held.items() if gone}
        assert not gone_held, (
            f"processes {sorted({pid for pid, _ in gone_held})} (this one {os.getpid()}) still hold "
            f"{len(gone_held)} removed store files, {sum(gone_held.values()):,} bytes: "
            f"{sorted(Path(name).name for _, name in gone_held)[:5]}"
        )
        on_disk = await asyncio.to_thread(store.held_bytes)
        assert on_disk == store.status()["held_bytes"], "the store's count is what its directory holds"
    finally:
        await backend.close()
