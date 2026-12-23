"""Injected configuration for the backup engine.

:class:`BackupConfig` is a frozen value object you *pass in* -- the engine never reaches for the
environment itself. Most apps build it from control-plane settings; :meth:`BackupConfig.from_env`
is a convenience that reads ``THREETEARS_BACKUP_*`` with sensible defaults for the simple case.

It is deliberately storage-agnostic: there is no bucket here. The backend is an injected
``ObjectStore`` (which already knows where it writes), so the same config drives an S3 backup or a
filesystem one. What lives here is the encryption passphrase, the key prefix, the GFS retention
counts, and the delete safety switch.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import SecretStr

from threetears.core.security.secret_refs import SecretResolutionError, resolve_secret

__all__ = ["BackupConfig"]

_ENV_PREFIX = "THREETEARS_BACKUP_"
#: the passphrase itself
_PASSPHRASE_ENV = f"{_ENV_PREFIX}PASSPHRASE"
#: a secret reference naming the passphrase (``k8s://backup/passphrase``), resolved by ``resolve_secret``
_PASSPHRASE_REF_ENV = f"{_ENV_PREFIX}PASSPHRASE_REF"


@dataclass(frozen=True, slots=True)
class BackupConfig:
    """Backup engine configuration (injected; never self-loaded).

    :param passphrase: AES-256-GCM encryption passphrase (per-object scrypt-derived key).
    :param prefix: object-key prefix under which backups are written/listed.
    :param retention_daily: number of daily backups to keep (>= 1).
    :param retention_weekly: number of weekly backups to keep (>= 1).
    :param retention_monthly: number of monthly backups to keep (>= 1).
    :param allow_delete: master switch for destructive operations (delete / retention prune).
    :param dump_timeout_seconds: wall-clock ceiling for a dump/restore subprocess (> 0).
    :param encryption_work_factor: scrypt cost N for the per-object key (power of two > 1); the
        default is deployment-grade, lower it only to trade brute-force resistance for speed.
    :param restore_copy_rows_per_transaction: how many rows one bulk COPY may commit at a time
        during a restore. Configurable because the safe value depends on how big the rows are,
        which is a property of the data rather than of this package.
    :param transient_database_prefixes: name prefixes for databases that are THROWAWAY restore
        targets rather than data. A backup that dumps one is backing up a copy of another
        database it already dumped, and paying for it twice; the defaults are the prefixes this
        package and its callers generate.
    :param excluded_databases: databases left out of a cluster backup BY NAME, exactly as named
        (default none). For a database the backup role deliberately may not connect to; each one
        left out is logged at WARNING on every backup, because a set missing a database that is
        still live is not a backup of it.
    :param dump_concurrent_ddl_retries: how many more times one database's dump is taken when the
        dump tool failed because DDL changed the catalog under it (>= 0; 0 never retries).
    :param dump_concurrent_ddl_retry_delay_seconds: pause before the first such retry, doubled
        before each later one (> 0).
    """

    passphrase: SecretStr
    prefix: str = "backups"
    retention_daily: int = 7
    retention_weekly: int = 4
    retention_monthly: int = 3
    allow_delete: bool = False
    dump_timeout_seconds: int = 3600
    encryption_work_factor: int = 2**18
    #: Yugabyte batches COPY by ROW COUNT (`yb_default_copy_from_rows_per_transaction`,
    #: default 20000) with no regard for row size, and a restore of blob-heavy rows then asks
    #: the server to commit a transaction far larger than its inbound RPC buffer, which it
    #: refuses. Measured on a live 3 GB set whose `checkpoints` rows averaged 115 KB and peaked
    #: near 196 KB: 20000 and 1000 both failed under memory pressure, 100 restored cleanly.
    #:
    #: 100 rows is roughly 20 MB even at that worst case, against a tserver read buffer of
    #: about 365 MB shared with every other caller. Raise it for narrow rows if a restore is
    #: too slow; the failure mode of raising it too far is a refused write, not corruption.
    #:
    #: Ignored by drivers whose server has no such knob -- vanilla Postgres among them.
    restore_copy_rows_per_transaction: int = 100
    #: Matched case-sensitively against the start of the database name. The
    #: defaults name the prefixes THIS package (`verify_restore_`) and its
    #: callers (`scratch_restore_`, and `scratch_` broadly) create when they need
    #: somewhere to replay a dump. Excluding them is not an optimisation: a
    #: throwaway restore target is, by construction, a partial copy of a database
    #: the set already contains, and dumping it back into the same set doubles
    #: the storage to preserve nothing.
    transient_database_prefixes: tuple[str, ...] = ("scratch_", "verify_restore_")
    #: Never filled in automatically. A database the role cannot connect to fails its own dump and
    #: is recorded failed in the manifest, which is the honest outcome; leaving one out is a choice
    #: somebody makes and names here, and the backup logs it every time it acts on it.
    excluded_databases: tuple[str, ...] = ()
    #: A dump reads the catalog's list of objects, then asks the server about each one, and DDL
    #: running in the same database between the two -- an agent schema being created on a cold
    #: start, found live -- fails it with "schema with OID N does not exist". Only that database's
    #: dump is taken again, and only on that failure (``cluster.is_concurrent_ddl_failure``).
    #: Three retries over 5 + 10 + 20 seconds outlasts the DDL a cold start runs; a database still
    #: failing after them is recorded as failed, as every other dump failure is. Why the backup
    #: retries rather than taking the database's DDL lock: the ``threetears.backup.cluster``
    #: module docstring.
    dump_concurrent_ddl_retries: int = 3
    dump_concurrent_ddl_retry_delay_seconds: float = 5.0

    def __post_init__(self) -> None:
        if not self.prefix or self.prefix != self.prefix.strip("/"):
            raise ValueError("prefix must be non-empty with no leading/trailing '/'")
        for name in ("retention_daily", "retention_weekly", "retention_monthly"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be >= 1")
        if self.dump_timeout_seconds <= 0:
            raise ValueError("dump_timeout_seconds must be > 0")
        if self.encryption_work_factor <= 1 or (self.encryption_work_factor & (self.encryption_work_factor - 1)) != 0:
            raise ValueError("encryption_work_factor must be a power of two greater than 1")
        if not self.passphrase.get_secret_value():
            raise ValueError("passphrase must not be empty")
        # a bare str is a tuple of its characters to `in`, so ("app") would exclude a database
        # named "a"; a list is accepted and frozen into a tuple, anything else refused.
        excluded = self.excluded_databases
        if isinstance(excluded, list):
            excluded = tuple(excluded)
            object.__setattr__(self, "excluded_databases", excluded)
        if not isinstance(excluded, tuple) or not all(isinstance(name, str) for name in excluded):
            raise ValueError(
                f"excluded_databases must be a tuple (or list) of database names, got {self.excluded_databases!r}"
            )
        if self.dump_concurrent_ddl_retries < 0:
            raise ValueError("dump_concurrent_ddl_retries must be >= 0")
        if self.dump_concurrent_ddl_retry_delay_seconds <= 0:
            raise ValueError("dump_concurrent_ddl_retry_delay_seconds must be > 0")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> BackupConfig:
        """Build a config from ``THREETEARS_BACKUP_*`` variables (defaults fill the rest).

        The passphrase is given one of two ways, never both: ``THREETEARS_BACKUP_PASSPHRASE`` holds it,
        or ``THREETEARS_BACKUP_PASSPHRASE_REF`` names it as a secret reference (``k8s://backup/passphrase``),
        resolved once, here, by :func:`threetears.core.security.secret_refs.resolve_secret`: the config holds
        the resolved value (in a ``SecretStr``) from its construction on, so a rotated secret takes a new
        config. A ``k8s://`` reference reads the mount under ``THREETEARS_DATASOURCE_SECRETS_DIR``
        (``/var/run/secrets/3tears`` by default). Every dump and restore
        tool the engine starts inherits the process environment unless the engine is given ``env``, so a
        raw passphrase in the environment reaches each of them; a ``k8s://`` reference (or an app's own
        scheme) keeps it out. An ``env://NAME`` reference only moves it to ``NAME``, which they inherit too.

        :param env: environment mapping to read (defaults to ``os.environ``). An ``env://`` reference
            resolves from the process environment, as every reference does.
        :raises ValueError: when neither passphrase variable is set, when both are, when the reference
            does not resolve, or a value is invalid. A reference that does not resolve is named in the message
            only once it has parsed as ``scheme://locator`` with a known scheme; a string of another shape is
            described by its length and form, never quoted, since it may be the passphrase itself, pasted into the
            ``_REF`` variable. The passphrase is never in a message.
        """
        source = os.environ if env is None else env
        return cls(
            passphrase=_passphrase(source),
            prefix=source.get(f"{_ENV_PREFIX}PREFIX", "backups"),
            retention_daily=_int(source, "RETENTION_DAILY", 7),
            retention_weekly=_int(source, "RETENTION_WEEKLY", 4),
            retention_monthly=_int(source, "RETENTION_MONTHLY", 3),
            allow_delete=_bool(source, "ALLOW_DELETE", default=False),
            dump_timeout_seconds=_int(source, "DUMP_TIMEOUT_SECONDS", 3600),
            encryption_work_factor=_int(source, "ENCRYPTION_WORK_FACTOR", 2**18),
            dump_concurrent_ddl_retries=_int(source, "DUMP_CONCURRENT_DDL_RETRIES", 3),
            dump_concurrent_ddl_retry_delay_seconds=_float(source, "DUMP_CONCURRENT_DDL_RETRY_DELAY_SECONDS", 5.0),
        )


def _passphrase(source: Mapping[str, str]) -> SecretStr:
    """The passphrase ``source`` gives: its raw value, or the secret its reference names.

    :param source: the environment mapping to read
    :ptype source: Mapping[str, str]
    :return: the passphrase
    :rtype: SecretStr
    :raises ValueError: when neither variable is set, both are, or the reference does not resolve
    """
    raw = source.get(_PASSPHRASE_ENV)
    ref = source.get(_PASSPHRASE_REF_ENV)
    if raw and ref:
        raise ValueError(f"set {_PASSPHRASE_ENV} or {_PASSPHRASE_REF_ENV}, not both")
    if ref:
        try:
            return resolve_secret(ref)
        except SecretResolutionError as exc:
            # secret_refs names a parsed reference and only the shape of an unparsed one, never a value
            raise ValueError(f"{_PASSPHRASE_REF_ENV} did not resolve: {exc}") from exc
    if not raw:
        raise ValueError(f"{_PASSPHRASE_ENV} is required, or {_PASSPHRASE_REF_ENV} naming it")
    return SecretStr(raw)


def _int(source: Mapping[str, str], suffix: str, default: int) -> int:
    raw = source.get(f"{_ENV_PREFIX}{suffix}")
    return default if raw is None else int(raw)


def _float(source: Mapping[str, str], suffix: str, default: float) -> float:
    raw = source.get(f"{_ENV_PREFIX}{suffix}")
    return default if raw is None else float(raw)


def _bool(source: Mapping[str, str], suffix: str, *, default: bool) -> bool:
    raw = source.get(f"{_ENV_PREFIX}{suffix}")
    return default if raw is None else raw.strip().lower() in {"1", "true", "yes", "on"}
