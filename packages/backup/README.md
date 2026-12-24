# 3tears-backup

Encrypted, grandfather-father-son (GFS) rotated **database backups** to any
`ObjectStore`, with **restore verification** — built on 3tears primitives so it
drops into any 3tears app.

- **Storage-agnostic.** The engine takes an injected `ObjectStore`
  (`3tears-object-store` — S3 is the first driver, filesystem the second) and
  streams the dump through `EncryptedObjectStore`, so a multi-GB dump is
  client-side AES-256-GCM encrypted and never sits whole in memory.
  The store stays the caller's to close; built with `owns_store=True`, the
  engine closes it in `aclose()` (an `S3ObjectStore`'s aiohttp session with it).
  A closed engine raises `EngineClosedError` on any later call.
- **Postgres *and* Yugabyte.** A pluggable `DbDumpDriver` wraps the right dump
  tool; the engine autodetects the target from `version()`.
- **GFS retention.** Keep N daily / weekly / monthly backups; prune the rest.
  Pass `eligible=` (the keys of the backups that passed restore verification;
  a cluster set's key is `str(backup_id)`) to `plan_retention` /
  `apply_retention` and only those are judged: any other backup holds no slot
  and is never pruned, so failed nights cannot push restorable backups out.
  Deleting a failed backup is then your own `delete_backup` / `delete_set`.
  An `eligible=` that matches none of the listed backups (keys in the wrong
  form) logs a WARNING with both counts and a sample key of each.
- **Restore-verified.** Backups are proven by restoring into a throwaway
  temporary database, with an optional hook to spin a stack against it.

Configuration is an injected, frozen `BackupConfig` — construct it however you
like (a `from_env` factory reads `THREETEARS_BACKUP_*` with defaults; most apps
will build it from control-plane settings instead). `from_env` takes the passphrase
as `THREETEARS_BACKUP_PASSPHRASE`, or as a secret reference in
`THREETEARS_BACKUP_PASSPHRASE_REF` (`k8s://backup/passphrase`, resolved by
`threetears.core.security.secret_refs.resolve_secret`), never both. The reference
is resolved once, when `from_env` builds the config, which holds the passphrase
from then on; a `k8s://` reference reads the mount under
`THREETEARS_DATASOURCE_SECRETS_DIR` (`/var/run/secrets/3tears` by default). A
refusal never shows the passphrase, nor a `_REF` value that does not parse as a
reference (it may be the passphrase, pasted into the wrong variable): it gives its
length and form. The dump and restore tools inherit the process environment, so a
raw passphrase there reaches each of them; a `k8s://` reference keeps it out.

No tool is started with a database password on its command line, which any process on
the host can read (`ps`, `/proc/<pid>/cmdline`): the password in a DSN handed to a backup,
verify or restore is taken out of the tool's `--dbname` and given to it as `PGPASSWORD`
(`threetears.backup.conninfo.without_password`), the DSN's own password winning over a
`PGPASSWORD` the environment already holds, as libpq's order has it.
