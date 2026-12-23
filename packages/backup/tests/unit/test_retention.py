"""Unit tests for GFS retention (newest-backup-per-recent-period selection)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID

import pytest
from pydantic import SecretStr

from threetears.backup.config import BackupConfig
from threetears.backup.retention import BackupRecord, GfsRetention, RetentionDecision


def _rec(iso: str) -> BackupRecord:
    """A record at ``iso`` (date or datetime), keyed by the timestamp for readable assertions."""
    return BackupRecord(key=iso, created_at=datetime.fromisoformat(iso).replace(tzinfo=UTC))


def _keys(records: tuple[BackupRecord, ...]) -> set[str]:
    return {r.key for r in records}


def test_empty_input() -> None:
    decision = GfsRetention().select([])
    assert decision.keep == ()
    assert decision.delete == ()


def test_keeps_only_the_newest_backup_of_a_day() -> None:
    # three backups the same day -> the day keeps one representative (its newest).
    records = [_rec("2026-07-08T08:00"), _rec("2026-07-08T12:00"), _rec("2026-07-08T20:00")]
    decision = GfsRetention(daily=7, weekly=4, monthly=3).select(records)

    assert _keys(decision.keep) == {"2026-07-08T20:00"}
    assert _keys(decision.delete) == {"2026-07-08T08:00", "2026-07-08T12:00"}


def test_weekly_promotes_the_newest_of_each_recent_week() -> None:
    # ISO weeks 25 / 26 / 27; weekly=2 keeps the two most recent weeks' newest.
    records = [_rec("2026-06-15"), _rec("2026-06-22"), _rec("2026-06-29")]
    decision = GfsRetention(daily=1, weekly=2, monthly=1).select(records)

    assert _keys(decision.keep) == {"2026-06-29", "2026-06-22"}  # weeks 27 + 26
    assert _keys(decision.delete) == {"2026-06-15"}  # week 25 falls outside the 2-week window


def test_monthly_keeper_does_not_depend_on_the_first_of_month() -> None:
    # THE fragility fix: neither backup is the 1st or a Sunday, yet each month keeps its newest.
    # the old date-classification model would have tagged both "daily" and lost June entirely.
    records = [_rec("2026-06-17"), _rec("2026-07-15")]  # both Wednesdays, mid-month
    decision = GfsRetention(daily=1, weekly=1, monthly=2).select(records)

    assert _keys(decision.keep) == {"2026-06-17", "2026-07-15"}
    assert decision.delete == ()


def test_iso_week_grouping_is_year_boundary_safe() -> None:
    # 2026-12-28 and 2026-12-31 share ISO week 2026-W53; 2027-01-04 is ISO week 2027-W01.
    records = [_rec("2026-12-28"), _rec("2026-12-31"), _rec("2027-01-04")]
    decision = GfsRetention(daily=1, weekly=2, monthly=2).select(records)

    # newest of W53 is the 31st (not the 28th), plus the new-year week; the 28th is redundant.
    assert _keys(decision.keep) == {"2027-01-04", "2026-12-31"}
    assert _keys(decision.delete) == {"2026-12-28"}


def test_keep_and_delete_partition_the_input() -> None:
    records = [_rec(f"2026-07-{d:02d}") for d in range(1, 21)]
    decision = GfsRetention(daily=3, weekly=2, monthly=1).select(records)

    assert _keys(decision.keep).isdisjoint(_keys(decision.delete))
    assert _keys(decision.keep) | _keys(decision.delete) == _keys(tuple(records))
    assert len(decision.keep) + len(decision.delete) == len(records)


def test_tiers_union_without_duplicates() -> None:
    # the newest backup is simultaneously the day/week/month keeper — it appears once.
    records = [_rec("2026-07-10"), _rec("2026-07-13")]
    decision = GfsRetention(daily=7, weekly=4, monthly=3).select(records)

    kept = [r.key for r in decision.keep]
    assert len(kept) == len(set(kept))  # no record kept twice despite qualifying under many tiers
    assert set(kept) == {"2026-07-10", "2026-07-13"}


def test_select_does_not_mutate_input() -> None:
    records = [_rec("2026-07-09"), _rec("2026-07-01")]
    snapshot = list(records)
    GfsRetention().select(records)
    assert records == snapshot


def test_input_order_does_not_matter() -> None:
    policy = GfsRetention(daily=1, weekly=1, monthly=1)
    ascending = [_rec("2026-07-07T01:00"), _rec("2026-07-07T02:00"), _rec("2026-07-07T03:00")]

    keep_ascending = _keys(policy.select(ascending).keep)
    keep_descending = _keys(policy.select(list(reversed(ascending))).keep)

    assert keep_ascending == keep_descending == {"2026-07-07T03:00"}  # newest wins regardless


def test_from_config() -> None:
    config = BackupConfig(passphrase=SecretStr("pw"), retention_daily=1, retention_weekly=1, retention_monthly=1)
    policy = GfsRetention.from_config(config)
    # six backups in one ISO week + month -> daily/weekly/monthly all collapse to the newest.
    records = [_rec(f"2026-07-{d:02d}") for d in (6, 7, 8, 9, 10, 11)]
    decision = policy.select(records)
    assert _keys(decision.keep) == {"2026-07-11"}


@pytest.mark.parametrize("field", ["daily", "weekly", "monthly"])
def test_rejects_zero_retention(field: str) -> None:
    with pytest.raises(ValueError, match=field):
        GfsRetention(**{field: 0})


# ---------------------------------------------------------------------- eligible: judge only verified backups


def test_eligible_none_judges_every_record_as_before() -> None:
    records = [_rec(f"2026-07-{d:02d}") for d in range(1, 21)]
    policy = GfsRetention(daily=3, weekly=2, monthly=1)

    unset = policy.select(records)
    explicit = policy.select(records, eligible=None)

    assert explicit == unset
    assert explicit.not_judged == ()
    assert _keys(explicit.keep) | _keys(explicit.delete) == _keys(tuple(records))


def test_failed_nights_keep_the_older_verified_backup_and_delete_none_of_themselves() -> None:
    # the 1st and 2nd restored; the 3rd..9th failed verification. Judged over everything, daily=3
    # keeps the 7th..9th and deletes both backups that restore.
    verified = ["2026-07-01", "2026-07-02"]
    failed = [f"2026-07-{d:02d}" for d in range(3, 10)]
    records = [_rec(iso) for iso in verified + failed]
    policy = GfsRetention(daily=3, weekly=1, monthly=1)

    everything = policy.select(records)
    assert _keys(everything.delete) >= set(verified), "the defect: judging every listing prunes the verified"

    decision = policy.select(records, eligible=verified)

    assert _keys(decision.keep) == set(verified)
    assert decision.delete == ()
    assert _keys(decision.not_judged) == set(failed)


def test_an_unjudged_record_never_occupies_a_slot() -> None:
    # daily=1: the newest JUDGED day keeps its backup. The unjudged 9th is newer and the same week
    # and month, so if it took a slot the 8th would be pushed to delete.
    records = [_rec("2026-07-07"), _rec("2026-07-08"), _rec("2026-07-09")]
    decision = GfsRetention(daily=1, weekly=1, monthly=1).select(records, eligible={"2026-07-07", "2026-07-08"})

    assert _keys(decision.keep) == {"2026-07-08"}
    assert _keys(decision.delete) == {"2026-07-07"}
    assert _keys(decision.not_judged) == {"2026-07-09"}


def test_keep_delete_and_not_judged_partition_the_input() -> None:
    records = [_rec(f"2026-07-{d:02d}") for d in range(1, 21)]
    eligible = {f"2026-07-{d:02d}" for d in range(1, 21, 2)}
    decision = GfsRetention(daily=3, weekly=2, monthly=1).select(records, eligible=eligible)

    keep, delete, not_judged = _keys(decision.keep), _keys(decision.delete), _keys(decision.not_judged)
    assert keep | delete == eligible
    assert not_judged == _keys(tuple(records)) - eligible
    assert len(decision.keep) + len(decision.delete) + len(decision.not_judged) == len(records)
    assert [r.key for r in decision.not_judged] == sorted(not_judged, reverse=True), "newest first, like keep"


def test_an_eligible_key_naming_no_record_is_ignored() -> None:
    records = [_rec("2026-07-07"), _rec("2026-07-08")]
    decision = GfsRetention(daily=1, weekly=1, monthly=1).select(
        records, eligible=["2026-07-07", "2026-07-08", "2026-06-01-already-gone"]
    )

    assert _keys(decision.keep) == {"2026-07-08"}
    assert _keys(decision.delete) == {"2026-07-07"}
    assert decision.not_judged == ()


def _no_match_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and r.getMessage().startswith("retention eligible matched no listed backup")
    ]


def test_an_eligible_matching_no_listed_backup_warns_with_counts_and_samples(caplog: pytest.LogCaptureFixture) -> None:
    # run ids handed where object keys are wanted: every night judges nothing, so the first one says so
    records = [_rec("2026-07-07"), _rec("2026-07-08")]
    eligible = ["019470a8-b5c3-7def-8123-456789abcdef", "019470a8-b5c3-7def-8123-456789abcdf0"]
    with caplog.at_level(logging.INFO, logger="threetears.backup.retention"):
        decision = GfsRetention(daily=1, weekly=1, monthly=1).select(records, eligible=eligible)

    assert decision.keep == () and decision.delete == ()
    [warning] = _no_match_warnings(caplog)
    assert warning.extra_data == {  # type: ignore[attr-defined]
        "listed": 2,
        "eligible": 2,
        "sample_listed_key": "2026-07-08",
        "sample_eligible_key": "019470a8-b5c3-7def-8123-456789abcdef",
    }


@pytest.mark.parametrize(
    "eligible",
    [["2026-07-08", "2026-06-01-already-gone"], []],
    ids=["one-key-matches", "empty-judges-nothing-by-design"],
)
def test_an_eligible_matching_a_listed_backup_does_not_warn(
    caplog: pytest.LogCaptureFixture, eligible: list[str]
) -> None:
    records = [_rec("2026-07-07"), _rec("2026-07-08")]
    with caplog.at_level(logging.INFO, logger="threetears.backup.retention"):
        GfsRetention(daily=1, weekly=1, monthly=1).select(records, eligible=eligible)

    assert _no_match_warnings(caplog) == []


def test_empty_eligible_judges_nothing_and_deletes_nothing() -> None:
    records = [_rec(f"2026-07-{d:02d}") for d in range(1, 11)]
    decision = GfsRetention(daily=1, weekly=1, monthly=1).select(records, eligible=())

    assert decision.keep == ()
    assert decision.delete == ()
    assert _keys(decision.not_judged) == _keys(tuple(records))


@pytest.mark.parametrize("eligible", ["2026-07-08", b"2026-07-08"])
def test_a_string_eligible_is_refused(eligible: object) -> None:
    # a str is a Collection[str] of its characters: accepted, it would judge nothing and say nothing.
    records = [_rec("2026-07-08")]
    with pytest.raises(TypeError, match="not one"):
        GfsRetention().select(records, eligible=eligible)  # type: ignore[arg-type]


def test_a_non_str_eligible_key_is_refused() -> None:
    # a UUID never equals the str key a ClusterBackup set's record carries, so it would judge nothing.
    backup_id = UUID("019470a8-b5c3-7def-8123-456789abcdef")
    records = [BackupRecord(key=str(backup_id), created_at=datetime(2026, 7, 8, tzinfo=UTC))]
    with pytest.raises(TypeError, match="must be str"):
        GfsRetention().select(records, eligible=[backup_id])  # type: ignore[list-item]


def test_a_decision_built_without_not_judged_still_constructs() -> None:
    record = _rec("2026-07-08")
    decision = RetentionDecision(keep=(record,), delete=())
    assert decision.not_judged == ()
