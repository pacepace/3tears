"""agent.yaml-facing datasource configuration model + per-driver connection configs.

:class:`DatasourceConfig` is the developer-facing pydantic shape every
agent.yaml ``datasources:`` block validates against. it is framework-
level (not Hub-specific): future 3tears products consume the same
model so the developer-facing config shape stays consistent.

Hub admin DTOs (``DataSourceCreateRequest``, ``DataSourceResponse``,
etc.) explicitly STAY in Hub (``3tears/hub/datasources/hub_api.py``)
because they're API contracts, not framework primitives. only the
agent-yaml shape lives here.

per-driver :class:`ConnectionConfig` members (added in
``datasource-task-08``):

- :class:`PostgresConnectionConfig` -- standard postgres backend; uses
  the asyncpg driver, asyncpg-flavored pool sizing.
- :class:`YugabyteConnectionConfig` -- shape-identical to postgres
  (same asyncpg driver) with the enum kept distinct so operators see
  which backend they target.
- :class:`RedshiftConnectionConfig` -- AWS Redshift via the
  ``redshift-connector`` lib; bounded executor + small connection
  cache instead of an asyncpg pool.
- :class:`SnowflakeConnectionConfig` -- Snowflake via the
  ``snowflake-connector-python`` lib (driver implementation lands as
  a stub in shard 12, full impl tracked separately).
- :class:`BigQueryConnectionConfig` -- BigQuery via
  ``google-cloud-bigquery`` (stateless HTTPS; stub in shard 12).
- :class:`BorrowedPoolConnectionConfig` -- a schema in Hub's L3, read
  through Hub's own pool (the factory's ``hub_l3_pool=`` kwarg) with no
  external connection identity; its class docstring names its uses.

``ConnectionConfig`` itself is the discriminated union keyed on
``datasource_type``; pydantic routes incoming dicts to the right
member via the canonical pattern documented in
``packages/langgraph/src/threetears/langgraph/streaming.py``.

field-naming discipline (documented for the next contributor):

- ``password_ref`` and similar ``*_ref`` fields carry a
  ``scheme://locator`` secret REFERENCE (e.g. ``env://PG_PASSWORD``,
  ``k8s://central-reporting/password``), not the secret value itself.
  they are typed ``str``. drivers resolve the reference via
  :meth:`resolve_password` (or :meth:`resolve_credentials_json` for
  BigQuery) which dispatches to the backend in
  :mod:`threetears.datasources.secrets` and returns :class:`SecretStr`.
  the secret value is only ever held inside a ``SecretStr`` and
  unwrapped at the last possible moment when handed to the backend lib.
- fields that hold *resolved* secrets (none today; concrete drivers
  may add them when they cache a connection) MUST be typed
  :class:`SecretStr`. an enforcement test
  (``tests/enforcement/test_secrets_typed.py``) catches drift.
- pool sizing / executor sizing / timeout fields MUST have an
  explicit default with a ``Field(default=N, description="...")``
  docstring. concrete drivers may NOT inline literals for these
  kwargs; the enforcement test
  (``tests/enforcement/test_no_hardcoded_pool_params.py``) catches
  drift in ``drivers/``.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

from threetears.core.config import DEFAULT_POOL_CONNECT_TIMEOUT_SECONDS, DEFAULT_POOL_STARTUP_TIMEOUT_SECONDS
from threetears.datasources.export import ExportConfig
from threetears.datasources.geo_config import GeoConfig
from threetears.datasources.entities import DataSourceAccessMode, DataSourceType
from threetears.datasources.secrets import resolve_secret, validate_ref

__all__ = [
    "BorrowedPoolConnectionConfig",
    "BigQueryConnectionConfig",
    "ConnectionConfig",
    "DatasourceConfig",
    "PostgresConnectionConfig",
    "RedshiftConnectionConfig",
    "SnowflakeConnectionConfig",
    "YugabyteConnectionConfig",
]


# valid access mode values, DERIVED from
# :class:`threetears.datasources.entities.DataSourceAccessMode` -- the one
# authority for the value set.
#
# this used to be a literal set mirrored by hand, kept apart so the
# validator would not "pull the enum module at validation time" -- but this
# module already imports :mod:`threetears.datasources.entities`, so the
# separation bought nothing and the two copies drifted: a parity test once
# caught ``publish`` carried by the enum and missing here. deriving it ends
# the drift by construction; ``tests/unit/test_entities.py`` pins the
# behaviour at ``DatasourceConfig``, the gate that consumes it.
#
# ``build`` is a FOURTH value and ``publish`` a FIFTH. neither is a
# composition: there is no ``readwritebuild``, and the publisher OWNS the
# release schema, which is not a privilege another identity can be granted.
# see :class:`DataSourceAccessMode` for why.
_VALID_ACCESS_MODES = frozenset(mode.value for mode in DataSourceAccessMode)

# credential resolution lives in :mod:`threetears.datasources.secrets`.
# config carries a ``scheme://locator`` reference (``password_ref`` /
# ``credentials_json_ref``); the value is resolved at use time via
# :func:`resolve_secret`. field validators call :func:`validate_ref`
# so a malformed reference fails at config-load, not at first query.


# ---------------------------------------------------------------------------
# Per-driver ConnectionConfig members
# ---------------------------------------------------------------------------


#: model config every per-driver connection config carries.
#:
#: ``extra="forbid"`` for the same reason :class:`DatasourceConfig` carries
#: it one level up, and the rule has to hold at BOTH levels or it holds at
#: neither: the parent refused ``acccess_mode`` while the nested member
#: happily dropped ``query_timeout_secondz``, so the whole pool-sizing and
#: timeout surface -- the fields an operator derives from a warehouse
#: CONNECTION LIMIT and a replica count -- was silently revertible to a
#: library default by one transposed character. a build row declaring
#: ``query_timeout_seconds: 14400`` became a 300-second statement timeout
#: with the file on disk still reading 14400.
#:
#: refusal (rather than the tolerate-and-report policy the relations wire
#: uses) is right here because tolerating a key it does not know would let a
#: reader run without a setting someone chose -- the same silent revert, one
#: release apart.
#:
#: an older reader does exist: a consumer that stores a config and is rolled
#: back to an earlier release reads what the newer one wrote. so STORE ONLY
#: THE FIELDS THAT WERE SET -- ``model_dump_json(exclude_unset=True)`` -- never
#: the full dump, which writes every default, including fields the earlier
#: release does not declare, and makes every row it touched unreadable after a
#: rollback. stored that way, an earlier release refuses only a config that
#: deliberately uses a setting it cannot honour. ``exclude_defaults`` is not a
#: substitute: it drops an explicit choice that happens to equal today's
#: default, so that choice moves silently when the default does -- and on a
#: Redshift config it can change the value at once: an explicit
#: ``connection_cache_size`` equal to its default is dropped, then re-derived
#: from ``executor_max_workers`` on read, a different value whenever the
#: worker count is not its own default. a value a validator derives counts as
#: set and is stored.
# hide_input_in_errors: a ``*_ref`` field refused as no reference may hold the secret itself, pasted where its
# reference belongs, and pydantic's ValidationError would print it as ``input_value``
_CONNECTION_CONFIG = ConfigDict(populate_by_name=True, extra="forbid", hide_input_in_errors=True)


class PostgresConnectionConfig(BaseModel):
    """postgres backend connection config.

    drives the :class:`AsyncpgDriver` for standard PostgreSQL targets.
    asyncpg's pool semantics map directly: ``pool_min_size`` and
    ``pool_max_size`` bound the connection pool, ``command_timeout_seconds``
    caps any single query.

    :param datasource_type: discriminator; must be ``DataSourceType.POSTGRES``
    :param host: postgres host name or IP
    :param port: postgres port (default 5432)
    :param database: database name to connect to
    :param username: postgres user
    :param password_ref: secret reference (scheme://locator, NOT the
        secret itself; drivers resolve via :meth:`resolve_password`)
    :param pool_min_size: asyncpg pool floor; min open connections per
        driver instance. trade-off: lower = lighter idle footprint;
        higher = no warm-up cost on first query
    :param pool_max_size: asyncpg pool ceiling. trade-off: lower =
        less warehouse load + slower under burst; higher = faster
        bursts + more warehouse-side connections
    :param command_timeout_seconds: per-query asyncpg timeout. trade-off:
        too low = innocent slow queries get cancelled; too high = a
        runaway query holds a connection for the duration
    :param connect_timeout_seconds: bound on one login while the pool
        opens a connection. trade-off: too low = a slow but healthy
        login fails; too high = a backend that never answers holds the
        pool start that long
    :param pool_startup_timeout_seconds: the least time the pool start
        may take before it fails; the driver allows more when
        ``pool_min_size`` logins, which run one at a time, need it
    """

    model_config = _CONNECTION_CONFIG

    datasource_type: Literal[DataSourceType.POSTGRES]
    host: str
    port: int = Field(default=5432, description="postgres port")
    database: str
    username: str | None = Field(
        default=None,
        description="postgres user; None falls back to the connection's default user",
    )
    password_ref: str | None = Field(
        default=None,
        description="secret reference (scheme://locator, e.g. 'env://PG_PASSWORD') "
        "for the postgres password; None for local dev / trust-auth setups where "
        "no password is required",
    )
    pool_min_size: int = Field(
        default=1,
        description="asyncpg pool floor; lower=lighter idle, higher=no warm-up cost on first query",
    )
    pool_max_size: int = Field(
        default=5,
        description="asyncpg pool ceiling; lower=less warehouse load, higher=faster bursts",
    )
    command_timeout_seconds: int = Field(
        default=120,
        description="per-query asyncpg timeout; balances slow-but-valid queries vs runaway protection",
    )
    connect_timeout_seconds: float = Field(
        default=DEFAULT_POOL_CONNECT_TIMEOUT_SECONDS,
        gt=0,
        description="seconds one login may take while the pool opens a connection -- the TCP connect, "
        "TLS and authentication together -- before it fails; lower=a backend that never answers costs "
        "less of the pool start, higher=a slow but healthy login still fits",
    )
    pool_startup_timeout_seconds: float = Field(
        default=DEFAULT_POOL_STARTUP_TIMEOUT_SECONDS,
        gt=0,
        description="the least time the pool start may take before it fails. the driver allows more "
        "when it must: its logins run one at a time, so it gives a pool of pool_min_size connections "
        "connect_timeout_seconds for each login plus one more whenever that is longer",
    )
    allowed_schemas: list[str] = Field(
        default_factory=list,
        description="schemas to set on the connection's ``search_path`` at open "
        "time so agents do not have to qualify table names in SQL. typically "
        "threaded from the higher-level ``DatasourceConfig.schemas`` at driver "
        'construction time. empty list means "do not issue a SET search_path; '
        "the backend's default applies\".",
    )

    @field_validator("password_ref")
    @classmethod
    def password_ref_must_be_valid(cls, value: str | None) -> str | None:
        return value if value is None else validate_ref(value)

    def resolve_password(self) -> SecretStr:
        """resolve ``password_ref`` to a :class:`SecretStr` at use time.

        :return: ``SecretStr`` wrapping the resolved password
        :rtype: SecretStr
        :raises ValueError: if ``password_ref`` is None (no credential
            configured) or the reference cannot be resolved
        """
        if self.password_ref is None:
            raise ValueError(
                "password_ref is None; no credential configured for this "
                "datasource. set password_ref (e.g. env://PG_PASSWORD) in "
                "the datasource's connection_config."
            )
        return resolve_secret(self.password_ref)


class YugabyteConnectionConfig(BaseModel):
    """YugabyteDB connection config.

    shape-identical to :class:`PostgresConnectionConfig` (the asyncpg
    driver handles both). keeps a distinct discriminator so operators
    can see which backend a datasource targets. default port is
    YugabyteDB's pgwire-compatible 5433.
    """

    model_config = _CONNECTION_CONFIG

    datasource_type: Literal[DataSourceType.YUGABYTE]
    host: str
    port: int = Field(default=5433, description="yugabyte pgwire port")
    database: str
    username: str | None = Field(
        default=None,
        description="yugabyte user; None falls back to the connection's default user",
    )
    password_ref: str | None = Field(
        default=None,
        description="secret reference (scheme://locator, e.g. 'env://YB_PASSWORD') "
        "for the yugabyte password; None for local dev / trust-auth setups where "
        "no password is required",
    )
    pool_min_size: int = Field(
        default=1,
        description="asyncpg pool floor; lower=lighter idle, higher=no warm-up cost on first query",
    )
    pool_max_size: int = Field(
        default=5,
        description="asyncpg pool ceiling; lower=less warehouse load, higher=faster bursts",
    )
    command_timeout_seconds: int = Field(
        default=120,
        description="per-query asyncpg timeout; balances slow-but-valid queries vs runaway protection",
    )
    connect_timeout_seconds: float = Field(
        default=DEFAULT_POOL_CONNECT_TIMEOUT_SECONDS,
        gt=0,
        description="seconds one login may take while the pool opens a connection -- the TCP connect, "
        "TLS and authentication together -- before it fails; lower=a backend that never answers costs "
        "less of the pool start, higher=a slow but healthy login still fits",
    )
    pool_startup_timeout_seconds: float = Field(
        default=DEFAULT_POOL_STARTUP_TIMEOUT_SECONDS,
        gt=0,
        description="the least time the pool start may take before it fails. the driver allows more "
        "when it must: its logins run one at a time, so it gives a pool of pool_min_size connections "
        "connect_timeout_seconds for each login plus one more whenever that is longer",
    )
    allowed_schemas: list[str] = Field(
        default_factory=list,
        description="schemas to set on the connection's ``search_path`` at open "
        "time so agents do not have to qualify table names in SQL. typically "
        "threaded from the higher-level ``DatasourceConfig.schemas`` at driver "
        'construction time. empty list means "do not issue a SET search_path; '
        "the backend's default applies\".",
    )

    @field_validator("password_ref")
    @classmethod
    def password_ref_must_be_valid(cls, value: str | None) -> str | None:
        return value if value is None else validate_ref(value)

    def resolve_password(self) -> SecretStr:
        """resolve ``password_ref`` to a :class:`SecretStr` at use time.

        :raises ValueError: if ``password_ref`` is None or the reference
            cannot be resolved
        """
        if self.password_ref is None:
            raise ValueError(
                "password_ref is None; no credential configured for this "
                "datasource. set password_ref (e.g. env://YB_PASSWORD) in "
                "the datasource's connection_config."
            )
        return resolve_secret(self.password_ref)


class RedshiftConnectionConfig(BaseModel):
    """Amazon Redshift connection config.

    drives the :class:`RedshiftDriver` (shard 11). Redshift's pg-protocol
    quirks make ``asyncpg`` unusable against ``information_schema.columns``
    in practice; the driver uses the AWS ``redshift-connector`` lib
    behind a bounded ``ThreadPoolExecutor`` + small connection cache
    (Redshift TLS+auth takes 1-3s/connection).

    the driver caps simultaneously-open connections via an
    :class:`asyncio.Semaphore` sized to :attr:`connection_cache_size`: a
    concurrent caller past that bound WAITS for a connection to free rather than
    opening a fresh one that would exceed the Redshift user's ``CONNECTION
    LIMIT``. the warm-connection deque (same size) then reuses those bounded
    connections across queries so the handshake is paid rarely. NB the semaphore
    caps ONE driver instance; the fleet-wide total open for a user is
    ``hub_replicas x connection_cache_size``, so set the user's ``CONNECTION
    LIMIT`` >= replica count x this value. :attr:`executor_max_workers` (which
    :attr:`connection_cache_size` defaults to, keeping them equal) is a separate
    bound on concurrent bridge WORK, not on open connections.

    :param datasource_type: discriminator; must be ``DataSourceType.REDSHIFT``
    :param host: Redshift cluster endpoint
    :param port: Redshift cluster port (default 5439)
    :param database: database name
    :param username: redshift user
    :param password_ref: secret reference (scheme://locator) for the password
    :param sslmode: TLS verification mode for ``redshift_connector.connect``
        (``verify-ca`` default, or ``verify-full`` for proxy-fronted clusters
        such as Satori that reject ``verify-ca`` mid-handshake)
    :param executor_max_workers: bounded ThreadPoolExecutor size (via
        ``AsyncSyncBridge``). trade-off: lower = serialises queries
        more, less Redshift WLM pressure; higher = more concurrent
        bridge threads + more WLM slots in use
    :param connection_cache_size: keep this many warm
        ``redshift_connector.Connection`` objects per driver. trade-off:
        lower = cold-start TLS cost on most queries; higher = more
        idle Redshift sessions held
    :param query_timeout_seconds: Redshift-side ``statement_timeout``
        (in ms server-side; driver converts), applied at connection open
        as the connection-level ceiling. per-statement overrides are
        passed to ``fetch`` / ``execute`` as ``timeout_seconds=`` and sit
        below it. trade-off: same as ``command_timeout_seconds`` above
    :param connect_timeout_seconds: bound on each network wait during a login
        (not a total deadline; DNS is outside it). logins with one credential
        wait their turn, so an unbounded hung login would stall the rest;
        lifted from the socket once the connection is open
    :param export: where the datasource's exports go; None, it cannot export
    """

    model_config = _CONNECTION_CONFIG

    datasource_type: Literal[DataSourceType.REDSHIFT]
    host: str
    port: int = Field(default=5439, description="redshift cluster port")
    database: str
    username: str | None = Field(
        default=None,
        description="redshift user; required for production but None is accepted "
        "so the discriminated-union shape mirrors PostgresConnectionConfig",
    )
    password_ref: str | None = Field(
        default=None,
        description="secret reference (scheme://locator, e.g. 'env://REDSHIFT_PASSWORD') "
        "for the redshift password; None during local fixtures only — drivers raise "
        "at use time",
    )
    sslmode: Literal["verify-ca", "verify-full"] = Field(
        default="verify-ca",
        description="TLS verification mode passed to redshift_connector.connect. "
        "redshift_connector supports only 'verify-ca' (the default, matching the lib) "
        "and 'verify-full'. A cluster fronted by a TLS-terminating proxy (e.g. Satori) "
        "can require 'verify-full' to complete the handshake — 'verify-ca' fails there "
        "mid-handshake with a broken pipe — so the mode must be configurable per "
        "datasource rather than hardcoded to the library default.",
    )
    executor_max_workers: int = Field(
        default=5,
        description="bounded ThreadPoolExecutor size for the async-sync bridge; caps "
        "concurrent bridge WORK (in-thread query execution), NOT the count of open "
        "connections -- that cap is connection_cache_size (via the driver's "
        "acquisition semaphore). keep >= connection_cache_size so checked-out "
        "connections are not starved of worker threads",
    )
    connection_cache_size: int = Field(
        default=5,
        description="the per-driver cap on simultaneously-OPEN redshift connections, "
        "enforced by an asyncio.Semaphore, AND the warm-connection deque size. "
        "defaults to executor_max_workers when not set (see validator). MUST be <= the "
        "Redshift user's CONNECTION LIMIT divided by the hub replica count (each "
        "replica holds its own driver), else concurrent callers across replicas exceed "
        "the limit and fail with 'too many connections'",
    )
    query_timeout_seconds: int = Field(
        default=300,
        description="redshift statement_timeout, applied once at connection open. this is the "
        "connection-level CEILING, not the value every statement runs under: a caller passes "
        "timeout_seconds= to fetch or execute for a per-statement override below it, applied as "
        "SET LOCAL and reset on release so it cannot leak to the next borrower of a cached "
        "connection. the default suits interactive reads, where the rule is that the warehouse "
        "kills a query whose caller has gone away. a build datasource inverts that -- no caller "
        "waits on it and the pod does not stop an abandoned call -- so it carries a ceiling "
        "sized to the longest legitimate statement instead",
    )
    connect_timeout_seconds: int = Field(
        default=30,
        gt=0,
        description="seconds any one network wait during a login -- the TCP connect, the TLS "
        "handshake, each authentication exchange -- may take before the login fails. a bound on "
        "each wait, not a total deadline, and it does not cover DNS resolution. every login with "
        "one credential waits its turn behind the one in flight, so a login that hung with no "
        "bound would stall every other login with that credential in the process. applied to the "
        "login only: the driver lifts it from the socket once the connection is open, so a "
        "statement may still run as long as query_timeout_seconds allows",
    )
    tcp_keepalive: bool = Field(
        default=True,
        description="enable SO_KEEPALIVE on the redshift_connector socket. redshift_connector "
        "already defaults this ON, but at the system-default keepalive idle (~2h), so on its "
        "own it does NOT rescue a mid-query half-dead socket in any useful window -- the "
        "idle/interval/count below make it aggressive.",
    )
    tcp_keepalive_idle_seconds: int = Field(
        default=30,
        description="seconds an established connection may sit idle (no bytes -- e.g. a worker "
        "blocked awaiting a query result on a silently-dropped socket) before the OS sends its "
        "first keepalive probe. tuned low (vs the ~2h system default) so a wedged in-flight "
        "query surfaces as a socket error rather than blocking a bridge worker forever in a "
        "native SSL read -- which the async / statement timeouts ABOVE the driver cannot cancel.",
    )
    tcp_keepalive_interval_seconds: int = Field(
        default=10,
        description="seconds between individual keepalive probes once the idle threshold is crossed.",
    )
    tcp_keepalive_count: int = Field(
        default=3,
        description="unacknowledged keepalive probes before the OS marks the socket dead and fails "
        "the blocked read. detection time is ~ idle + count*interval, but never shorter than "
        "query_timeout_seconds: the driver raises the count (past 127, the interval) until it "
        "reaches that ceiling, because a path that answers no probe (Docker Desktop's VM "
        "network) otherwise turns this window into a statement timeout.",
    )
    allowed_schemas: list[str] = Field(
        default_factory=list,
        description="schemas to set on the connection's ``search_path`` at open "
        "time so agents do not have to qualify table names in SQL. typically "
        "threaded from the higher-level ``DatasourceConfig.schemas`` at driver "
        'construction time. empty list means "do not issue a SET search_path; '
        "the backend's default applies\". order is preserved (matches the "
        "Redshift / Postgres precedence semantics: leftmost schema wins on "
        "unqualified-name resolution).",
    )
    export: ExportConfig | None = Field(
        default=None,
        description="where this datasource's exports go (bucket, key prefix, the role Redshift writes as). "
        "absent, the datasource cannot export: every export is refused and readers page through the "
        "query rail. an export is an UNLOAD of a SELECT the read rail would run, to a destination "
        "under this prefix (threetears.datasources.export)",
    )

    @field_validator("password_ref")
    @classmethod
    def password_ref_must_be_valid(cls, value: str | None) -> str | None:
        return value if value is None else validate_ref(value)

    @model_validator(mode="after")
    def _cache_defaults_to_workers(self) -> "RedshiftConnectionConfig":
        """default ``connection_cache_size`` to ``executor_max_workers`` when unset.

        a cache smaller than the worker count forces a fresh connection open on
        every concurrent query past the cache -- which overshoots a tight per-user
        Redshift ``CONNECTION LIMIT`` and fails with "too many connections". keeping
        cache == workers (both sized to the user's limit) makes the warm-connection
        deque behave as a proper bounded pool: concurrent queries reuse warm
        connections, and a query past the bound queues on the executor instead of
        opening a doomed connection. set ``connection_cache_size`` explicitly to
        diverge from ``executor_max_workers``.

        :return: self, with ``connection_cache_size`` aligned to workers when unset
        :rtype: RedshiftConnectionConfig
        """
        if "connection_cache_size" not in self.model_fields_set:
            self.connection_cache_size = self.executor_max_workers
        return self

    def resolve_password(self) -> SecretStr:
        """resolve ``password_ref`` to a :class:`SecretStr` at use time.

        :raises ValueError: if ``password_ref`` is None or the reference
            cannot be resolved
        """
        if self.password_ref is None:
            raise ValueError(
                "password_ref is None; no credential configured for this "
                "datasource. set password_ref (e.g. env://REDSHIFT_PASSWORD) "
                "in the datasource's connection_config."
            )
        return resolve_secret(self.password_ref)


class SnowflakeConnectionConfig(BaseModel):
    """Snowflake connection config.

    drives the :class:`SnowflakeDriver` stub today (shard 12); full
    implementation tracked separately. uses
    ``snowflake-connector-python`` behind the same ``AsyncSyncBridge``
    pattern as Redshift.

    :param datasource_type: discriminator; must be ``DataSourceType.SNOWFLAKE``
    :param account: Snowflake account identifier (no .snowflakecomputing.com suffix)
    :param warehouse: virtual warehouse name to query against
    :param user: snowflake user
    :param password_ref: secret reference (scheme://locator) for the password
    :param role: optional snowflake role; None uses the user's default
    :param pool_size: warm connection pool size; Snowflake auth is
        expensive so a small pool amortises it
    :param query_timeout_seconds: per-query timeout (Snowflake-side)
    """

    model_config = _CONNECTION_CONFIG

    datasource_type: Literal[DataSourceType.SNOWFLAKE]
    account: str
    warehouse: str
    user: str
    password_ref: str = Field(
        description="secret reference (scheme://locator, e.g. 'env://SNOWFLAKE_PASSWORD') "
        "for the snowflake password (NOT the secret itself)",
    )
    role: str | None = Field(
        default=None,
        description="optional snowflake role; None uses user default",
    )
    pool_size: int = Field(
        default=5,
        description="warm snowflake connections kept per driver",
    )
    query_timeout_seconds: int = Field(
        default=300,
        description="snowflake-side per-query timeout",
    )

    @field_validator("password_ref")
    @classmethod
    def password_ref_must_be_valid(cls, value: str) -> str:
        return validate_ref(value)

    def resolve_password(self) -> SecretStr:
        """resolve ``password_ref`` to a :class:`SecretStr` at use time."""
        return resolve_secret(self.password_ref)


class BigQueryConnectionConfig(BaseModel):
    """Google BigQuery connection config.

    drives the :class:`BigQueryDriver` stub today (shard 12); full
    implementation tracked separately. BigQuery is stateless HTTPS via
    ``google-cloud-bigquery`` — no pool needed, just one
    ``bigquery.Client`` per driver. async-sync bridge wraps the sync
    REST calls.

    :param datasource_type: discriminator; must be ``DataSourceType.BIGQUERY``
    :param project_id: GCP project hosting the BigQuery datasets
    :param credentials_json_ref: secret reference (scheme://locator) for
        the service-account JSON blob. resolved via
        :meth:`resolve_credentials_json` at use time so the blob never
        lives in a ``str`` variable that could leak into logs.
    :param executor_max_workers: bounded ThreadPoolExecutor size for
        wrapping the sync ``google-cloud-bigquery`` REST calls
    :param query_timeout_seconds: ``QueryJobConfig.job_timeout_ms``
        ceiling (driver converts seconds -> ms)
    """

    model_config = _CONNECTION_CONFIG

    datasource_type: Literal[DataSourceType.BIGQUERY]
    project_id: str
    credentials_json_ref: str = Field(
        description="secret reference (scheme://locator, e.g. 'env://GCP_SA_JSON') "
        "for the GCP service-account JSON blob (NOT the secret itself)",
    )
    executor_max_workers: int = Field(
        default=10,
        description="bounded ThreadPoolExecutor size for the async-sync bridge",
    )
    query_timeout_seconds: int = Field(
        default=300,
        description="BigQuery job_timeout_ms upper bound (driver converts s -> ms)",
    )

    @field_validator("credentials_json_ref")
    @classmethod
    def credentials_json_ref_must_be_valid(cls, value: str) -> str:
        return validate_ref(value)

    def resolve_credentials_json(self) -> SecretStr:
        """resolve ``credentials_json_ref`` to a :class:`SecretStr` at use time."""
        return resolve_secret(self.credentials_json_ref)


class BorrowedPoolConnectionConfig(BaseModel):
    """a schema in Hub's L3, read through Hub's own pool rather than a connection of its own.

    carries no external connection identity because the driver BORROWS Hub's
    L3 pool (the same yugabyte cluster that backs the Hub itself), scoped to
    one schema; Hub-coupled by construction. two uses: an agent's tables
    (data-task-01), behind an ``agent_internal`` datasource row, and a tool
    pod's platform geography layers, read for tiles with no datasource row at
    all. the discriminator stays ``AGENT_INTERNAL``, the datasource type whose
    rows carry this config.

    :param datasource_type: discriminator; must be ``DataSourceType.AGENT_INTERNAL``
    :param schema_name: the schema in Hub's L3 the tables live in: an agent's
        ``agent_<hex>`` (immutable per the v056 db constraint) or a tool pod's
        provider space ``ns_<hex>``
    """

    model_config = _CONNECTION_CONFIG

    datasource_type: Literal[DataSourceType.AGENT_INTERNAL]
    schema_name: str = Field(
        description="the schema in Hub's L3 holding the tables: an agent's agent_<hex> or a provider space's ns_<hex>",
    )


# ---------------------------------------------------------------------------
# Discriminated union
# ---------------------------------------------------------------------------


#: per-driver connection-config discriminated union keyed on ``datasource_type``.
#:
#: pydantic dispatches incoming dicts to the right member based on the
#: ``datasource_type`` field; mistyped values raise a ``ValidationError``
#: that names the union's valid members. canonical 3tears precedent:
#: ``packages/langgraph/src/threetears/langgraph/streaming.py``.
ConnectionConfig = Annotated[
    PostgresConnectionConfig
    | YugabyteConnectionConfig
    | RedshiftConnectionConfig
    | SnowflakeConnectionConfig
    | BigQueryConnectionConfig
    | BorrowedPoolConnectionConfig,
    Field(discriminator="datasource_type"),
]


# ---------------------------------------------------------------------------
# Agent.yaml-facing DatasourceConfig
# ---------------------------------------------------------------------------


class DatasourceConfig(BaseModel):
    """configuration for a single declared data source.

    one model serves two surfaces post-``datasource-task-05``:

    1. **definition shape** (``3tears datasource apply -f <file>``
       and the legacy / deprecated inline-in-``agent.yaml``
       pattern). carries the full connection identity:

       .. code-block:: yaml

           - name: central-reporting
             access_mode: read
             schemas: [reporting_prod]
             connection_config:
               datasource_type: redshift
               host: cluster.region.redshift.amazonaws.com
               port: 5439
               database: analytics
               username: ots_user
               password_ref: env://OTS_REDSHIFT_PASSWORD

    2. **reference shape** (canonical in ``agent.yaml``
       post-``datasource-task-05``). identity-only; the connection
       config lives in a sibling ``datasources/<name>.yaml`` applied
       via ``3tears datasource apply``:

       .. code-block:: yaml

           - name: central-reporting
             access_mode: read

    the model accepts both by making ``connection_config`` optional.
    ``schemas`` is also optional in both shapes (empty means "all
    schemas the warehouse account can see").

    the post-shard-01 deprecation predicate (
    :func:`3tears_agents.devx.datasource_provision._has_inline_connection_config`
    ) keys off ``connection_config is not None`` -- a populated
    inline block in ``agent.yaml`` triggers a one-shot
    ``DeprecationWarning`` pointing at the new CLI; the reference
    shape stays silent.

    :param name: human-readable name for this data source
    :ptype name: str
    :param access_mode: tool registration mode (read / write / readwrite /
        build / publish). normalized to lowercase with surrounding whitespace
        stripped
    :ptype access_mode: str
    :param schemas: database schemas exposed to agents (whitelist;
        empty means "all schemas the warehouse account can see").
        IGNORED on the reference shape -- the canonical
        ``schemas`` field for that datasource is read from the
        applied definition YAML
    :ptype schemas: list[str]
    :param connection_config: per-driver connection config (
        discriminated on ``datasource_type``). ``None`` on the
        reference shape; required on the definition shape
    :ptype connection_config: ConnectionConfig | None
    :param geo: tileable layers, when this datasource carries geography.
        declared here rather than in product code so a mapping application
        supplies configuration and no map plumbing
    :ptype geo: GeoConfig | None
    """

    name: str
    access_mode: str = "readwrite"
    schemas: list[str] = Field(default_factory=list)
    connection_config: ConnectionConfig | None = None
    #: tileable layers on this datasource. absent for the overwhelming
    #: majority of datasources, which are not geographic.
    geo: GeoConfig | None = None

    # reject extra keys so a typo in the reference shape ("acccess_mode")
    # surfaces at load time instead of silently shipping the default.
    # a nested connection config's refused ref is shown by this model's error too (see _CONNECTION_CONFIG)
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    @field_validator("access_mode")
    @classmethod
    def access_mode_must_be_valid(cls, value: str) -> str:
        """normalizes ``access_mode`` then validates it against the closed set.

        normalization is ``.lower().strip()`` and is load-bearing rather
        than cosmetic. an unnormalized ``Build`` reaching the tool pod
        matches no registration branch, so no tools register, nothing
        raises, and ``tool_count=0`` is the only trace. the model carries
        ``extra="forbid"``, which makes this field the sole entry point.

        the admissible set is RENDERED FROM :data:`_VALID_ACCESS_MODES` rather
        than spelled again in the message. It was spelled again, and it went
        stale: the set gained ``publish`` and the message did not, so a
        misspelled publisher row was rejected with an error listing four modes
        and omitting the one the operator was reaching for. A hand-written
        message is a third copy of the authority and drifts exactly like the
        second one did.

        :param value: access mode string to normalize and validate
        :ptype value: str
        :return: normalized access mode string
        :rtype: str
        :raises ValueError: if access mode is not in :data:`_VALID_ACCESS_MODES`
        """
        normalized = value.lower().strip()
        if normalized not in _VALID_ACCESS_MODES:
            admissible = ", ".join(sorted(_VALID_ACCESS_MODES))
            raise ValueError(f"invalid access_mode {value!r}: must be one of {admissible}")
        return normalized

    @property
    def is_reference(self) -> bool:
        """``True`` when the entry is the reference-only shape (no inline config).

        :return: reference-only shape indicator
        :rtype: bool
        """
        return self.connection_config is None

    @property
    def datasource_type(self) -> Any:
        """convenience accessor for the nested datasource_type.

        only valid on the definition shape -- the reference shape
        does not carry an inline connection config, and the type
        information lives Hub-side. callers that need the type for
        a reference must read it from the resolved
        :class:`DataSourceResponse`.

        :return: the connection's ``DataSourceType`` enum member
        :rtype: DataSourceType
        :raises AttributeError: when called on the reference shape
        """
        if self.connection_config is None:
            raise AttributeError(
                f"datasource {self.name!r} is the reference-only shape; "
                f"no inline connection_config. read datasource_type from "
                f"the resolved DataSourceResponse instead.",
            )
        return self.connection_config.datasource_type
