"""An image's build refuses Python it would compile at every process start (``threetears.core.utils.bytecode_check``)."""

from __future__ import annotations

import importlib.util
import py_compile
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from threetears.core.utils.bytecode_check import main


@pytest.fixture
def package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """a two-module package on the path, never compiled, imported fresh, gone from ``sys.modules`` after."""
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    root = tmp_path / "compiled_or_not"
    root.mkdir()
    (root / "__init__.py").write_text("from compiled_or_not import leaf\n")
    (root / "leaf.py").write_text("VALUE = 1\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    yield root
    for name in [name for name in sys.modules if name.startswith("compiled_or_not")]:
        del sys.modules[name]


def _uncompiled(capsys: pytest.CaptureFixture[str]) -> int:
    """the check's count of loaded modules with no bytecode, through its front door: 0 when it passes."""
    code = main(["compiled_or_not"])
    err = capsys.readouterr().err
    return int(err.split()[0]) if code == 1 else 0


def test_each_module_with_no_bytecode_is_counted(package: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for source in package.glob("*.py"):
        py_compile.compile(str(source))
    compiled = _uncompiled(capsys)
    Path(importlib.util.cache_from_source(str(package / "leaf.py"))).unlink()
    Path(importlib.util.cache_from_source(str(package / "__init__.py"))).unlink()
    assert _uncompiled(capsys) == compiled + 2


def test_compiled_modules_pass(package: Path, capsys: pytest.CaptureFixture[str]) -> None:
    uncompiled = _uncompiled(capsys)
    for source in package.glob("*.py"):
        py_compile.compile(str(source))
    assert _uncompiled(capsys) == uncompiled - 2


def test_the_check_exits_1_naming_what_is_not_compiled(package: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["compiled_or_not"]) == 1
    assert str(package / "leaf.py") in capsys.readouterr().err


def test_no_module_named_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
