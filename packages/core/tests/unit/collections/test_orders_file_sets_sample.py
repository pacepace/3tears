"""The orders sample runs, and ``docs/copies-and-file-sets.md`` is held to it.

The page is written for other teams, and every snippet on it must run as written. Each fenced Python block on the
page is a verbatim excerpt of ``packages/core/examples/orders_file_sets.py`` (at some indent), and every line of each
``text`` block is a line the sample printed when this test ran it. Changing the sample's code or output without the
page, or the page without the sample, turns this file red.
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import textwrap
from pathlib import Path
from types import ModuleType
from typing import Final

import pytest

_REPO: Final = Path(__file__).resolve().parents[5]
_SAMPLE: Final = _REPO / "packages" / "core" / "examples" / "orders_file_sets.py"
_PAGE: Final = _REPO / "docs" / "copies-and-file-sets.md"
_PYTHON: Final = re.compile(r"```python\n(.*?)```", re.S)
_TEXT: Final = re.compile(r"```text\n(.*?)```", re.S)


def _sample() -> ModuleType:
    """the sample, loaded from its file under a name of its own."""
    spec = importlib.util.spec_from_file_location("orders_file_sets_sample", _SAMPLE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_python_block_on_the_page_is_a_verbatim_excerpt_of_the_sample() -> None:
    """Flips if a block on the page is edited, or the sample's code changes under it."""
    source = _SAMPLE.read_text(encoding="utf-8")
    blocks = _PYTHON.findall(_PAGE.read_text(encoding="utf-8"))
    assert len(blocks) >= 6, "the page's Python blocks were not found"
    for block in blocks:
        plain = textwrap.dedent(block)
        assert any(textwrap.indent(plain, " " * indent) in source for indent in range(0, 17, 4)), (
            f"this block on the page is not in the sample as written:\n{block}"
        )


async def test_the_sample_runs_and_prints_every_line_the_page_shows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Flips if the sample fails, or prints anything other than what the page says it prints."""
    await _sample().main(tmp_path)
    printed = set(capsys.readouterr().out.splitlines())
    shown = [
        line
        for block in _TEXT.findall(await asyncio.to_thread(_PAGE.read_text, encoding="utf-8"))
        for line in block.splitlines()
    ]
    assert len(shown) >= 15, "the page's output blocks were not found"
    missing = [line for line in shown if line not in printed]
    assert not missing, "the page shows lines the sample did not print:\n" + "\n".join(missing)
