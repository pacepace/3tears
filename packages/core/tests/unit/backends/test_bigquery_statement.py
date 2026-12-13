"""a statement written for Postgres, as the BigQuery store sends it: placeholders, names, literals and casts."""

from __future__ import annotations

import pytest

from threetears.core.backends.bigquery.statement import googlesql, named_columns


class TestPlaceholders:
    def test_each_placeholder_becomes_a_named_parameter(self) -> None:
        told = googlesql("UPDATE t SET value = $1 WHERE id = $2")
        assert told.sql == "UPDATE t SET value = @p1 WHERE id = @p2"
        assert told.cast_types == {}

    def test_a_placeholder_used_twice_names_one_parameter(self) -> None:
        assert googlesql("SELECT $1 AS a, $1 AS b, $12 AS c").sql == "SELECT @p1 AS a, @p1 AS b, @p12 AS c"

    def test_a_dollar_number_inside_a_literal_is_no_placeholder(self) -> None:
        assert googlesql("SELECT 'over $1 billion' AS t, $1 AS v").sql == "SELECT 'over $1 billion' AS t, @p1 AS v"

    def test_a_dollar_number_inside_a_comment_is_no_placeholder(self) -> None:
        told = googlesql("SELECT $1 -- not $2\n/* nor $3 */ FROM t")
        assert told.sql == "SELECT @p1 -- not $2\n/* nor $3 */ FROM t"

    def test_a_null_parameter_with_no_known_type_is_written_as_null(self) -> None:
        told = googlesql("UPDATE t SET a = $1, b = $2 WHERE id = $3", untyped_nulls={2})
        assert told.sql == "UPDATE t SET a = @p1, b = NULL WHERE id = @p3"


class TestNames:
    def test_a_quoted_name_is_quoted_with_backticks(self) -> None:
        assert googlesql('SELECT t."value" FROM "things" AS t').sql == "SELECT t.`value` FROM `things` AS t"

    def test_a_doubled_quote_in_a_name_is_one_quote(self) -> None:
        assert googlesql('SELECT "a""b" FROM t').sql == 'SELECT `a"b` FROM t'

    def test_a_backtick_or_a_backslash_in_a_name_is_escaped(self) -> None:
        assert googlesql('SELECT "a`b\\c" FROM t').sql == "SELECT `a\\`b\\\\c` FROM t"

    def test_a_hash_outside_a_literal_is_refused(self) -> None:
        # GoogleSQL reads # as a comment to the line's end: a Postgres operator holding one would lose the rest
        with pytest.raises(ValueError, match="#"):
            googlesql("SELECT doc #>> '{a}' FROM t")
        assert googlesql("SELECT '#1' FROM t").sql == "SELECT '#1' FROM t"


class TestLiterals:
    def test_a_doubled_quote_in_a_literal_is_escaped(self) -> None:
        assert googlesql("SELECT 'it''s'").sql == r"SELECT 'it\'s'"

    def test_a_backslash_in_a_literal_stays_a_backslash(self) -> None:
        # a Postgres standard string holds a backslash as itself; GoogleSQL reads one as an escape
        assert googlesql(r"SELECT 'a\nb'").sql == r"SELECT 'a\\nb'"

    def test_a_newline_in_a_literal_is_escaped(self) -> None:
        # GoogleSQL takes no raw newline in a one-line string
        assert googlesql("SELECT 'a\nb'").sql == r"SELECT 'a\nb'"

    def test_an_escape_string_keeps_its_escapes(self) -> None:
        assert googlesql(r"SELECT E'a\nb''c'").sql == r"SELECT 'a\nb\'c'"

    def test_a_dollar_quoted_string_becomes_a_literal(self) -> None:
        assert googlesql("SELECT $$it's $1$$ AS t").sql == r"SELECT 'it\'s $1' AS t"
        assert googlesql("SELECT $tag$a\\b$tag$").sql == r"SELECT 'a\\b'"


class TestCasts:
    def test_a_cast_on_a_placeholder_types_the_parameter(self) -> None:
        told = googlesql("SELECT value FROM t WHERE id = $1::text AND doc = $2::jsonb")
        assert told.sql == "SELECT value FROM t WHERE id = @p1 AND doc = @p2"
        assert told.cast_types == {1: "STRING", 2: "JSON"}

    def test_a_null_parameter_keeps_the_type_its_cast_names(self) -> None:
        told = googlesql("UPDATE t SET at = $1::timestamptz WHERE id = $2", untyped_nulls={1})
        assert told.sql == "UPDATE t SET at = CAST(NULL AS TIMESTAMP) WHERE id = @p2"

    def test_a_cast_on_a_column_becomes_a_cast_expression(self) -> None:
        assert googlesql("SELECT n::text FROM t").sql == "SELECT CAST(n AS STRING) FROM t"
        assert googlesql('SELECT t."n"::bigint FROM t').sql == "SELECT CAST(t.`n` AS INT64) FROM t"

    def test_a_cast_on_a_literal_or_a_number(self) -> None:
        assert googlesql("SELECT '7'::int, 7::text").sql == "SELECT CAST('7' AS INT64), CAST(7 AS STRING)"

    def test_a_cast_on_a_bracketed_expression_or_a_call(self) -> None:
        assert googlesql("SELECT (a + b)::text FROM t").sql == "SELECT CAST((a + b) AS STRING) FROM t"
        assert googlesql("SELECT lower(a)::text FROM t").sql == "SELECT CAST(lower(a) AS STRING) FROM t"
        assert googlesql("SELECT f(g(a), (b))::text FROM t").sql == "SELECT CAST(f(g(a), (b)) AS STRING) FROM t"

    def test_casts_in_a_row_nest(self) -> None:
        assert googlesql("SELECT n::text::bytea FROM t").sql == "SELECT CAST(CAST(n AS STRING) AS BYTES) FROM t"

    def test_a_precision_is_kept_and_an_array_is_an_array(self) -> None:
        assert googlesql("SELECT n::numeric(12, 2) FROM t").sql == "SELECT CAST(n AS NUMERIC(12, 2)) FROM t"
        told = googlesql("SELECT 1 FROM t WHERE id IN UNNEST($1::text[])")
        assert told.sql == "SELECT 1 FROM t WHERE id IN UNNEST(@p1)"
        assert told.cast_types == {1: "ARRAY<STRING>"}

    def test_a_type_of_two_words_is_read_whole(self) -> None:
        assert googlesql("SELECT n::double precision FROM t").sql == "SELECT CAST(n AS FLOAT64) FROM t"
        assert googlesql("SELECT n::timestamp with time zone FROM t").sql == "SELECT CAST(n AS TIMESTAMP) FROM t"

    def test_a_type_bigquery_has_no_form_of_is_refused_naming_it(self) -> None:
        with pytest.raises(ValueError, match="tsvector"):
            googlesql("SELECT body::tsvector FROM t")

    def test_a_cast_with_nothing_before_it_is_refused(self) -> None:
        with pytest.raises(ValueError, match="nothing to cast"):
            googlesql("SELECT a, ::text FROM t")
        with pytest.raises(ValueError, match="nothing to cast"):
            googlesql("::text")

    def test_a_double_colon_inside_a_literal_is_text(self) -> None:
        assert googlesql("SELECT 'a::text'").sql == "SELECT 'a::text'"


class TestTypes:
    @pytest.mark.parametrize(
        ("postgres", "google"),
        [
            ("text", "STRING"),
            ("varchar", "STRING"),
            ("character varying", "STRING"),
            ("uuid", "STRING"),
            ("int", "INT64"),
            ("integer", "INT64"),
            ("smallint", "INT64"),
            ("bigint", "INT64"),
            ("int4", "INT64"),
            ("int8", "INT64"),
            ("bool", "BOOL"),
            ("boolean", "BOOL"),
            ("numeric", "NUMERIC"),
            ("decimal", "NUMERIC"),
            ("numeric(12,2)", "NUMERIC(12, 2)"),
            ("real", "FLOAT64"),
            ("float8", "FLOAT64"),
            ("double precision", "FLOAT64"),
            ("timestamptz", "TIMESTAMP"),
            ("timestamp with time zone", "TIMESTAMP"),
            ("timestamp", "DATETIME"),
            ("timestamp without time zone", "DATETIME"),
            ("date", "DATE"),
            ("varchar(8)", "STRING(8)"),
            ("bytea", "BYTES"),
            ("json", "JSON"),
            ("jsonb", "JSON"),
            ("TEXT[]", "ARRAY<STRING>"),
            ("pg_catalog.int8", "INT64"),
        ],
    )
    def test_a_postgres_type_has_one_googlesql_form(self, postgres: str, google: str) -> None:
        assert googlesql(f"SELECT n::{postgres} FROM t").sql == f"SELECT CAST(n AS {google}) FROM t"

    @pytest.mark.parametrize("postgres", ["tsvector", "public.vector", "interval", "regclass"])
    def test_a_type_with_no_form_is_refused(self, postgres: str) -> None:
        with pytest.raises(ValueError, match="no BigQuery form"):
            googlesql(f"SELECT n::{postgres} FROM t")

    def test_a_parameter_type_carries_no_precision(self) -> None:
        # a query parameter is typed by the bare type; a precision belongs to a CAST or a column
        told = googlesql("SELECT $1::numeric(12, 2) AS n, $2::varchar(8) AS s")
        assert told.cast_types == {1: "NUMERIC", 2: "STRING"}


class TestConstructsPostgresAloneHas:
    @pytest.mark.parametrize(
        ("statement", "named"),
        [
            ("INSERT INTO t (id) VALUES ($1) ON CONFLICT (id) DO NOTHING", "ON CONFLICT"),
            ("insert into t (id) values ($1) on  conflict do nothing", "ON CONFLICT"),
            ("INSERT INTO t (id) VALUES ($1) ON CONFLICT ON CONSTRAINT t_pkey DO NOTHING", "ON CONFLICT"),
            ("UPDATE t SET a = $1 WHERE id = $2 RETURNING id", "RETURNING"),
            ("DELETE FROM t WHERE id = $1 returning *", "RETURNING"),
            ("SELECT DISTINCT ON (a) a, b FROM t ORDER BY a, b", "DISTINCT ON"),
            ("SELECT id FROM t WHERE id = $1 FOR UPDATE", "FOR UPDATE"),
            ("SELECT id FROM t FOR /* held */ UPDATE SKIP LOCKED", "FOR UPDATE"),
            ("SELECT id FROM t FOR NO KEY UPDATE", "FOR NO KEY UPDATE"),
            ("SELECT id FROM t FOR SHARE", "FOR SHARE"),
            ("SELECT id FROM t FOR KEY SHARE", "FOR KEY SHARE"),
        ],
    )
    def test_a_construct_with_no_googlesql_form_is_refused_naming_it(self, statement: str, named: str) -> None:
        with pytest.raises(ValueError, match=f"{named} has no BigQuery form"):
            googlesql(statement)

    @pytest.mark.parametrize(
        "statement",
        [
            "SELECT 'ON CONFLICT RETURNING FOR UPDATE' FROM t",
            'SELECT "returning" FROM t',
            "SELECT a FROM t -- for update\n",
            "SELECT DISTINCT on_hand, returning_customer FROM t JOIN u ON t.id = u.id",
            "SELECT conflict FROM t JOIN u ON conflict = u.id",
        ],
    )
    def test_the_words_in_a_literal_a_name_or_a_comment_are_not_the_construct(self, statement: str) -> None:
        googlesql(statement)


class TestEveryElement:
    def test_equal_to_any_element_is_in_unnest(self) -> None:
        translated = googlesql("SELECT * FROM t WHERE id = ANY($1::uuid[])")
        assert translated.sql == "SELECT * FROM t WHERE id IN UNNEST(@p1)"
        assert translated.cast_types == {1: "ARRAY<STRING>"}

    def test_the_operator_may_stand_against_the_word(self) -> None:
        assert googlesql("SELECT 1 FROM t WHERE a=any ($1)").sql == "SELECT 1 FROM t WHERE a IN UNNEST ($1)".replace(
            "$1", "@p1"
        )

    @pytest.mark.parametrize("operator", ["<>", "!="])
    def test_unequal_to_all_elements_is_not_in_unnest(self, operator: str) -> None:
        assert googlesql(f"SELECT 1 FROM t WHERE a {operator} ALL($1)").sql == (
            "SELECT 1 FROM t WHERE a NOT IN UNNEST(@p1)"
        )

    def test_over_a_query_it_is_in_the_query(self) -> None:
        assert googlesql("SELECT 1 FROM t WHERE a = ANY(SELECT b FROM u)").sql == (
            "SELECT 1 FROM t WHERE a IN(SELECT b FROM u)"
        )
        assert googlesql("SELECT 1 FROM t WHERE a <> ALL (WITH w AS (SELECT 1) SELECT * FROM w)").sql == (
            "SELECT 1 FROM t WHERE a NOT IN (WITH w AS (SELECT 1) SELECT * FROM w)"
        )

    @pytest.mark.parametrize("comparison", ["< ANY", "= ALL", ">= ANY", "<> ANY"])
    def test_any_other_comparison_with_every_element_is_refused_naming_it(self, comparison: str) -> None:
        with pytest.raises(ValueError, match=f"{comparison} has no BigQuery form"):
            googlesql(f"SELECT 1 FROM t WHERE a {comparison}($1)")

    def test_the_word_under_no_comparison_is_left_as_written(self) -> None:
        assert googlesql("SELECT 1 FROM t WHERE a LIKE ANY ('x%', 'y%')").sql == (
            "SELECT 1 FROM t WHERE a LIKE ANY ('x%', 'y%')"
        )
        assert googlesql("SELECT ALL a FROM t").sql == "SELECT ALL a FROM t"


class TestTheColumnsAStatementSetsItsPlaceholdersAgainst:
    def test_a_comparison_and_an_assignment_name_their_column(self) -> None:
        names, against = named_columns('UPDATE Things SET data = $1, "Label" = $2 WHERE id = $3 AND n >= $4')
        assert names == {"update", "things", "set", "data", "Label", "where", "id", "and", "n"}
        assert against == {
            1: {("data", False)},
            2: {("Label", False)},
            3: {("id", False)},
            4: {("n", False)},
        }

    def test_a_placeholder_written_first_names_the_column_after_it(self) -> None:
        assert named_columns('SELECT 1 FROM t WHERE $1 = t.id AND $2 <> u."n"')[1] == {
            1: {("id", False)},
            2: {("n", False)},
        }

    def test_a_null_safe_comparison_names_its_column(self) -> None:
        assert named_columns("UPDATE t SET a = $1 WHERE b IS NOT DISTINCT FROM $2 AND c IS DISTINCT FROM $3")[1] == {
            1: {("a", False)},
            2: {("b", False)},
            3: {("c", False)},
        }

    def test_every_element_and_a_list_name_their_column(self) -> None:
        assert named_columns("SELECT 1 FROM t WHERE id = ANY($1) AND n <> ALL ($2) AND a IN ($3, 'x', $4)")[1] == {
            1: {("id", True)},
            2: {("n", True)},
            3: {("a", False)},
            4: {("a", False)},
        }
        assert named_columns("SELECT 1 FROM t WHERE a NOT IN ($1)")[1] == {1: {("a", False)}}

    def test_an_insert_names_each_values_column_by_its_place(self) -> None:
        assert named_columns('INSERT INTO t (id, "data", n) VALUES ($1, $2::jsonb, 7), ($3, lower($4), $5)')[1] == {
            1: {("id", False)},
            2: {("data", False)},
            3: {("id", False)},
            5: {("n", False)},
        }

    def test_an_insert_from_a_query_names_no_column_by_place(self) -> None:
        assert named_columns("INSERT INTO t (id, n) SELECT $1, $2")[1] == {}

    def test_a_placeholder_used_twice_is_set_against_both_columns(self) -> None:
        assert named_columns("SELECT 1 FROM t WHERE a = $1 OR b = $1")[1] == {1: {("a", False), ("b", False)}}

    def test_a_placeholder_against_no_column_is_not_named(self) -> None:
        assert named_columns("SELECT lower(a) = $1, $2 + 1 FROM t LIMIT $3")[1] == {}
