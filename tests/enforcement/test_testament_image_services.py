"""Enforcement: the testament image holds the services the integration tests name, at the versions they name.

The pool's container runs no Docker daemon, so the integration suite there starts Postgres and nats-server as child
processes, from binaries ``docker/testament.Dockerfile`` installs. They stand in for the docker images the tests name
elsewhere: ``threetears.core.testing.fixtures``' default ``PGVECTOR_IMAGE`` (``pgvector/pgvector:<release>-pg<major>``), and each
``nats:<version>-alpine`` a test or fixture pins. A test that pins a nats version the image lacks, or a fixture whose
Postgres major moves without the image, would fail only on the pool, and only once the image is rebuilt; the image is
rebuilt only when its inputs change. So the Dockerfile's pins are held to the tree's here:

- every ``nats:<version>-alpine`` named under ``packages/`` has a sha256-pinned tarball for amd64 and for arm64, and
  ``check-test-services`` checks exactly those versions at build;
- the ``postgresql-<major>`` packages, ``check-test-services``' major and the fixtures' default image agree;
- ``PGVECTOR_IMAGE`` is pinned by tag and digest, and CI's ``postgres`` service runs that same image, so a new
  pgvector arrives by a commit that runs the integration suite on it, never by a re-pull (2026-12-08: the floating
  ``pg16`` tag moved to pgvector 1.0.0 under every run at once);
- ``scripts/check-test-services.sh`` is an ``[image] input`` (it is COPYed, so a change to it must rebuild);
- the services' layers come after the browser layer, so changing them keeps the cached Chromium layer.
"""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_PACKAGES = _REPO_ROOT / "packages"
_DOCKERFILE = _REPO_ROOT / "docker" / "testament.Dockerfile"
_FIXTURES = _REPO_ROOT / "packages" / "core" / "src" / "threetears" / "core" / "testing" / "fixtures.py"
_CI = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
#: an image pinned by release tag and digest: ``pgvector/pgvector:<release>-pg<major>@sha256:<64 hex>``
_PINNED_PGVECTOR = re.compile(r"pgvector/pgvector:\d+\.\d+\.\d+-pg(\d+)@sha256:[0-9a-f]{64}")
_ARCHES = {"amd64", "arm64"}


def _dockerfile() -> str:
    return _DOCKERFILE.read_text(encoding="utf-8")


def _check_invocation() -> tuple[str, list[str]]:
    """The major and nats versions the build's ``check-test-services`` run is given."""
    runs = re.findall(r"^RUN check-test-services (\d+)((?: [0-9.]+)+)$", _dockerfile(), re.M)
    assert len(runs) == 1, f"docker/testament.Dockerfile must run `check-test-services MAJOR VERSION...` once: {runs}"
    major, versions = runs[0]
    return major, versions.split()


def _nats_pins() -> dict[str, set[str]]:
    """Each nats-server version the Dockerfile pins, with the architectures it has a sha256 for."""
    pins: dict[str, set[str]] = {}
    for version, arch in re.findall(r'^\s*"([0-9.]+) (amd64|arm64) [0-9a-f]{64}"', _dockerfile(), re.M):
        pins.setdefault(version, set()).add(arch)
    return pins


def _nats_versions_named(packages: Path = _PACKAGES) -> dict[str, str]:
    """Every ``nats:<version>-alpine`` named in a Python file under ``packages``, with one file naming it.

    A virtual environment there is not read (the sidecar's, once its suite has run): its files are other projects'."""
    named: dict[str, str] = {}
    for path in sorted(packages.glob("**/*.py")):
        if {".venv", "__pycache__"} & set(path.relative_to(packages).parts):
            continue
        for version in re.findall(r"nats:(\d+\.\d+\.\d+)-alpine", path.read_text(encoding="utf-8")):
            named.setdefault(version, str(path.relative_to(packages.parent)))
    return named


def _fixtures_image() -> str:
    """``PGVECTOR_IMAGE``, ``db_image``'s default, as the fixtures module assigns it."""
    tree = ast.parse(_FIXTURES.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "PGVECTOR_IMAGE":
            assert isinstance(node.value, ast.Constant) and isinstance(node.value.value, str), ast.dump(node)
            return node.value.value
    raise AssertionError(f"{_FIXTURES.relative_to(_REPO_ROOT)}: no PGVECTOR_IMAGE")


def _fixtures_default_major() -> str:
    """The Postgres major of ``db_image``'s default, ``PGVECTOR_IMAGE``, pinned by release tag and digest."""
    image = _fixtures_image()
    found = _PINNED_PGVECTOR.fullmatch(image)
    assert found, (
        f"PGVECTOR_IMAGE must name a release tag and its digest, pgvector/pgvector:X.Y.Z-pgN@sha256:...: {image}"
    )
    return found.group(1)


def test_ci_s_postgres_service_runs_the_fixtures_pinned_image() -> None:
    """Flips if CI's integration job runs a Postgres image other than the fixtures' pinned one (a floating tag
    re-pulled under every run, or a pin moved in one place only)."""
    images = re.findall(r"^\s*image:\s*(pgvector/\S+)", _CI.read_text(encoding="utf-8"), re.M)
    assert images == [_fixtures_image()], (images, _fixtures_image())
    assert _fixtures_default_major()


def test_the_tree_names_nats_versions_the_walk_can_see() -> None:
    """The control: the pins the nats tests are known to carry are found, so an empty walk can't pass."""
    assert {"2.14.2", "2.12.6"} <= set(_nats_versions_named())


def test_a_virtual_environment_under_packages_is_not_read(tmp_path: Path) -> None:
    """The sidecar's own environment sits under ``packages/`` once its suite has run, and a library in it is not UTF-8
    (nodriver's ``cdp/network.py``), nor are the versions a library names this tree's to install."""
    library = tmp_path / "packages" / "scrape" / "sidecar" / ".venv" / "lib" / "site-packages" / "library"
    library.mkdir(parents=True)
    (library / "network.py").write_bytes(b"# \xb1 not UTF-8\n")
    (library / "images.py").write_text('IMAGE = "nats:9.9.9-alpine"\n', encoding="utf-8")
    test_file = tmp_path / "packages" / "nats" / "tests" / "test_server.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text('IMAGE = "nats:1.2.3-alpine"\n', encoding="utf-8")
    assert _nats_versions_named(tmp_path / "packages") == {"1.2.3": "packages/nats/tests/test_server.py"}


def test_every_nats_version_the_tests_name_is_in_the_image_for_both_architectures() -> None:
    pins = _nats_pins()
    missing = {version: path for version, path in _nats_versions_named().items() if pins.get(version) != _ARCHES}
    assert not missing, (
        f"nats versions named in the tree with no sha256-pinned tarball for both {sorted(_ARCHES)} in "
        f"docker/testament.Dockerfile: {missing} (pinned: { {v: sorted(a) for v, a in pins.items()} }). Add a "
        '"<version> <arch> <sha256>" line per architecture, from the release\'s SHA256SUMS'
    )


def test_the_build_checks_exactly_the_pinned_nats_versions() -> None:
    _, checked = _check_invocation()
    assert sorted(checked) == sorted(_nats_pins()), (checked, sorted(_nats_pins()))


def test_the_image_s_postgres_major_is_the_fixtures_default() -> None:
    dockerfile = _dockerfile()
    installed = set(re.findall(r"\bpostgresql-(\d+)(?:-pgvector)?\b", dockerfile))
    clients = set(re.findall(r"\bpostgresql-client-(\d+)\b", dockerfile))
    major, _ = _check_invocation()
    default = _fixtures_default_major()
    assert installed == clients == {major} == {default}, (
        f"server packages {sorted(installed)}, client packages {sorted(clients)}, check-test-services {major} and "
        f"the fixtures' default pgvector/pgvector:pg{default} must name one Postgres major"
    )


def test_the_check_script_is_an_image_input_and_runs_at_build() -> None:
    dockerfile = _dockerfile()
    assert "COPY --chmod=0755 scripts/check-test-services.sh /usr/local/bin/check-test-services" in dockerfile
    manifest = tomllib.loads((_REPO_ROOT / ".testament.toml").read_text(encoding="utf-8"))
    assert "scripts/check-test-services.sh" in manifest["image"]["inputs"]


def test_the_services_layers_come_after_the_browser_layer() -> None:
    dockerfile = _dockerfile()
    order = [
        dockerfile.index("playwright install"),
        dockerfile.index("apt.postgresql.org.sh"),
        dockerfile.index("nats-server-v"),
        dockerfile.index("RUN check-test-services"),
        dockerfile.index("RUN useradd"),
    ]
    assert order == sorted(order), "the services' layers go after the playwright layer and before `useradd`"


_SERVICES = _REPO_ROOT / "packages" / "core" / "src" / "threetears" / "core" / "testing" / "services.py"


def _services_yugabyte_version() -> str:
    """``threetears.core.testing.services``' ``_YB_VERSION``, the YugabyteDB release the process-mode cluster is."""
    tree = ast.parse(_SERVICES.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign | ast.Assign):
            targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
            if any(isinstance(t, ast.Name) and t.id == "_YB_VERSION" for t in targets):
                assert isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
                return node.value.value
    raise AssertionError(f"{_SERVICES.relative_to(_REPO_ROOT)} no longer declares _YB_VERSION")


def test_the_image_s_yugabytedb_is_the_one_the_services_start_pinned_by_digest() -> None:
    """The YugabyteDB the pool's YugabyteDB suites start comes from one ``yugabytedb/yugabyte`` image, pinned by the
    multi-arch index's digest (a tag can be pushed again), at the release ``services`` names and the build checks."""
    dockerfile = _dockerfile()
    pins = re.findall(r"^FROM yugabytedb/yugabyte:(\S+)@sha256:[0-9a-f]{64} AS yugabyte$", dockerfile, re.M)
    checked = re.findall(r"^RUN check-test-services --yugabyte (\S+)$", dockerfile, re.M)
    version = _services_yugabyte_version()
    assert pins == [version], f"docker/testament.Dockerfile pins yugabytedb/yugabyte {pins}; services names {version}"
    assert checked == [version], f"the build checks YugabyteDB {checked}; services names {version}"
    assert "COPY --from=yugabyte /home/yugabyte /opt/yugabyte" in dockerfile


def test_the_yugabytedb_layer_comes_after_the_postgres_and_nats_layers() -> None:
    """The largest services layer last among them, so a YugabyteDB move rebuilds only itself and the user."""
    dockerfile = _dockerfile()
    order = [
        dockerfile.index("nats-server-v"),
        dockerfile.index("COPY --from=yugabyte"),
        dockerfile.index("RUN check-test-services --yugabyte"),
        dockerfile.index("RUN useradd"),
    ]
    assert order == sorted(order)
