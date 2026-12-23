"""Generic mechanics tests for :meth:`TableSchema.to_sqlalchemy_table`.

Framework-level unit tests that exercise the conversion in isolation
with minimal :class:`TableSchema` declarations -- composite-PK shape,
inline vs composite FK emission, partial-index ``postgresql_where``,
server-default propagation, NUMERIC precision/scale, TSVECTOR round-
trip, unknown-tag failure, etc.

Per-table parity tests (production ``<Collection>.schema`` vs
hand-written ``_reference_<table>_table`` fixture) live in each
owning package's test directory:

- ``packages/agent/memory/tests/unit/test_to_sqlalchemy_table_parity.py``
- ``packages/agent/tools/tests/unit/test_to_sqlalchemy_table_parity.py``
- ``packages/mcp/tests/unit/test_to_sqlalchemy_table_parity.py``

The shared structural-comparison helpers
(:func:`assert_tables_equivalent`, :func:`column_signature`,
:func:`index_signature`, :func:`fk_constraint_signature`,
:func:`inline_fk_signatures`) live in
:mod:`threetears.core.testing.sqla_parity` so the per-package parity
files can import them without re-implementing the structural-compare
logic and so this generic-mechanics file stays focused on the framework.

The three ``test_parity_helper_catches_*`` tests at the bottom of
this file exercise the helper directly -- they prove that the
``column_signature`` axes (``vector_dim`` / ``enum_values`` /
``(precision, scale)``) are load-bearing. Removing or weakening any
of those axes would let a future enrichment regression slip past
the parity tests silently; these guard against that.
"""

from __future__ import annotations

from typing import Any

import subprocess
import sys


import pytest
import sqlalchemy as sa
from packages.core.tests.dialect_support import pg_dialect
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.schema import CreateTable
from threetears.core.collections.schema_backed import (
    BIGINT_TYPE,
    BOOL_TYPE,
    BYTES_TYPE,
    DATETIMETZ_TYPE,
    ENUM_TYPE,
    INT_TYPE,
    JSONB_TYPE,
    NUMERIC_TYPE,
    STRING_TYPE,
    TSVECTOR_TYPE,
    UUID_TYPE,
    VECTOR_TYPE,
    CheckDef,
    Column,
    ForeignKey,
    Index,
    TableSchema,
    UniqueConstraint,
    UniqueConstraintDef,
)
from threetears.core.testing.sqla_parity import assert_tables_equivalent
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE


# ---------------------------------------------------------------------------
# unit tests (small isolated cases)
# ---------------------------------------------------------------------------


def test_to_sqla_idempotent() -> None:
    """calling :meth:`to_sqlalchemy_table` twice on the same metadata
    returns the existing Table on the second call (no duplicate-table
    error).
    """
    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column("b", STRING_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
    )
    md = sa.MetaData()
    first = schema.to_sqlalchemy_table(md)
    second = schema.to_sqlalchemy_table(md)
    assert first is second, "to_sqlalchemy_table is not idempotent: second call returned a different Table object"


def test_to_sqla_composite_pk() -> None:
    """schema with ``primary_key=("a", "b")`` produces a Table where
    both columns are flagged ``primary_key=True``.
    """
    schema = TableSchema(
        name="t",
        primary_key=("a", "b"),
        columns=[
            Column("a", UUID_TYPE),
            Column("b", UUID_TYPE),
            Column("c", STRING_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    pks = {c.name for c in t.primary_key.columns}
    assert pks == {"a", "b"}
    assert t.c.a.primary_key is True
    assert t.c.b.primary_key is True
    assert t.c.c.primary_key is False


def test_to_sqla_single_pk() -> None:
    """schema with ``primary_key="a"`` produces a Table where only
    column ``a`` is flagged PK.
    """
    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column("b", STRING_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    pks = {c.name for c in t.primary_key.columns}
    assert pks == {"a"}


def test_to_sqla_vector_dim_propagates() -> None:
    """schema with ``Column("emb", VECTOR_TYPE, vector_dim=768)``
    produces a SQLAlchemy Vector column with dim 768.
    """
    pytest.importorskip("pgvector")
    from pgvector.sqlalchemy import Vector

    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column(
                "emb",
                VECTOR_TYPE,
                vector_dim=768,
                nullable=True,
            ),
        ],
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    emb_col = t.c.emb
    assert isinstance(emb_col.type, Vector)
    assert emb_col.type.dim == 768


def test_to_sqla_enum_creates_check_constraint() -> None:
    """schema with an ENUM_TYPE column produces a SQLAlchemy Enum
    with ``create_constraint=True``.
    """
    from sqlalchemy import Enum as SAEnum

    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column(
                "status",
                ENUM_TYPE,
                enum_type=("alpha", "beta", "gamma"),
                enum_name="t_status_enum",
            ),
        ],
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    status_col = t.c.status
    assert isinstance(status_col.type, SAEnum)
    assert status_col.type.create_constraint is True
    assert status_col.type.name == "t_status_enum"
    assert tuple(status_col.type.enums) == ("alpha", "beta", "gamma")


def test_to_sqla_single_fk_inline() -> None:
    """schema with ``Column(..., foreign_key=("users", "user_id"))``
    produces a column whose inline FK targets ``users.user_id``.
    """
    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column(
                "user_id",
                UUID_TYPE,
                foreign_key=("users", "user_id"),
            ),
        ],
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    fks = list(t.c.user_id.foreign_keys)
    assert len(fks) == 1
    assert fks[0].target_fullname == "users.user_id"


def test_to_sqla_composite_fk_table_level() -> None:
    """schema with a composite FK in :attr:`foreign_keys` produces a
    table-level :class:`ForeignKeyConstraint` with the requested
    ``ondelete``.
    """
    schema = TableSchema(
        name="t",
        primary_key=("a", "b"),
        columns=[
            Column("a", UUID_TYPE),
            Column("b", UUID_TYPE),
        ],
        foreign_keys=(
            ForeignKey(
                ("a", "b"),
                "parent",
                ("a", "b"),
                on_delete="CASCADE",
            ),
        ),
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    composite_fks = [c for c in t.constraints if isinstance(c, sa.ForeignKeyConstraint) and len(c.column_keys) > 1]
    assert len(composite_fks) == 1
    fk = composite_fks[0]
    assert tuple(fk.column_keys) == ("a", "b")
    assert fk.ondelete == "CASCADE"
    # read referenced table via target_fullname (resolution via
    # .column would require ``parent`` to be registered on the same
    # MetaData).
    assert fk.elements[0].target_fullname.split(".", 1)[0] == "parent"


def test_to_sqla_composite_fk_no_action_omits_ondelete() -> None:
    """composite FK declared with the default ``on_delete="NO ACTION"``
    must NOT emit an explicit ``ondelete=`` argument on the SA
    constraint (the hand-written factories do not emit redundant
    ``ON DELETE NO ACTION`` clauses; matching that keeps Alembic
    auto-gen quiet).
    """
    schema = TableSchema(
        name="t",
        primary_key=("a", "b"),
        columns=[
            Column("a", UUID_TYPE),
            Column("b", UUID_TYPE),
        ],
        foreign_keys=(ForeignKey(("a", "b"), "parent", ("a", "b")),),
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    composite_fks = [c for c in t.constraints if isinstance(c, sa.ForeignKeyConstraint) and len(c.column_keys) > 1]
    assert len(composite_fks) == 1
    assert composite_fks[0].ondelete is None


def test_to_sqla_partial_index_postgresql_where() -> None:
    """schema with an :class:`IndexDef` carrying a ``where=`` predicate
    produces a SA Index with ``postgresql_where`` set.
    """
    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column("b", STRING_TYPE, nullable=True),
        ],
        indexes=(
            Index(
                "ix_t_b_partial",
                "b",
                unique=True,
                where="b IS NOT NULL",
            ),
        ),
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    by_name = {i.name: i for i in t.indexes}
    idx = by_name["ix_t_b_partial"]
    where = idx.dialect_kwargs.get("postgresql_where")
    assert where is not None
    compiled = str(where.compile(compile_kwargs={"literal_binds": True}))
    assert compiled == "b IS NOT NULL"
    assert idx.unique is True


def test_to_sqla_server_default_propagates() -> None:
    """schema with ``Column(..., server_default="image")`` produces a
    column whose ``server_default`` is set to the literal value.
    """
    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column(
                "category",
                STRING_TYPE,
                server_default="image",
            ),
        ],
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    sd = t.c.category.server_default
    assert sd is not None
    assert str(sd.arg) == "image"


def test_to_sqla_server_default_is_the_expression_in_the_ddl() -> None:
    """Flips if a declared ``server_default`` (a raw Postgres expression) reaches the DDL quoted as a string
    literal: ``'[]'::jsonb`` becomes an invalid json literal, ``now()`` the text 'now()' cast once at CREATE."""
    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column("tags", JSONB_TYPE, server_default="'[]'::jsonb"),
            Column("created", DATETIMETZ_TYPE, server_default="now()"),
        ],
        l1_eviction=TEST_L1_TABLE,
    )
    ddl = str(CreateTable(schema.to_sqlalchemy_table(sa.MetaData())).compile(dialect=pg_dialect()))
    assert "tags JSONB DEFAULT '[]'::jsonb" in ddl
    assert "created TIMESTAMP WITH TIME ZONE DEFAULT now()" in ddl


def test_to_sqla_pgvector_unavailable_raises_at_call() -> None:
    """when ``pgvector`` cannot be imported and a schema declares a
    VECTOR_TYPE column, ``to_sqlalchemy_table`` raises ``ImportError``
    at call time (mirrors the v0.7.5 factory behaviour -- the failure
    is legible at registration time, not deep inside INSERT).

    pgvector is probed when ``schema_backed`` is imported, so the absence is a fresh interpreter's in
    which it cannot be imported.
    """
    script = """
import sys
sys.modules["pgvector"] = None
sys.modules["pgvector.sqlalchemy"] = None
import sqlalchemy as sa
from threetears.core.collections.schema_backed import UUID_TYPE, VECTOR_TYPE, Column, TableSchema
schema = TableSchema(
    name="t",
    primary_key="a",
    columns=[Column("a", UUID_TYPE), Column("emb", VECTOR_TYPE, vector_dim=8, nullable=True)],
)
try:
    schema.to_sqlalchemy_table(sa.MetaData())
except ImportError as exc:
    print("refused:", exc)
    sys.exit(0)
sys.exit(1)
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "pgvector" in result.stdout


def test_to_sqla_numeric_precision_scale() -> None:
    """schema with ``Column("cost", NUMERIC_TYPE, precision=12, scale=8,
    nullable=True)`` produces a SQLAlchemy ``Numeric(12, 8)`` column.
    """
    from sqlalchemy import Numeric

    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column(
                "cost",
                NUMERIC_TYPE,
                precision=12,
                scale=8,
                nullable=True,
            ),
        ],
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    cost_col = t.c.cost
    assert isinstance(cost_col.type, Numeric)
    assert cost_col.type.precision == 12
    assert cost_col.type.scale == 8


def test_to_sqla_tsvector_immutable() -> None:
    """schema with ``Column("search_vector", TSVECTOR_TYPE, nullable=True,
    immutable=True)`` produces a SQLAlchemy TSVECTOR column.

    immutability is a Collection-side concern (the UPDATE generator
    uses :attr:`Column.immutable` to exclude the column from ``SET``
    clauses); this test just confirms the SQLAlchemy type round-trips.
    """
    from sqlalchemy.dialects.postgresql import TSVECTOR

    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column(
                "search_vector",
                TSVECTOR_TYPE,
                nullable=True,
                immutable=True,
            ),
        ],
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    assert isinstance(t.c.search_vector.type, TSVECTOR)
    assert t.c.search_vector.nullable is True


def test_to_sqla_bool_and_bytes_types() -> None:
    """BOOL_TYPE → SQLAlchemy ``Boolean``; BYTES_TYPE → ``BYTEA``."""
    from sqlalchemy import Boolean
    from sqlalchemy.dialects.postgresql import BYTEA

    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column("flag", BOOL_TYPE),
            Column("blob", BYTES_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    assert isinstance(t.c.flag.type, Boolean)
    assert isinstance(t.c.blob.type, BYTEA)


def test_to_sqla_int_and_bigint_types() -> None:
    """INT_TYPE → SQLAlchemy ``Integer`` (int4); BIGINT_TYPE → ``BigInteger`` (int8).

    A byte-size column that can exceed int4's ~2.1e9 ceiling (multi-GB
    artifacts) must map to ``BigInteger`` so the emitted DDL width is
    correct.
    """
    from sqlalchemy import BigInteger, Integer

    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column("small", INT_TYPE),
            Column("size_bytes", BIGINT_TYPE),
        ],
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    assert isinstance(t.c.small.type, Integer)
    assert isinstance(t.c.size_bytes.type, BigInteger)
    # BigInteger subclasses Integer in SQLAlchemy, so an int4 column is
    # NOT a BigInteger instance -- the int4 vs int8 distinction survives
    # for Alembic autogen parity.
    assert not isinstance(t.c.small.type, BigInteger)


def test_to_sqla_unknown_column_type_raises_keyerror() -> None:
    """a column whose ``column_type`` tag is unrecognised raises
    :class:`KeyError` with the column name + tag in the message --
    unknown tags must fail loudly, never silently drop.
    """
    # bypass Column.__post_init__ validation by constructing through
    # object.__setattr__ on a frozen dataclass: simulates a future tag
    # added at module scope without a corresponding mapping entry.
    col = Column("a", UUID_TYPE)
    object.__setattr__(col, "column_type", "totally_unknown_tag")

    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[col],
        l1_eviction=TEST_L1_TABLE,
    )

    with pytest.raises(KeyError, match="totally_unknown_tag"):
        schema.to_sqlalchemy_table(sa.MetaData())


# ---------------------------------------------------------------------------
# parity-helper regression tests
# ---------------------------------------------------------------------------
#
# These three tests guard the load-bearing fields appended to
# ``column_signature`` in :mod:`threetears.core.testing.sqla_parity`
# beyond the basic ``(name, type-class-name, primary_key, nullable,
# server_default)`` tuple. Without the appended ``vector_dim`` /
# ``enum_values`` / ``(precision, scale)`` fields a future enrichment
# regression (e.g. ``vector_dim=768`` instead of ``1024`` on
# ``memories.embedding``, or a dropped enum value, or a numeric scale
# change) would pass the parity tests silently and only surface at
# Alembic auto-gen (too late). These three tests confirm at CI
# time that the helper continues to catch each of those drift modes --
# protecting against a future refactor accidentally weakening
# ``column_signature``.


def test_parity_helper_catches_vector_dim_regression() -> None:
    """parity helper raises AssertionError when two schemas differ
    only in ``vector_dim`` (1024 vs 768).

    proves the appended ``vector_dim`` field is load-bearing -- if a
    future refactor drops it, this test breaks loudly.
    """
    pytest.importorskip("pgvector")

    def _build(dim: int) -> sa.Table:
        schema = TableSchema(
            name="t",
            primary_key="a",
            columns=[
                Column("a", UUID_TYPE),
                Column(
                    "emb",
                    VECTOR_TYPE,
                    vector_dim=dim,
                    nullable=True,
                ),
            ],
            l1_eviction=TEST_L1_TABLE,
        )
        table: sa.Table = schema.to_sqlalchemy_table(sa.MetaData())
        return table

    a = _build(1024)
    b = _build(768)
    with pytest.raises(AssertionError, match="1024"):
        assert_tables_equivalent(a, b)


def test_parity_helper_catches_enum_value_regression() -> None:
    """parity helper raises AssertionError when two schemas differ
    only in their ENUM value tuple (one drops a value).

    proves the appended ``enum_values`` field is load-bearing.
    """

    def _build(values: tuple[str, ...]) -> sa.Table:
        schema = TableSchema(
            name="t",
            primary_key="a",
            columns=[
                Column("a", UUID_TYPE),
                Column(
                    "status",
                    ENUM_TYPE,
                    enum_type=values,
                    enum_name="t_status_enum",
                ),
            ],
            l1_eviction=TEST_L1_TABLE,
        )
        table: sa.Table = schema.to_sqlalchemy_table(sa.MetaData())
        return table

    a = _build(("alpha", "beta", "gamma"))
    b = _build(("alpha", "beta"))  # dropped "gamma"
    with pytest.raises(AssertionError, match="gamma"):
        assert_tables_equivalent(a, b)


def test_parity_helper_catches_numeric_scale_regression() -> None:
    """parity helper raises AssertionError when two schemas differ
    only in numeric ``scale`` (8 vs 4).

    proves the appended ``(precision, scale)`` field is load-bearing.
    """

    def _build(scale: int) -> sa.Table:
        schema = TableSchema(
            name="t",
            primary_key="a",
            columns=[
                Column("a", UUID_TYPE),
                Column(
                    "cost",
                    NUMERIC_TYPE,
                    precision=12,
                    scale=scale,
                    nullable=True,
                ),
            ],
            l1_eviction=TEST_L1_TABLE,
        )
        table: sa.Table = schema.to_sqlalchemy_table(sa.MetaData())
        return table

    a = _build(8)
    b = _build(4)
    # match on the differing scale value to prove the helper caught
    # the (precision, scale) tuple drift specifically.
    with pytest.raises(AssertionError, match=r"12,\s*8"):
        assert_tables_equivalent(a, b)


# ---------------------------------------------------------------------------
# v0.8.1: HNSW / GIN / opclass / WITH-clause emission
# ---------------------------------------------------------------------------


def test_to_sqla_hnsw_index_using_ops() -> None:
    """schema with an HNSW :class:`IndexDef` carrying ``using="hnsw"``,
    ``ops={"embedding": "vector_cosine_ops"}``, and ``pg_with={"m": "16",
    "ef_construction": "64"}`` produces a SA Index with the correct
    dialect_kwargs propagated.
    """
    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column("embedding", VECTOR_TYPE, vector_dim=8, nullable=True),
        ],
        indexes=(
            Index(
                "ix_t_embedding_hnsw",
                "embedding",
                using="hnsw",
                ops={"embedding": "vector_cosine_ops"},
                pg_with={"m": "16", "ef_construction": "64"},
            ),
        ),
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    by_name = {i.name: i for i in t.indexes}
    idx = by_name["ix_t_embedding_hnsw"]
    assert idx.dialect_kwargs.get("postgresql_using") == "hnsw"
    assert idx.dialect_kwargs.get("postgresql_ops") == {"embedding": "vector_cosine_ops"}
    assert idx.dialect_kwargs.get("postgresql_with") == {
        "m": "16",
        "ef_construction": "64",
    }
    # negative-control: a plain index in the same schema would not have
    # these kwargs set; the explicit None / absence assertion guards
    # against an accidental schema-wide leak of the dialect kwargs.
    assert idx.unique is False
    assert idx.dialect_kwargs.get("postgresql_where") is None


def test_to_sqla_gin_index_using() -> None:
    """schema with a GIN :class:`IndexDef` (``using="gin"``, no
    ``ops`` / ``pg_with``) produces a SA Index with
    ``postgresql_using="gin"`` and no ops / with kwargs.
    """
    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column("search_vector", TSVECTOR_TYPE, immutable=True, nullable=True),
        ],
        indexes=(
            Index(
                "ix_t_search_vector",
                "search_vector",
                using="gin",
            ),
        ),
        l1_eviction=TEST_L1_TABLE,
    )
    t = schema.to_sqlalchemy_table(sa.MetaData())
    by_name = {i.name: i for i in t.indexes}
    idx = by_name["ix_t_search_vector"]
    assert idx.dialect_kwargs.get("postgresql_using") == "gin"
    # ops / pg_with are unset on this index; reading them back via
    # dialect_kwargs.get returns the empty-mapping default that
    # SQLAlchemy materialises for dict-typed dialect kwargs (so the
    # parity helper's ``or {}`` fallback resolves to the same empty
    # tuple on both reference and candidate sides).
    assert not idx.dialect_kwargs.get("postgresql_ops")
    assert not idx.dialect_kwargs.get("postgresql_with")


def test_parity_helper_catches_using_regression() -> None:
    """parity helper raises AssertionError when two schemas differ
    only in the access method (``using="hnsw"`` vs ``using="btree"``).

    proves the appended ``postgresql_using`` field on the
    :func:`index_signature` 7-tuple is load-bearing — a future
    regression that flipped HNSW back to btree on the ``embedding``
    column would otherwise pass parity silently and only surface at
    Alembic auto-gen.
    """

    def _build(using: str) -> sa.Table:
        schema = TableSchema(
            name="t",
            primary_key="a",
            columns=[
                Column("a", UUID_TYPE),
                Column("embedding", VECTOR_TYPE, vector_dim=8, nullable=True),
            ],
            indexes=(
                Index(
                    "ix_t_embedding",
                    "embedding",
                    using=using,
                ),
            ),
            l1_eviction=TEST_L1_TABLE,
        )
        table: sa.Table = schema.to_sqlalchemy_table(sa.MetaData())
        return table

    a = _build("hnsw")
    b = _build("btree")
    with pytest.raises(AssertionError, match="index-signature"):
        assert_tables_equivalent(a, b)


def _keyed_by_optional(*, nulls_not_distinct: bool) -> sa.Table:
    """A table whose unique key has an optional column, NULLs distinct or not."""
    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column("owner", UUID_TYPE, nullable=True),
            Column("key", STRING_TYPE),
        ],
        indexes=(Index("ix_t_owner_key", "owner", "key", unique=True, nulls_not_distinct=nulls_not_distinct),),
        l1_eviction=TEST_L1_TABLE,
    )
    table: sa.Table = schema.to_sqlalchemy_table(sa.MetaData())
    return table


def test_nulls_not_distinct_emits_the_dialect_kwarg() -> None:
    """``nulls_not_distinct=True`` reaches SQLAlchemy as ``postgresql_nulls_not_distinct``, and the DDL says so."""
    from sqlalchemy.schema import CreateIndex

    table = _keyed_by_optional(nulls_not_distinct=True)
    (idx,) = table.indexes
    assert idx.dialect_kwargs.get("postgresql_nulls_not_distinct") is True
    assert "NULLS NOT DISTINCT" in str(CreateIndex(idx).compile(dialect=pg_dialect()))
    (plain,) = _keyed_by_optional(nulls_not_distinct=False).indexes
    assert "NULLS NOT DISTINCT" not in str(CreateIndex(plain).compile(dialect=pg_dialect()))


def test_parity_helper_catches_nulls_not_distinct_regression() -> None:
    """Two unique indexes that differ only in how they compare NULLs are not the same index."""
    with pytest.raises(AssertionError, match="index-signature"):
        assert_tables_equivalent(
            _keyed_by_optional(nulls_not_distinct=True), _keyed_by_optional(nulls_not_distinct=False)
        )


def test_nulls_not_distinct_on_an_index_that_is_not_unique_is_refused() -> None:
    """``nulls_not_distinct`` says how a unique index compares NULLs; on any other index it is a mistake."""
    with pytest.raises(ValueError, match="not unique"):
        Index("ix_t_owner", "owner", nulls_not_distinct=True)


# ---------------------------------------------------------------------------
# v0.8.1: UniqueConstraintDef (alembic auto-gen distinguishes UNIQUE
# constraint from unique index even though pg_indexes does not)
# ---------------------------------------------------------------------------


def test_to_sqla_unique_constraint_emits_sa_unique_constraint() -> None:
    """``unique_constraints=`` round-trips through
    :meth:`to_sqlalchemy_table` as a real ``sa.UniqueConstraint`` (NOT
    a ``sa.Index(unique=True)``).

    Verifies the v0.8.1 fix: prod creates the 4 ``uq_<table>_<id>``
    constraints via ``ALTER TABLE ... ADD CONSTRAINT ... UNIQUE``;
    Alembic auto-gen distinguishes UNIQUE-CONSTRAINT from
    UNIQUE-INDEX via ``information_schema.table_constraints``, so we
    need the emitted Table to carry a ``UniqueConstraint`` (not a
    unique index) for the parity gate to match prod.
    """
    schema = TableSchema(
        name="t",
        primary_key=("agent_id", "memory_id"),
        columns=[
            Column("agent_id", UUID_TYPE),
            Column("memory_id", UUID_TYPE),
        ],
        unique_constraints=(UniqueConstraint("uq_t_memory_id", "memory_id"),),
        l1_eviction=TEST_L1_TABLE,
    )
    table = schema.to_sqlalchemy_table(sa.MetaData())
    uniques = [c for c in table.constraints if isinstance(c, sa.UniqueConstraint)]
    # SQLAlchemy attaches an implicit empty UniqueConstraint to every
    # Table; the named one we declared is the additional entry.
    named = [u for u in uniques if u.name == "uq_t_memory_id"]
    assert len(named) == 1, f"expected one named UniqueConstraint, got {[u.name for u in uniques]!r}"
    assert [c.name for c in named[0].columns] == ["memory_id"]
    # Critically: there must NOT be an Index with the same name
    # (would mean we accidentally emitted both shapes).
    assert not any(i.name == "uq_t_memory_id" for i in table.indexes)


def test_parity_helper_catches_unique_constraint_vs_unique_index() -> None:
    """parity helper raises AssertionError when one schema declares a
    UNIQUE constraint and the other declares a unique index with the
    same column set.

    Proves the new ``unique_constraint_signature`` axis is
    load-bearing -- without it the two shapes would compare equal at
    the storage level (same ``pg_indexes`` row) but diverge under
    Alembic auto-gen against prod (``information_schema`` reads
    different).
    """
    md1 = sa.MetaData()
    md2 = sa.MetaData()
    # Schema A: UNIQUE constraint
    a = TableSchema(
        name="t",
        primary_key="a",
        columns=[Column("a", UUID_TYPE), Column("b", UUID_TYPE)],
        unique_constraints=(UniqueConstraint("uq_t_b", "b"),),
        l1_eviction=TEST_L1_TABLE,
    ).to_sqlalchemy_table(md1)
    # Schema B: unique INDEX (same name, same column)
    b = TableSchema(
        name="t",
        primary_key="a",
        columns=[Column("a", UUID_TYPE), Column("b", UUID_TYPE)],
        indexes=(Index("uq_t_b", "b", unique=True),),
        l1_eviction=TEST_L1_TABLE,
    ).to_sqlalchemy_table(md2)
    with pytest.raises(AssertionError, match="(unique-constraint|index-signature)"):
        assert_tables_equivalent(a, b)


def test_unique_constraint_def_validation_rejects_empty_columns() -> None:
    """:class:`UniqueConstraintDef` rejects empty columns at
    construction time so a typo cannot produce a constraint with no
    column list.
    """
    with pytest.raises(ValueError, match="columns must be a non-empty tuple"):
        UniqueConstraintDef(name="uq_t_x", columns=())
    with pytest.raises(ValueError, match="name must be non-empty"):
        UniqueConstraintDef(name="", columns=("x",))


def test_unique_constraint_def_rejects_unknown_column() -> None:
    """:class:`TableSchema` validates ``unique_constraints`` column refs
    against the declared columns so a typo fails loudly at
    declaration time.
    """
    with pytest.raises(ValueError, match="not declared in columns"):
        TableSchema(
            name="t",
            primary_key="a",
            columns=[Column("a", UUID_TYPE)],
            unique_constraints=(UniqueConstraint("uq_t_missing", "nonexistent_col"),),
            l1_eviction=TEST_L1_TABLE,
        )


def test_unique_constraint_def_rejects_name_collision_with_index() -> None:
    """An IndexDef and a UniqueConstraintDef with the same name on the
    same table fails validation.
    """
    with pytest.raises(ValueError, match="used by both"):
        TableSchema(
            name="t",
            primary_key="a",
            columns=[Column("a", UUID_TYPE), Column("b", UUID_TYPE)],
            indexes=(Index("dup_name", "b"),),
            unique_constraints=(UniqueConstraint("dup_name", "b"),),
            l1_eviction=TEST_L1_TABLE,
        )


# ---------------------------------------------------------------------------
# descending index columns: the declaration says what the migration's
# ``<column> DESC`` says, so Alembic auto-gen sees no index diff
# ---------------------------------------------------------------------------


def _desc_schema(desc: tuple[str, ...] | str = ("date_created",), *columns: str) -> TableSchema:
    """a table whose history index covers ``columns`` (default agent_id, date_created)."""
    return TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", UUID_TYPE),
            Column("agent_id", UUID_TYPE),
            Column("date_created", DATETIMETZ_TYPE),
        ],
        indexes=(Index("ix_t_history", *(columns or ("agent_id", "date_created")), desc=desc),),
        l1_eviction=TEST_L1_TABLE,
    )


def test_to_sqla_desc_column_emits_descending_index() -> None:
    """a ``desc`` column is emitted as ``column.desc()``: the compiled
    ``CREATE INDEX`` equals the migration's ``(agent_id, date_created DESC)``.
    """
    from sqlalchemy.schema import CreateIndex

    t = _desc_schema().to_sqlalchemy_table(sa.MetaData())
    (idx,) = t.indexes
    compiled = str(CreateIndex(idx).compile(dialect=pg_dialect()))
    assert compiled == "CREATE INDEX ix_t_history ON t (agent_id, date_created DESC)"


def test_to_sqla_index_without_desc_stays_ascending() -> None:
    """an index that names no ``desc`` column compiles with no ``DESC``."""
    from sqlalchemy.schema import CreateIndex

    t = _desc_schema(()).to_sqlalchemy_table(sa.MetaData())
    (idx,) = t.indexes
    compiled = str(CreateIndex(idx).compile(dialect=pg_dialect()))
    assert compiled == "CREATE INDEX ix_t_history ON t (agent_id, date_created)"


def test_index_desc_accepts_a_bare_string_and_a_sequence() -> None:
    """``desc="x"`` and ``desc=("x",)`` store the same tuple."""
    assert Index("i", "a", "b", desc="b").desc == ("b",)
    assert Index("i", "a", "b", desc=["a", "b"]).desc == ("a", "b")


def test_index_def_rejects_desc_column_not_covered() -> None:
    """a ``desc`` name the index does not cover is refused at declaration."""
    with pytest.raises(ValueError, match="desc names"):
        Index("i", "a", desc="b")


def test_index_def_rejects_desc_on_a_column_with_an_operator_class() -> None:
    """SQLAlchemy drops a descending column's operator class, so the pair is refused at declaration."""
    with pytest.raises(ValueError, match="both an operator class and desc"):
        Index("i", "a", "b", desc="b", ops={"b": "text_pattern_ops"})
    assert Index("i", "a", "b", desc="b", ops={"a": "text_pattern_ops"}).desc == ("b",)


@pytest.mark.parametrize(
    "options",
    [
        {"desc": "date_created"},
        {"where": "agent_id IS NOT NULL"},
        {"using": "brin"},
        {"ops": {"agent_id": "uuid_ops"}},
        {"pg_with": {"fillfactor": "70"}},
    ],
    ids=["desc", "where", "using", "ops", "pg_with"],
)
def test_table_def_for_refuses_index_options_it_cannot_carry(options: dict[str, Any]) -> None:
    """the coordination DDL definition has columns and uniqueness only; anything more is refused, not dropped."""
    from threetears.core.coordination.tables import table_def_for

    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[
            Column("a", STRING_TYPE),
            Column("agent_id", STRING_TYPE),
            Column("date_created", DATETIMETZ_TYPE),
        ],
        indexes=(Index("ix_t_history", "agent_id", "date_created", **options),),
        l1_eviction=TEST_L1_TABLE,
    )
    with pytest.raises(ValueError, match="cannot carry"):
        table_def_for(schema)
    plain = TableSchema(
        name="t",
        primary_key="a",
        columns=list(schema.columns),
        indexes=(Index("ix_t_history", "agent_id"),),
        l1_eviction=TEST_L1_TABLE,
    )
    assert [index.name for index in table_def_for(plain).indexes] == ["ix_t_history"]


def test_parity_helper_catches_index_direction_regression() -> None:
    """two tables that differ only in a column's sort direction are not
    equivalent -- the drift metallm's schema guard caught on
    ``idx_identity_variant_history``.
    """
    with pytest.raises(AssertionError, match="index-signature"):
        assert_tables_equivalent(
            _desc_schema().to_sqlalchemy_table(sa.MetaData()),
            _desc_schema(()).to_sqlalchemy_table(sa.MetaData()),
        )


def test_parity_helper_catches_index_column_order_regression() -> None:
    """``(agent_id, date_created)`` is not ``(date_created, agent_id)``."""
    with pytest.raises(AssertionError, match="index-signature"):
        assert_tables_equivalent(
            _desc_schema((), "agent_id", "date_created").to_sqlalchemy_table(sa.MetaData()),
            _desc_schema((), "date_created", "agent_id").to_sqlalchemy_table(sa.MetaData()),
        )


def test_parity_helper_reads_a_textual_desc_reference_as_descending() -> None:
    """a hand-written reference that mirrors the DDL text,
    ``text("date_created DESC")``, equals the emitted ``column.desc()``.
    """
    reference = sa.Table(
        "t",
        sa.MetaData(),
        sa.Column("a", PgUUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("agent_id", PgUUID(as_uuid=True), nullable=False),
        sa.Column("date_created", sa.DateTime(timezone=True), nullable=False),
        sa.Index("ix_t_history", "agent_id", sa.text("date_created DESC")),
        info={L1_EVICTION_INFO: TEST_L1_TABLE},
    )
    assert_tables_equivalent(reference, _desc_schema().to_sqlalchemy_table(sa.MetaData()))


def test_to_sqla_max_length_emits_varchar() -> None:
    """a string column with ``max_length`` is ``VARCHAR(n)`` in the DDL; one without stays ``TEXT``."""
    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[Column("a", UUID_TYPE), Column("status", STRING_TYPE, max_length=20), Column("note", STRING_TYPE)],
        l1_eviction=TEST_L1_TABLE,
    )
    table = schema.to_sqlalchemy_table(sa.MetaData())
    ddl = str(CreateTable(table).compile(dialect=pg_dialect()))
    assert "status VARCHAR(20) NOT NULL" in ddl
    assert "note TEXT NOT NULL" in ddl


@pytest.mark.parametrize(
    ("column", "message"),
    [
        (lambda: Column("n", INT_TYPE, max_length=5), "max_length only valid with column_type=STRING_TYPE"),
        (lambda: Column("s", STRING_TYPE, max_length=0), "max_length must be positive"),
    ],
)
def test_max_length_is_refused_where_it_cannot_hold(column: Any, message: str) -> None:
    """``max_length`` belongs to a string column, and is a positive length."""
    with pytest.raises(ValueError, match=message):
        column()


def test_to_sqla_check_emits_a_named_check_constraint() -> None:
    """``checks=`` emits each as a named ``CHECK`` in the table's DDL, its expression verbatim."""
    schema = TableSchema(
        name="t",
        primary_key="a",
        columns=[Column("a", UUID_TYPE), Column("x", UUID_TYPE, nullable=True), Column("y", UUID_TYPE, nullable=True)],
        checks=(CheckDef("t_pair_set_together", "(x IS NULL) = (y IS NULL)"),),
        l1_eviction=TEST_L1_TABLE,
    )
    table = schema.to_sqlalchemy_table(sa.MetaData())
    checks = {c.name: str(c.sqltext) for c in table.constraints if isinstance(c, sa.CheckConstraint)}
    assert checks == {"t_pair_set_together": "(x IS NULL) = (y IS NULL)"}
    [create, *_] = schema.create_statements(yugabyte=False)
    assert "CONSTRAINT t_pair_set_together CHECK ((x IS NULL) = (y IS NULL))" in create


def test_check_def_refuses_an_empty_name_or_expression() -> None:
    """a check is named, and says something."""
    with pytest.raises(ValueError, match="name must be non-empty"):
        CheckDef("", "x IS NULL")
    with pytest.raises(ValueError, match="expression must be non-empty"):
        CheckDef("t_x", "  ")


def test_check_names_are_one_per_table() -> None:
    """two checks of one name on one table are refused at declaration, as two indexes of one name are."""
    with pytest.raises(ValueError, match="duplicate check names"):
        TableSchema(
            name="t",
            primary_key="a",
            columns=[Column("a", UUID_TYPE)],
            checks=(CheckDef("t_c", "true"), CheckDef("t_c", "false")),
            l1_eviction=TEST_L1_TABLE,
        )
