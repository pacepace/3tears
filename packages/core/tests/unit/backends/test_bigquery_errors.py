"""how the BigQuery store raises a refusal as Postgres raises it."""

from __future__ import annotations

import asyncpg
import pytest
from google.api_core import exceptions as google_exceptions

from packages.core.tests.unit.backends.bigquery_refusals import google_refusal
from threetears.core.backends.bigquery.errors import (
    as_postgres,
    blocking_job,
    is_concurrent_abort,
    is_table_newer_than_transaction,
    transaction_expired,
    transaction_failed,
    unique_violation,
    unique_violation_text,
)


def test_a_raised_uniqueness_marker_is_a_unique_violation() -> None:
    refusal = google_refusal(google_exceptions.BadRequest, f"{unique_violation_text('users_email_key')} at [3:1]")
    error = as_postgres(refusal)
    assert isinstance(error, asyncpg.UniqueViolationError)
    assert error.sqlstate == "23505"
    assert "users_email_key" in str(error)


def test_the_marker_names_the_constraint_and_nothing_after_it() -> None:
    refusal = google_refusal(
        google_exceptions.BadRequest, "Query error: 3tears:23505:l3c_unique_pkey; reason: invalidQuery"
    )
    error = as_postgres(refusal)
    assert isinstance(error, asyncpg.UniqueViolationError)
    assert str(error) == 'duplicate key value violates unique constraint "l3c_unique_pkey"'


def test_a_null_in_a_required_column_is_a_not_null_violation() -> None:
    refusal = google_refusal(google_exceptions.BadRequest, "Required field name cannot be null")
    error = as_postgres(refusal)
    assert isinstance(error, asyncpg.NotNullViolationError)
    assert error.sqlstate == "23502"
    assert str(error) == 'null value in column "name" violates not-null constraint'


@pytest.mark.parametrize(
    "message",
    [
        "Transaction is aborted due to concurrent update against table p.d.t. Transaction ID: x",
        "Could not serialize access to table p:d.t due to concurrent update",
    ],
)
def test_a_concurrent_update_abort_is_a_serialization_failure(message: str) -> None:
    refusal = google_refusal(google_exceptions.BadRequest, message)
    assert is_concurrent_abort(refusal)
    error = as_postgres(refusal)
    assert isinstance(error, asyncpg.SerializationError)
    assert error.sqlstate == "40001"
    assert message in str(error)


def test_any_other_refusal_is_left_as_it_is() -> None:
    refusal = google_refusal(google_exceptions.BadRequest, "Syntax error: Unexpected keyword FROM at [1:8]")
    assert as_postgres(refusal) is None
    assert not is_concurrent_abort(refusal)


def test_an_error_that_is_not_bigquerys_is_left_as_it_is() -> None:
    assert as_postgres(ValueError("Required field name cannot be null")) is None
    assert not is_concurrent_abort(ValueError("Could not serialize access to table t"))


def test_a_concurrent_abort_names_the_job_that_blocked_it() -> None:
    refusal = (
        "Transaction is aborted due to concurrent update against table a-project:data.things__tt3_lock. "
        "Transaction ID: 6b20a4ce. Blocking job: a-project:US.tt3_9ea33f70b69a4df6 under transaction: 6b20b5ab. at [3:1]"
    )
    assert blocking_job(refusal) == ("a-project", "US", "tt3_9ea33f70b69a4df6")
    assert blocking_job("example.com:a-project:us-east1.job_1 x") is None
    named = blocking_job("Blocking job: example.com:a-project:us-east1.job_1 under transaction: 1.")
    assert named == ("example.com:a-project", "us-east1", "job_1")


def test_the_errors_the_store_raises_itself_are_postgres_classes() -> None:
    held = unique_violation("things_pkey")
    assert isinstance(held, asyncpg.UniqueViolationError)
    failed = transaction_failed()
    assert isinstance(failed, asyncpg.InFailedSQLTransactionError)
    expired = transaction_expired(300)
    assert isinstance(expired, asyncpg.PostgresError)
    assert expired.sqlstate == "25P04"
    assert "300 seconds" in str(expired)


def test_a_constraint_name_that_cannot_be_read_back_is_refused() -> None:
    with pytest.raises(ValueError, match="constraint name"):
        unique_violation_text("users email; key")


class TestATableNewerThanTheTransaction:
    def test_a_time_travel_refusal_is_one(self) -> None:
        refusal = google_refusal(
            google_exceptions.BadRequest,
            "Invalid time travel timestamp 1765650000000 for table proj:ds.things@1765650000000",
        )
        assert is_table_newer_than_transaction(refusal)

    def test_a_table_not_found_is_one_only_for_a_table_stored_since(self) -> None:
        refusal = google_refusal(
            google_exceptions.BadRequest,
            "Not found: Table proj:ds.things__tt3_lock was not found in location US at [2:1]",
        )
        assert is_table_newer_than_transaction(refusal, ["things"])
        assert not is_table_newer_than_transaction(refusal, ["others"])
        assert not is_table_newer_than_transaction(refusal)

    def test_another_refusal_is_not_one(self) -> None:
        assert not is_table_newer_than_transaction(google_refusal(google_exceptions.BadRequest, "no"), ["things"])
        assert not is_table_newer_than_transaction(ValueError("Invalid time travel timestamp"))
