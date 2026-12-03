"""write the shared vectors files out of the installed package, or check a directory's copies against them.

For a consumer whose tests cannot import Python (the hub's edge Worker, the SDK's browser packages)::

    python -m threetears.core.testing.shared_vectors write DIR [NAME ...]
    python -m threetears.core.testing.shared_vectors check DIR [NAME ...]

``write`` puts each file, byte for byte as the installed ``3tears`` ships it, at ``DIR/<name>.json``. ``check``
exits 1 naming every file under ``DIR`` that is missing or differs, so a committed copy that drifted from the
installed 3tears fails a run. With no ``NAME``, every file. Run it with the consumer's own interpreter (``uv run
python -m ...``) so the files are those of the 3tears it resolves: a local checkout or the released wheel alike.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast, get_args

from threetears.core.testing.shared_vectors import VectorsName, vectors_bytes

__all__: list[str] = []


def _main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m threetears.core.testing.shared_vectors", description=__doc__)
    parser.add_argument("action", choices=("write", "check"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("names", nargs="*", choices=get_args(VectorsName), metavar="NAME")
    given = parser.parse_args(argv)
    names = [cast("VectorsName", name) for name in (given.names or get_args(VectorsName))]
    directory: Path = given.directory
    if given.action == "write":
        directory.mkdir(parents=True, exist_ok=True)
        for name in names:
            (directory / f"{name}.json").write_bytes(vectors_bytes(name))
        return 0
    stale = [
        name
        for name in names
        if not (directory / f"{name}.json").is_file()
        or (directory / f"{name}.json").read_bytes() != vectors_bytes(name)
    ]
    for name in stale:
        print(
            f"{directory / f'{name}.json'} is not the installed 3tears' {name}.json: "
            f"run `python -m threetears.core.testing.shared_vectors write {directory} {name}`",
            file=sys.stderr,
        )
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
