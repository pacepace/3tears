"""Unit tests for :class:`BackupConfig` — injected value object + env factory."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import SecretStr

from threetears.backup.config import BackupConfig
from threetears.core.security.secret_refs import SecretResolutionError


def test_defaults_are_the_aibots_gfs_shape() -> None:
    config = BackupConfig(passphrase=SecretStr("pw"))
    assert (config.retention_daily, config.retention_weekly, config.retention_monthly) == (7, 4, 3)
    assert config.prefix == "backups"
    assert config.allow_delete is False


def test_is_frozen() -> None:
    config = BackupConfig(passphrase=SecretStr("pw"))
    with pytest.raises((AttributeError, TypeError)):
        config.prefix = "elsewhere"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("field", "build"),
    [
        ("retention_daily", lambda: BackupConfig(passphrase=SecretStr("pw"), retention_daily=0)),
        ("retention_weekly", lambda: BackupConfig(passphrase=SecretStr("pw"), retention_weekly=0)),
        ("retention_monthly", lambda: BackupConfig(passphrase=SecretStr("pw"), retention_monthly=0)),
    ],
)
def test_retention_must_be_at_least_one(field: str, build: Callable[[], BackupConfig]) -> None:
    with pytest.raises(ValueError, match=field):
        build()


def test_empty_passphrase_rejected() -> None:
    with pytest.raises(ValueError, match="passphrase"):
        BackupConfig(passphrase=SecretStr(""))


def test_nonpositive_timeout_rejected() -> None:
    with pytest.raises(ValueError, match="dump_timeout"):
        BackupConfig(passphrase=SecretStr("pw"), dump_timeout_seconds=0)


@pytest.mark.parametrize("bad", [0, 1, 3, 1000])
def test_work_factor_must_be_power_of_two_gt_one(bad: int) -> None:
    with pytest.raises(ValueError, match="work_factor"):
        BackupConfig(passphrase=SecretStr("pw"), encryption_work_factor=bad)


def test_work_factor_default_is_deployment_grade() -> None:
    assert BackupConfig(passphrase=SecretStr("pw")).encryption_work_factor == 2**18


def test_from_env_reads_prefixed_vars() -> None:
    env = {
        "THREETEARS_BACKUP_PASSPHRASE": "s3cret",
        "THREETEARS_BACKUP_PREFIX": "ranch-backups",
        "THREETEARS_BACKUP_RETENTION_DAILY": "14",
        "THREETEARS_BACKUP_ALLOW_DELETE": "true",
        "THREETEARS_BACKUP_DUMP_TIMEOUT_SECONDS": "900",
    }
    config = BackupConfig.from_env(env)

    assert config.passphrase.get_secret_value() == "s3cret"
    assert config.prefix == "ranch-backups"
    assert config.retention_daily == 14
    assert config.retention_weekly == 4  # untouched default
    assert config.allow_delete is True
    assert config.dump_timeout_seconds == 900


def test_from_env_requires_passphrase() -> None:
    with pytest.raises(ValueError, match="PASSPHRASE is required"):
        BackupConfig.from_env({})


class TestPassphraseByReference:
    """``THREETEARS_BACKUP_PASSPHRASE_REF`` names the passphrase as a secret reference, so it need not be in the
    environment every dump tool inherits; one of the two variables, never both."""

    def test_the_raw_value_is_the_passphrase(self) -> None:
        config = BackupConfig.from_env({"THREETEARS_BACKUP_PASSPHRASE": "raw-value"})
        assert config.passphrase.get_secret_value() == "raw-value"

    def test_an_env_reference_resolves_to_the_variable_it_names(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("THREETEARS_TEST_BACKUP_PASSPHRASE_HELD", "from-the-reference")
        config = BackupConfig.from_env(
            {"THREETEARS_BACKUP_PASSPHRASE_REF": "env://THREETEARS_TEST_BACKUP_PASSPHRASE_HELD"}
        )
        assert config.passphrase.get_secret_value() == "from-the-reference"

    def test_a_k8s_reference_resolves_to_the_mounted_file(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        (tmp_path / "backup").mkdir()
        (tmp_path / "backup" / "passphrase").write_text("from-the-mount", encoding="utf-8")
        monkeypatch.setenv("THREETEARS_DATASOURCE_SECRETS_DIR", str(tmp_path))
        config = BackupConfig.from_env({"THREETEARS_BACKUP_PASSPHRASE_REF": "k8s://backup/passphrase"})
        assert config.passphrase.get_secret_value() == "from-the-mount"

    def test_both_set_is_refused_naming_neither_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("THREETEARS_TEST_BACKUP_PASSPHRASE_HELD", "the-referenced-value")
        env = {
            "THREETEARS_BACKUP_PASSPHRASE": "the-raw-value",
            "THREETEARS_BACKUP_PASSPHRASE_REF": "env://THREETEARS_TEST_BACKUP_PASSPHRASE_HELD",
        }
        with pytest.raises(ValueError, match="not both") as refused:
            BackupConfig.from_env(env)
        assert "the-raw-value" not in str(refused.value)
        assert "the-referenced-value" not in str(refused.value)

    def test_a_reference_that_does_not_resolve_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("THREETEARS_TEST_BACKUP_PASSPHRASE_UNSET", raising=False)
        with pytest.raises(ValueError, match="THREETEARS_BACKUP_PASSPHRASE_REF did not resolve") as refused:
            BackupConfig.from_env({"THREETEARS_BACKUP_PASSPHRASE_REF": "env://THREETEARS_TEST_BACKUP_PASSPHRASE_UNSET"})
        assert isinstance(refused.value.__cause__, SecretResolutionError)

    @pytest.mark.parametrize(
        "pasted",
        [
            "the-passphrase-pasted-by-mistake",
            "Upper://the-passphrase",
            "nosuchscheme://the-passphrase",
            "env://not a name",
        ],
    )
    def test_a_passphrase_pasted_as_the_reference_is_refused_and_never_shown(
        self, pasted: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """a string in the ``_REF`` variable that is no usable reference may be the passphrase itself: the refusal
        and its WARNING line describe its shape, and neither quotes it."""
        with caplog.at_level("WARNING"), pytest.raises(ValueError, match="did not resolve") as refused:
            BackupConfig.from_env({"THREETEARS_BACKUP_PASSPHRASE_REF": pasted})
        assert "the-passphrase" not in str(refused.value) and "not a name" not in str(refused.value)
        assert f"{len(pasted)} characters" in str(refused.value)
        warned = [record for record in caplog.records if record.levelname == "WARNING"]
        assert warned, "the refusal is logged"
        for record in warned:
            assert "the-passphrase" not in repr(record.__dict__) and "not a name" not in repr(record.__dict__)

    def test_a_reference_to_an_empty_secret_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("THREETEARS_TEST_BACKUP_PASSPHRASE_HELD", "")
        with pytest.raises(ValueError, match="passphrase must not be empty"):
            BackupConfig.from_env({"THREETEARS_BACKUP_PASSPHRASE_REF": "env://THREETEARS_TEST_BACKUP_PASSPHRASE_HELD"})

    def test_neither_set_is_refused_as_before(self) -> None:
        with pytest.raises(ValueError, match="THREETEARS_BACKUP_PASSPHRASE is required"):
            BackupConfig.from_env({"THREETEARS_BACKUP_PREFIX": "backups"})


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1", True), ("true", True), ("YES", True), ("on", True), ("0", False), ("false", False), ("", False)],
)
def test_from_env_bool_parsing(raw: str, expected: bool) -> None:
    config = BackupConfig.from_env({"THREETEARS_BACKUP_PASSPHRASE": "x", "THREETEARS_BACKUP_ALLOW_DELETE": raw})
    assert config.allow_delete is expected


@pytest.mark.parametrize("bad_prefix", ["", "/backups", "backups/", "/backups/"])
def test_invalid_prefix_rejected(bad_prefix: str) -> None:
    # an empty or slash-wrapped prefix produces root-escaping keys on the filesystem backend.
    with pytest.raises(ValueError, match="prefix"):
        BackupConfig(passphrase=SecretStr("pw"), prefix=bad_prefix)


@pytest.mark.parametrize("ok_prefix", ["backups", "ranch/db-backups", "a"])
def test_valid_prefix_accepted(ok_prefix: str) -> None:
    assert BackupConfig(passphrase=SecretStr("pw"), prefix=ok_prefix).prefix == ok_prefix


class TestExcludedDatabasesMustBeNames:
    """a bare str is a tuple of its characters to `in`, so "app" would exclude "a" and "p"."""

    def test_the_default_is_none(self) -> None:
        assert BackupConfig(passphrase=SecretStr("x" * 16)).excluded_databases == ()

    def test_a_list_is_frozen_into_a_tuple(self) -> None:
        config = BackupConfig(passphrase=SecretStr("x" * 16), excluded_databases=["app", "other"])  # type: ignore[arg-type]
        assert config.excluded_databases == ("app", "other")

    @pytest.mark.parametrize("bad", ["app", ("app", 3), {"app"}, None])
    def test_anything_else_is_refused(self, bad: object) -> None:
        with pytest.raises(ValueError, match="excluded_databases must be a tuple"):
            BackupConfig(passphrase=SecretStr("x" * 16), excluded_databases=bad)  # type: ignore[arg-type]
