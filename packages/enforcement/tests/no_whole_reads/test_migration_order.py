"""The schema the no-whole-reads rule judges is the migrations' in their own order: by each file's number, not its name
as text, so a later migration's drop or rename is applied after what it drops or renames."""

from __future__ import annotations

from pathlib import Path

import pytest

from threetears.enforcement.no_whole_reads.schema import collect_schema


def test_migrations_are_replayed_in_number_order_not_name_order(tmp_path: Path) -> None:
    """Flips if ``v1001_*`` is replayed before ``v118_*`` (``"v1001" < "v118"`` as text): its drop of an index ``v118``
    creates would be applied first, and the dropped index judged as declared."""
    migrations = tmp_path / "src" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "v118_results.sql").write_text(
        "CREATE TABLE results (k TEXT PRIMARY KEY, state TEXT, geo TEXT);\n"
        "CREATE INDEX results_by_state ON results (state);\n",
        encoding="utf-8",
    )
    (migrations / "v185_results_geo.sql").write_text(
        "CREATE INDEX results_by_geo ON results (geo);\n",
        encoding="utf-8",
    )
    (migrations / "v1001_results_contract.sql").write_text(
        "DROP INDEX IF EXISTS results_by_state;\nDROP INDEX IF EXISTS results_by_geo;\n",
        encoding="utf-8",
    )

    catalog = collect_schema(tmp_path, (tmp_path / "src",))

    assert {site.name for site in catalog.sites} == set(), "v1001 drops what v118 and v185 made"


def test_a_python_migration_s_ddl_is_replayed_in_source_order_whatever_its_nesting(tmp_path: Path) -> None:
    """Flips if a module's DDL strings are replayed breadth-first (#1653): a module-level ``DROP INDEX`` written after
    the migration function creating the index would run first, and the dropped index be judged as declared; and one
    written before a function creating an index would drop what is created after it."""
    migrations = tmp_path / "src" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "v001_results.py").write_text(
        "def up(conn):\n"
        '    conn.execute("CREATE TABLE results (k TEXT PRIMARY KEY, state TEXT, geo TEXT)")\n'
        '    conn.execute("CREATE INDEX results_by_state ON results (state)")\n'
        "\n"
        "\n"
        'CONTRACT = "DROP INDEX IF EXISTS results_by_state"\n'
        'OLD = "DROP INDEX IF EXISTS results_by_geo"\n'
        "\n"
        "\n"
        "def later(conn):\n"
        '    conn.execute("CREATE INDEX results_by_geo ON results (geo)")\n',
        encoding="utf-8",
    )

    catalog = collect_schema(tmp_path, (tmp_path / "src",))

    assert {site.name for site in catalog.sites} == {"results_by_geo"}, [site.name for site in catalog.sites]


@pytest.mark.parametrize(
    "downgrade",
    [
        'def downgrade(conn):\n    conn.execute("DROP INDEX IF EXISTS results_by_state")\n',
        "@migrations.downgrade(1)\n"
        "async def _drop_by_state(store):\n"
        '    await store.execute(f"DROP INDEX IF EXISTS {_INDEX}")\n',
        'def downgrade(conn):\n    conn.execute("DROP INDEX IF EXISTS {}".format(_INDEX))\n',
    ],
)
def test_a_downgrade_s_ddl_is_not_replayed(tmp_path: Path, downgrade: str) -> None:
    """Flips if the body of a migration's downgrade (Alembic's ``downgrade``, or one registered with 3tears'
    ``@<registry>.downgrade(n)``), written as a string, an f-string or a ``.format`` template, is replayed after the
    upgrade above it: its ``DROP INDEX`` would drop the index the upgrade creates, and a read through it be judged
    unindexed."""
    migrations = tmp_path / "src" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "v001_results.py").write_text(
        '_INDEX = "results_by_state"\n'
        "\n"
        "\n"
        "def upgrade(conn):\n"
        '    conn.execute("CREATE TABLE results (k TEXT PRIMARY KEY, state TEXT)")\n'
        '    conn.execute("CREATE INDEX results_by_state ON results (state)")\n'
        "\n"
        "\n"
        f"{downgrade}",
        encoding="utf-8",
    )

    catalog = collect_schema(tmp_path, (tmp_path / "src",))

    assert {site.name for site in catalog.sites} == {"results_by_state"}, [site.name for site in catalog.sites]
