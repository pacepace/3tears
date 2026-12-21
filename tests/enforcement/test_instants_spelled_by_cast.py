"""No 3tears source spells a timestamp with Arrow's ``strftime``: every instant's text comes from
``threetears.core.arrow_keys``' one cast-based spelling.

Why (2026-12-20): ``pc.strftime`` resolves the time zone and locale on every call, and in a worker forked by the fork
server on macOS a call took 4.5 ms where a spawned or inline one took 0.2 ms (Arrow 25.0.1; Linux 0.26-0.37 ms either
way), so a 382-row delta file took 12 ms in a worker against 3 ms inline and a page write failed its 2x bar on every
Mac. The cast spells the same text at near no cost; one more ``strftime`` would bring the cost back at its site.
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CALL = re.compile(r"\bpc\.strftime\(|\bcompute\.strftime\(|\bpyarrow\.compute\.strftime\(")


def test_no_source_spells_a_timestamp_with_strftime() -> None:
    sources = sorted((_REPO_ROOT / "packages").glob("*/src/**/*.py"))
    assert len(sources) > 1000, f"only {len(sources)} source files found; discovery has collapsed"
    found = [
        f"{path.relative_to(_REPO_ROOT)}:{number}"
        for path in sources
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if _CALL.search(line.split("#", 1)[0]) and "``" not in line
    ]
    assert not found, (
        "an instant spelled by Arrow's strftime, 22x slower in a macOS fork-server worker: spell it with "
        f"threetears.core.arrow_keys' cast (zoned_instant_texts, or the module's own helper): {found}"
    )
