"""A query written in parentheses (``(SELECT ...) UNION (SELECT ...)``, or ``((SELECT ...))`` handed to a call running
it) is a statement the gate judges and the use-the-helper rule shapes, as the same query written bare is: the
parentheses only group it. One parenthesised group alone, not run as written, is a fragment another statement splices
in (a scalar subquery, a derived table's body), never judged on its own."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from threetears.enforcement.no_whole_reads import NoWholeReadsConfig, no_whole_reads_findings
from threetears.enforcement.no_whole_reads.sql import is_sql, statement_shape
from threetears.enforcement.no_whole_reads.schema import collect_schema
from threetears.enforcement.no_whole_reads.walker import scan_whole_reads

_SCHEMA = """
    DDL = (
        "CREATE TABLE IF NOT EXISTS tickets (id UUID PRIMARY KEY, v TEXT);"
        "CREATE TABLE IF NOT EXISTS agents (aid TEXT PRIMARY KEY, owner TEXT)"
    )
"""

#: each parenthesised query onto the finding it gives (None: it passes)
_QUERIES: dict[str, str | None] = {
    "(SELECT v FROM tickets WHERE v = $1) UNION (SELECT owner FROM agents WHERE aid = $2)": "non-key-where tickets",
    "(SELECT v FROM tickets WHERE id = $1) UNION (SELECT owner FROM agents WHERE owner = $2)": "non-key-where agents",
    "(SELECT v FROM tickets WHERE id = $1) UNION (SELECT owner FROM agents WHERE aid = $2)": None,
    "((SELECT v FROM tickets))": "whole-select tickets",
    "((SELECT v FROM tickets WHERE id = $1))": None,
}


@pytest.mark.parametrize(("statement", "symbol"), list(_QUERIES.items()))
def test_a_parenthesised_query_is_judged(tmp_path: Path, statement: str, symbol: str | None) -> None:
    """Flips if a statement opening with a parenthesis is not taken for SQL (so never judged), or if one keyed in
    every part is reported."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "schema.py").write_text(textwrap.dedent(_SCHEMA), encoding="utf-8")
    (src / "reads.py").write_text(
        f"def read(conn):\n    return conn.execute({statement!r}).fetchall()\n", encoding="utf-8"
    )
    (tmp_path / "_no_whole_reads_exemptions.txt").write_text("", encoding="utf-8")
    findings = no_whole_reads_findings(
        NoWholeReadsConfig(repo_root=tmp_path, src_roots=(src,), ledger_dir=tmp_path, dependency_schema=False)
    )
    if symbol is None:
        assert findings == [], findings
    else:
        assert [finding for finding in findings if f"in read: {symbol} -- " in finding], findings


@pytest.mark.parametrize(
    ("statement", "shape"),
    [
        ("(SELECT v FROM tickets WHERE id = $1) UNION (SELECT owner FROM agents WHERE aid = $2)", "point"),
        ("((SELECT v FROM tickets))", "list"),
        ("( SELECT count(*) FROM tickets WHERE id = $1 )", "count"),
    ],
)
def test_a_parenthesised_query_is_shaped_as_its_first_query(statement: str, shape: str) -> None:
    """Flips if the use-the-helper rule gives a statement opening with a parenthesis no shape (so never counts it), or
    another shape than its first query's."""
    assert statement_shape(statement) == shape


@pytest.mark.parametrize(
    "text",
    [
        "(DELETE FROM the list once it is read)",
        "(UPDATE notes SET aside)",
        "(UPDATE notes SET aside) and say why",
        "(see SELECT x FROM y)",
    ],
)
def test_parenthesised_prose_is_not_sql(text: str) -> None:
    """Flips if text opening with a parenthesis is taken for SQL when what follows is not a query: only a query may be
    written in parentheses, so a parenthesised write verb is prose."""
    assert not is_sql(text)


@pytest.mark.parametrize(
    ("text", "run", "sql"),
    [
        ("(SELECT count(*) FROM l0)", False, False),
        ("(SELECT 1 AS matched FROM t WHERE k = $1 LIMIT 9) AS capped", False, False),
        ("(SELECT count(*) FROM l0)", True, True),
        ("((SELECT v FROM t))", True, True),
        ("(SELECT v FROM t) ORDER BY v LIMIT 9", False, True),
        ("(SELECT v FROM t) UNION ALL (SELECT v FROM u)", False, True),
    ],
)
def test_one_parenthesised_group_is_a_fragment_unless_it_is_run(text: str, run: bool, sql: bool) -> None:
    """Flips if one parenthesised group (alone or aliased) not run as written is taken for a statement (so a scalar
    subquery a builder returns is judged out of the statement it is spliced into), or if one run as written, or a
    group with more after it, is not."""
    assert is_sql(text, run=run) is sql


def test_a_fragment_a_function_returns_is_not_judged(tmp_path: Path) -> None:
    """Flips if a parenthesised scalar subquery a builder returns, run by no call where it is written, is judged on
    its own (``whole-aggregate tickets``) rather than in the statement that splices it in."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "schema.py").write_text(textwrap.dedent(_SCHEMA), encoding="utf-8")
    (src / "parts.py").write_text('def counted():\n    return "(SELECT count(*) FROM tickets)"\n', encoding="utf-8")
    (tmp_path / "_no_whole_reads_exemptions.txt").write_text("", encoding="utf-8")
    findings = no_whole_reads_findings(
        NoWholeReadsConfig(repo_root=tmp_path, src_roots=(src,), ledger_dir=tmp_path, dependency_schema=False)
    )
    assert findings == [], findings


#: a builder whose template the walk cannot read (it returns one of two texts), so its placeholder stays ``{}`` in
#: the statement splicing it
_UNRESOLVED = """
def part(flag):
    return "(SELECT v FROM tickets)" if flag else "(SELECT v FROM tickets WHERE id = $1)"
"""


@pytest.mark.parametrize(
    ("statement", "symbol"),
    [
        ('f"SELECT v FROM ({part(flag)}) AS d"', "unknown-predicate d"),
        ('f"SELECT d.v FROM tickets t JOIN ({part(flag)}) d ON d.v = t.v WHERE t.id = $1"', "unknown-predicate d"),
        ('f"SELECT l.v FROM tickets t, LATERAL ({part(flag)}) l WHERE t.id = $1"', "unknown-predicate l"),
        ('f"WITH x AS ({part(flag)}) SELECT v FROM x"', "unknown-predicate x"),
        (
            'f"WITH k AS (SELECT $1::uuid AS id), x AS ({part(flag)}) SELECT v FROM x JOIN k ON true"',
            "unknown-predicate x",
        ),
        ('f"INSERT INTO tickets (id, v) SELECT id, v FROM ({part(flag)}) AS d"', "unknown-predicate d"),
    ],
)
def test_a_body_that_is_only_an_unresolved_interpolation_is_unknown(
    tmp_path: Path, statement: str, symbol: str
) -> None:
    """Flips if a FROM item or a CTE body that is only an interpolation the walk did not resolve is read as bound rows
    (so the read inside the fragment, judged nowhere where the builder writes it, passes here too), rather than as a
    read the rule cannot judge."""
    module = f"""{_UNRESOLVED}

def read(conn, flag):
    return conn.execute({statement}).fetchall()
"""
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert [finding for finding in findings if f"in read: {symbol} -- " in finding], findings


def test_a_body_spliced_from_a_local_bound_to_an_unresolved_call_is_unknown(tmp_path: Path) -> None:
    """Flips if a body that is only a local the function binds from a call the walk cannot resolve passes as bound
    rows: the walk could have resolved it in scope, and did not."""
    module = f"""{_UNRESOLVED}

def read(conn, flag):
    sub = part(flag)
    return conn.execute(f"SELECT v FROM ({{sub}}) AS d").fetchall()
"""
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert [finding for finding in findings if "in read: unknown-predicate d -- " in finding], findings


def test_a_builder_returning_a_local_it_binds_once_is_spliced_and_judged(tmp_path: Path) -> None:
    """Flips if a builder returning a local it binds once (``sql = "(SELECT ...)"; return sql``) has no template, so
    the fragment it returns is spliced as an unseen body rather than judged in the statement splicing it."""
    module = """
    def counted():
        sql = "(SELECT count(*) FROM tickets)"
        return sql


    def read(conn):
        return conn.execute(f"SELECT n FROM {counted()} AS d").fetchall()
    """
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert [finding for finding in findings if "in read: whole-aggregate tickets -- " in finding], findings
    assert not [finding for finding in findings if "unknown-predicate" in finding], findings


#: one of the platform's own helper shapes: a wrapper ordering a statement its caller hands it
_ORDERED = """
def ordered(sql):
    return f"SELECT o.* FROM ({sql}) AS o ORDER BY o.v"
"""


def test_a_body_spliced_from_a_parameter_is_its_caller_s(tmp_path: Path) -> None:
    """Flips if a wrapper splicing a parameter, an attribute of one or a join of pieces as a whole body is reported
    unseen: the text is its caller's, judged where the caller writes it."""
    module = f"""{_ORDERED}

def stepped(step):
    return f"SELECT o.* FROM ({{step.sql}}) AS o"


def unioned(legs):
    return f"SELECT * FROM ({{' UNION ALL '.join(legs)}}) AS u"


def read(conn):
    return conn.execute(ordered("SELECT v FROM tickets WHERE id = $1")).fetchall()
"""
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert findings == [], findings


@pytest.mark.parametrize(
    ("handed", "line"),
    [
        ('ordered("(SELECT v FROM tickets)")', 10),
        ('ordered(sql="(SELECT v FROM tickets)")', 10),
        ("ordered(sub)", 10),
        ("ordered(fragment())", 10),
    ],
)
def test_a_fragment_handed_to_a_helper_is_judged_where_it_is_handed(tmp_path: Path, handed: str, line: int) -> None:
    """Flips if a lone parenthesised fragment handed to a call that neither runs it nor builds a statement from it
    (a literal, a name bound to one, a builder returning one) is judged nowhere: the helper splices it from a
    parameter, which is its caller's to key."""
    module = f"""{_ORDERED}

def fragment():
    return "(SELECT v FROM tickets)"
def read(conn):
    sub = "(SELECT v FROM tickets)"
    return conn.execute({handed}).fetchall()
"""
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert [finding for finding in findings if f"src/reads.py:{line} in read: whole-select tickets -- " in finding], (
        findings
    )


def test_a_keyed_fragment_handed_to_a_helper_passes(tmp_path: Path) -> None:
    """Flips if a fragment handed to a helper is reported when it reads by key."""
    module = f"""{_ORDERED}

def read(conn):
    return conn.execute(ordered("(SELECT v FROM tickets WHERE id = $1)")).fetchall()
"""
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert findings == [], findings


def test_a_fragment_built_into_a_statement_is_not_handed_off(tmp_path: Path) -> None:
    """Flips if a fragment appended to a statement's pieces, or filled into a template, is judged on its own: the
    statement those pieces build is where it is judged."""
    module = """
    def read(conn):
        pieces = []
        pieces.append("(SELECT count(*) FROM tickets) AS n")
        template = "SELECT {} FROM agents a WHERE a.aid = $1"
        return pieces, template.format("(SELECT count(*) FROM tickets)")
    """
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert findings == [], findings


@pytest.mark.parametrize(
    "statement",
    [
        'f"SELECT v FROM ({keyed()}) AS d"',
        'f"WITH x AS ({keyed()}) SELECT v FROM x"',
        'f"SELECT v FROM ({ranked}) AS d"',
    ],
)
def test_a_body_the_walk_resolved_is_judged_where_it_is_written(tmp_path: Path, statement: str) -> None:
    """Flips if a body spliced from a statement the walk resolved (a builder returning ``SELECT ...``, a string the
    function binds once), judged where it is written, is reported unseen in the statement splicing it."""
    module = f"""
def keyed():
    return "SELECT v FROM tickets WHERE id = $1"


def read(conn):
    ranked = "SELECT v FROM tickets WHERE id = $2"
    return conn.execute({statement}).fetchall()
"""
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert findings == [], findings


@pytest.mark.parametrize(
    ("fragment", "symbol"),
    [
        ("(SELECT v FROM tickets)", "whole-select tickets"),
        ("(SELECT count(*) FROM tickets)", "whole-aggregate tickets"),
        ("(SELECT v FROM tickets WHERE id = $1)", None),
    ],
)
def test_a_fragment_a_builder_returns_is_judged_at_the_call_running_it(
    tmp_path: Path, fragment: str, symbol: str | None
) -> None:
    """Flips if one parenthesised group a builder returns, a fragment where the builder writes it, is judged nowhere
    when it is handed straight to a call running it (``conn.execute(counted())``), or is reported when keyed."""
    module = f"""
def counted():
    return {fragment!r}


def read(conn):
    return conn.execute(counted()).fetchall()
"""
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    if symbol is None:
        assert findings == [], findings
    else:
        assert [finding for finding in findings if f"in read: {symbol} -- " in finding], findings


def _gate(tmp_path: Path, module: str) -> NoWholeReadsConfig:
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    (src / "schema.py").write_text(textwrap.dedent(_SCHEMA), encoding="utf-8")
    (src / "reads.py").write_text(textwrap.dedent(module), encoding="utf-8")
    (tmp_path / "_no_whole_reads_exemptions.txt").write_text("", encoding="utf-8")
    return NoWholeReadsConfig(repo_root=tmp_path, src_roots=(src,), ledger_dir=tmp_path, dependency_schema=False)


@pytest.mark.parametrize(
    ("statement", "symbol"),
    [
        ("((SELECT v FROM tickets))", "whole-select tickets"),
        ("((SELECT v FROM tickets WHERE v = $1))", "non-key-where tickets"),
        ("((SELECT v FROM tickets WHERE id = $1))", None),
    ],
)
def test_a_parenthesised_query_bound_to_a_name_and_run_is_judged(
    tmp_path: Path, statement: str, symbol: str | None
) -> None:
    """Flips if one parenthesised group bound to a name and run through it (``sql = "((SELECT ...))";
    conn.execute(sql)``) is not judged where it is run, or is reported when keyed."""
    module = f"""
    def read(conn):
        sql = {statement!r}
        return conn.execute(sql).fetchall()
    """
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    if symbol is None:
        assert findings == [], findings
    else:
        assert [finding for finding in findings if f"in read: {symbol} -- " in finding], findings


def test_a_parenthesised_query_run_as_written_is_a_written_statement_and_a_returned_one_is_not(tmp_path: Path) -> None:
    """Flips if one parenthesised group handed straight to a call running it is not recorded among the statements
    the use-the-helper rule shapes (with its first query's shape), or if the same group a builder returns is."""
    module = """
    def read(conn):
        return conn.execute("((SELECT v FROM tickets WHERE id = $1))").fetchall()


    def counted():
        return "((SELECT v FROM tickets WHERE id = $1))"
    """
    config = _gate(tmp_path, module)
    scan = scan_whole_reads(
        config.repo_root, config.src_roots, schema=collect_schema(config.repo_root, config.src_roots)
    )
    written = {(statement.function, statement_shape(statement.text)) for statement in scan.statements}
    assert ("read", "point") in written, written
    assert not [function for function, _ in written if function == "counted"], written


def test_a_statement_bound_to_a_name_and_run_is_reported_once(tmp_path: Path) -> None:
    """Flips if a bare statement bound to a name and run through it is reported again at the call, beside where it is
    written: only a parenthesised query, a fragment where written, is judged at the call in full."""
    module = """
    def read(conn):
        sql = "SELECT v FROM tickets WHERE v = $1"
        return conn.execute(sql).fetchall()
    """
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert [finding.split(" -- ")[0] for finding in findings] == ["src/reads.py:3 in read: non-key-where tickets"], (
        findings
    )


@pytest.mark.parametrize(
    "module",
    [
        pytest.param(
            """
            def kept(flag):
                if flag:
                    sql = "SELECT v FROM tickets WHERE id = $1"
                else:
                    sql = "SELECT v FROM tickets WHERE id = $2"
                return sql


            def newest(flag):
                return kept(flag)


            def read(conn, flag):
                relation = newest(flag)
                one = conn.execute(f"SELECT v FROM ({newest(flag)}) AS d").fetchall()
                return one, conn.execute(f"SELECT v FROM ({relation}) AS d").fetchall()
            """,
            id="a-statement-in-every-branch-and-a-builder-returning-it",
        ),
        pytest.param(
            """
            class Lead:
                def __init__(self, shape):
                    self._shape = shape

                def read(self, conn):
                    shape = self._shape
                    inner, params = shape.statement().filtered()
                    return conn.execute(f"SELECT DISTINCT v FROM ({inner}) AS d ORDER BY v LIMIT 9", *params)
            """,
            id="a-local-built-from-a-parameter-s-attribute",
        ),
        pytest.param(
            """
            def counted(conn, legs, more):
                sql = " UNION ALL ".join(legs)
                if more:
                    sql = " UNION ALL ".join([*legs, *more])
                return conn.execute(f"SELECT * FROM ({sql}) AS paged ORDER BY v LIMIT 9")
            """,
            id="a-local-every-binding-of-which-joins-pieces",
        ),
        pytest.param(
            """
            KEYS = "{keys}"


            def read(conn):
                return conn.execute(f"SELECT v FROM tickets WHERE id IN (SELECT id FROM ({KEYS}))")
            """,
            id="a-constant-the-running-call-fills",
        ),
    ],
)
def test_a_body_the_walk_can_read_as_judged_elsewhere_is_not_unseen(tmp_path: Path, module: str) -> None:
    """Flips if a body the walk can tell is judged elsewhere is reported unseen: a builder's statement written in
    every branch, or returned from another builder; a local built from a parameter's attribute (tuple unpacking
    included); a local every binding of which joins pieces; a constant that is one format field the running call
    fills (``{keys}``)."""
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert not [finding for finding in findings if "unknown-predicate" in finding], findings


def test_a_body_spliced_from_the_class_s_own_unread_method_is_unknown(tmp_path: Path) -> None:
    """Flips if a body spliced from a method of the function's own class the walk cannot read (``self._sub()``) is
    taken for its caller's text: the method is the class's code, and the fragment it returns is judged nowhere."""
    module = """
    class Reads:
        def _sub(self, flag):
            return "(SELECT v FROM tickets)" if flag else "(SELECT v FROM tickets WHERE id = $1)"

        def read(self, conn, flag):
            sub = self._sub(flag)
            return conn.execute(f"SELECT v FROM ({sub}) AS d").fetchall()
    """
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert [finding for finding in findings if "in Reads.read: unknown-predicate d -- " in finding], findings


def test_a_builder_writing_an_aliased_group_is_read_as_a_from_item(tmp_path: Path) -> None:
    """Flips if a builder writing a FROM item itself (``f"({relation}) AS t"``) over a local the walk cannot read is
    spliced into its caller as bound rows: the caller's body is unseen, one level down; over an imported builder's
    statement it is judged where that builder writes it."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "relations.py").write_text(
        'def newest(flag):\n    return "SELECT v FROM tickets WHERE id = $1"\n', encoding="utf-8"
    )
    module = """
    from relations import newest


    def unread(flag):
        relation = other(flag)
        return f"({relation}) AS t"


    def judged(flag):
        relation = newest(flag)
        return f"({relation}) AS t"


    def read(conn, flag):
        conn.execute(f"SELECT v FROM {unread(flag)}")
        return conn.execute(f"SELECT v FROM {judged(flag)}")
    """
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert [finding for finding in findings if "reads.py:16 in read: unknown-predicate t -- " in finding], findings
    assert not [finding for finding in findings if "reads.py:17 " in finding], findings


@pytest.mark.parametrize("field", ["sub", "pk", "judged", "caller"])
@pytest.mark.parametrize(
    ("module", "symbol"),
    [
        pytest.param(
            """
            TEMPLATE = "SELECT v FROM ({%s}) AS d"


            def read(conn, parts):
                return conn.execute(TEMPLATE.format(**parts)).fetchall()
            """,
            "unknown-predicate d",
            id="a-constant-template-filled-by-a-mapping",
        ),
        pytest.param(
            """
            def read(conn, parts):
                return conn.execute("WITH x AS ({%s}) SELECT v FROM x".format(**parts)).fetchall()
            """,
            "unknown-predicate x",
            id="a-cte-template-filled-by-a-mapping",
        ),
        pytest.param(
            """
            def read(conn, parts):
                template = f"SELECT v FROM ({{%s}}) AS d"
                return conn.execute(template.format(**parts)).fetchall()
            """,
            "unknown-predicate d",
            id="an-f-string-spelling-the-field-as-a-literal",
        ),
    ],
)
def test_a_template_spelling_a_walk_token_is_still_unknown(
    tmp_path: Path, field: str, module: str, symbol: str
) -> None:
    """Flips if a ``str.format`` template whose body field the call leaves to a mapping passes when the field is
    named after one of the walk's own tokens (``{pk}``, ``{judged}``, ``{caller}``): the walk writes those to mark a
    placeholder it resolved, so source text spelling one would decide the judgement by a field's name. The same
    template with any other field name (``{sub}``) is reported, and so is this one."""
    findings = no_whole_reads_findings(_gate(tmp_path, module % field))
    assert [finding for finding in findings if f": {symbol} -- " in finding], findings


@pytest.mark.parametrize("field", ["sub", "pk", "judged", "caller"])
def test_a_template_field_named_after_a_walk_token_is_still_filled(tmp_path: Path, field: str) -> None:
    """Flips if escaping the walk's tokens in source text stops a keyword the call hands from filling the field it
    names (``.format(caller=TABLE)``): the statement run through the name is then read over an unknown table, never
    over the one the call fills in."""
    module = f"""
    TABLE = "tickets"


    def read(conn):
        sql = "((SELECT v FROM {{{field}}} WHERE v = $1))".format({field}=TABLE)
        return conn.execute(sql).fetchall()
    """
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert [finding.split(" -- ")[0] for finding in findings] == ["src/reads.py:7 in read: non-key-where tickets"], (
        findings
    )


@pytest.mark.parametrize(
    ("run", "symbol"),
    [
        ('text("(SELECT count(*) FROM tickets)")', "whole-aggregate tickets"),
        ('text("SELECT v FROM tickets")', "whole-select tickets"),
        ("text(sub)", "whole-aggregate tickets"),
        ("text(counted())", "whole-aggregate tickets"),
        ('text(dedent("(SELECT count(*) FROM tickets)"))', "whole-aggregate tickets"),
        ('dedent("(SELECT count(*) FROM tickets)")', "whole-aggregate tickets"),
        ('statement=text("(SELECT count(*) FROM tickets)")', "whole-aggregate tickets"),
        ('sql="(SELECT count(*) FROM tickets)"', "whole-aggregate tickets"),
        ('text("(SELECT count(*) FROM tickets WHERE id = $1)")', None),
    ],
)
def test_a_statement_a_wrapper_carries_to_the_call_running_it_is_judged(
    tmp_path: Path, run: str, symbol: str | None
) -> None:
    """Flips if a statement handed to a call running it through a wrapper that only carries its text (SQLAlchemy's
    ``text``, ``dedent``), or as the call's statement keyword, passes unjudged: the wrapper is not the call, and a lone
    parenthesised fragment or a bare head run that way reads the rows it names. Keyed, it passes."""
    module = f"""
    from textwrap import dedent

    from sqlalchemy import text


    def counted():
        return "(SELECT count(*) FROM tickets)"


    def read(conn):
        sub = "(SELECT count(*) FROM tickets)"
        return conn.execute({run}).fetchall()
    """
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    if symbol is None:
        assert findings == [], findings
    else:
        assert [finding.split(" -- ")[0] for finding in findings] == [f"src/reads.py:13 in read: {symbol}"], findings


def test_a_statement_a_wrapper_builds_and_no_call_runs_is_a_fragment(tmp_path: Path) -> None:
    """Flips if a lone parenthesised fragment wrapped in ``text`` and kept, run by no call where it is written, is
    judged on its own rather than where a statement splices it in."""
    module = """
    from sqlalchemy import text


    def counted():
        return text("(SELECT count(*) FROM tickets)")
    """
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert findings == [], findings
