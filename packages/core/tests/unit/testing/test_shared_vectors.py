"""the shared vectors ship in the ``3tears`` wheel and load from the installed package, by name, in a known format.

What each file's cases say is checked by the test that owns it (``test_item_access.py``, ``test_file_set_clears.py``);
here, that the files reach a consumer: the loader answers every file, a built wheel holds every file byte for byte, and
``python -m threetears.core.testing.shared_vectors`` writes them out and refuses a copy that drifted.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from types import MappingProxyType
from typing import get_args

import pytest

import threetears.core.testing.shared_vectors as shared_vectors
from threetears.core.testing.shared_vectors import VECTORS_FORMATS, VectorsName, load_vectors, vectors_bytes

_REPO = Path(__file__).resolve().parents[5]
_SOURCE = _REPO / "packages" / "core" / "src" / "threetears" / "core" / "testing" / "shared_vectors"
_PACKAGED = "threetears/core/testing/shared_vectors"
_NAMES: tuple[VectorsName, ...] = get_args(VectorsName)


def test_every_file_is_named_and_has_a_format() -> None:
    assert set(_NAMES) == set(VECTORS_FORMATS) == {path.stem for path in _SOURCE.glob("*.json")}


@pytest.mark.parametrize("name", _NAMES)
def test_the_loader_answers_the_source_file(name: VectorsName) -> None:
    shipped = vectors_bytes(name)
    assert shipped == (_SOURCE / f"{name}.json").read_bytes()
    assert shipped.endswith(b"\n")
    loaded = load_vectors(name)
    assert loaded == json.loads(shipped)
    assert loaded["format"] == VECTORS_FORMATS[name]
    assert isinstance(loaded["about"], str) and loaded["about"]


def test_a_name_no_file_has_is_refused() -> None:
    with pytest.raises(ValueError, match="no shared vectors file"):
        vectors_bytes("nope")  # type: ignore[arg-type]


def test_a_format_this_3tears_does_not_read_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        shared_vectors, "VECTORS_FORMATS", MappingProxyType({**VECTORS_FORMATS, "item_access_cases": 2})
    )
    with pytest.raises(ValueError, match="format 1; this 3tears reads 2"):
        load_vectors("item_access_cases")


def _module(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv: this interpreter and the module
        [sys.executable, "-m", "threetears.core.testing.shared_vectors", *args],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.uncacheable("python -m is the front door a consumer's script runs: a second interpreter is the point")
def test_the_module_writes_every_file_and_checks_the_copies(tmp_path: Path) -> None:
    out = tmp_path / "vectors"
    assert _module("write", str(out)).returncode == 0
    assert {path.name: path.read_bytes() for path in out.iterdir()} == {
        f"{name}.json": vectors_bytes(name) for name in _NAMES
    }
    assert _module("check", str(out)).returncode == 0


@pytest.mark.uncacheable("python -m is the front door a consumer's script runs: a second interpreter is the point")
def test_the_check_names_a_copy_that_drifted_or_is_missing(tmp_path: Path) -> None:
    assert _module("write", str(tmp_path), "item_access_cases").returncode == 0
    drifted = tmp_path / "item_access_cases.json"
    drifted.write_bytes(drifted.read_bytes().replace(b'"admitted": true', b'"admitted": false', 1))
    checked = _module("check", str(tmp_path))
    assert checked.returncode == 1
    assert "item_access_cases.json is not the installed 3tears'" in checked.stderr
    assert "file_set_clears_vectors.json is not the installed 3tears'" in checked.stderr
    # one name checks that file alone
    assert _module("check", str(tmp_path), "file_set_clears_vectors").returncode == 1
    assert _module("write", str(tmp_path), "item_access_cases").returncode == 0
    assert _module("check", str(tmp_path), "item_access_cases").returncode == 0


@pytest.mark.uncacheable("building the wheel the release builds is the point")
def test_every_file_reaches_a_built_wheel_inside_the_package(tmp_path: Path) -> None:
    """a wheel built from the workspace root, as the release builds, holds every file at the packaged path, byte for
    byte: a consumer on the released wheel reads what a consumer on the checkout reads."""
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not available, so nothing can be built")
    built = subprocess.run(  # noqa: S603 - fixed argv, repo-local paths
        [uv, "build", "--package", "3tears", "--wheel", "--out-dir", str(tmp_path)],
        capture_output=True,
        text=True,
        cwd=_REPO,
        check=False,
    )
    assert built.returncode == 0, f"the wheel would not build: {built.stderr}"
    (wheel_path,) = tmp_path.glob("*.whl")
    with zipfile.ZipFile(wheel_path) as wheel:
        names = set(wheel.namelist())
        assert f"{_PACKAGED}/__init__.py" in names
        assert f"{_PACKAGED}/__main__.py" in names
        for name in _NAMES:
            assert wheel.read(f"{_PACKAGED}/{name}.json") == vectors_bytes(name), name
