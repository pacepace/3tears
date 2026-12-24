"""Grandfather-father-son (GFS) retention for backup pruning.

The policy keeps, for each tier, the **newest backup of each of the most recent N periods**: the
newest per calendar *day* for ``daily`` days, the newest per ISO *week* for ``weekly`` weeks, and
the newest per calendar *month* for ``monthly`` months. A backup survives if it is the
newest-in-its-period for any tier still inside that tier's window; the kept sets are unioned.

This is deliberately *period-based*, not date-classification-based. An earlier model tagged a
backup as monthly/weekly only if it happened to fall on the 1st / a Sunday -- so a schedule that
ever missed those days left a month or week with no keeper. Promoting the newest backup *within*
each period instead means every populated day/week/month keeps a representative regardless of when
in the period the backup ran.

:meth:`GfsRetention.select` is pure (records in, keep/delete split out, nothing mutated) so the
engine can dry-run a prune before deleting anything. The record is a small generic value
(:class:`BackupRecord`), so this composes over an ``ObjectStore`` listing as readily as a DB table.

A listing cannot tell a backup that restores from one that does not. A caller that knows which ones
passed restore verification names them in ``eligible``: the policy then judges only those, and every
other listed backup is reported in :attr:`RetentionDecision.not_judged` and left alone. Without it,
a run of nights whose backups failed verification would fill the newest daily/weekly/monthly slots
and push the older backups that restore out of the window, trading restorable backups for
unrestorable ones.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import datetime

from threetears.observe import get_logger

from threetears.backup.config import BackupConfig

__all__ = ["BackupRecord", "GfsRetention", "RetentionDecision"]

log = get_logger(__name__)

#: a period identity derived from a timestamp (calendar day, ISO week, or calendar month).
_PeriodKey = tuple[int, ...]


@dataclass(frozen=True, slots=True)
class BackupRecord:
    """One backup as retention sees it: a key, when it was made, and its size."""

    key: str
    created_at: datetime
    size_bytes: int = 0


@dataclass(frozen=True, slots=True)
class RetentionDecision:
    """The outcome of applying a policy: what to keep, what to prune, and what was not judged.

    ``keep`` and ``delete`` hold only judged records. ``not_judged`` holds the listed records the
    caller's ``eligible`` left out: the policy neither kept nor deleted them, and retention never
    deletes them; removing one is the caller's own explicit delete.
    """

    keep: tuple[BackupRecord, ...]
    delete: tuple[BackupRecord, ...]
    not_judged: tuple[BackupRecord, ...] = ()


def _day_key(when: datetime) -> _PeriodKey:
    return (when.year, when.month, when.day)


def _week_key(when: datetime) -> _PeriodKey:
    iso = when.isocalendar()  # ISO week is year-boundary safe (late Dec can be week 1 of next year)
    return (iso.year, iso.week)


def _month_key(when: datetime) -> _PeriodKey:
    return (when.year, when.month)


class GfsRetention:
    """A grandfather-father-son retention policy (newest backup per recent day/week/month).

    :param daily: number of recent days to keep a backup for (>= 1).
    :param weekly: number of recent ISO weeks to keep a backup for (>= 1).
    :param monthly: number of recent months to keep a backup for (>= 1).
    """

    def __init__(self, *, daily: int = 7, weekly: int = 4, monthly: int = 3) -> None:
        for label, value in (("daily", daily), ("weekly", weekly), ("monthly", monthly)):
            if value < 1:
                raise ValueError(f"{label} retention must be >= 1")
        self._daily = daily
        self._weekly = weekly
        self._monthly = monthly

    @classmethod
    def from_config(cls, config: BackupConfig) -> GfsRetention:
        """Build the policy from a :class:`BackupConfig`."""
        return cls(
            daily=config.retention_daily,
            weekly=config.retention_weekly,
            monthly=config.retention_monthly,
        )

    def select(self, records: Iterable[BackupRecord], *, eligible: Collection[str] | None = None) -> RetentionDecision:
        """Split records into keep/delete by the newest-per-period policy.

        :param records: the candidate backups (any order).
        :param eligible: the keys of the records the policy may judge, or ``None`` to judge every
            record. A record whose key is not in it occupies no slot, displaces no judged record and
            lands in ``not_judged``, never in ``delete``. A key naming no record is ignored (that
            backup may already be gone); an empty collection judges nothing.
        :return: the keep/delete/not_judged decision (input records preserved, never mutated).
        :raises TypeError: when ``eligible`` is a ``str`` or ``bytes`` (a string is a collection
            of its characters and would judge nothing), or holds a key that is not a ``str``
            (it could never match a record's key).
        """
        ordered = sorted(records, key=lambda r: (r.created_at, r.key), reverse=True)
        judged, not_judged = _split_eligible(ordered, eligible)
        daily = self._period_keepers(judged, _day_key, self._daily)
        weekly = self._period_keepers(judged, _week_key, self._weekly)
        monthly = self._period_keepers(judged, _month_key, self._monthly)
        keep_keys = daily | weekly | monthly

        keep = tuple(r for r in judged if r.key in keep_keys)
        delete = tuple(r for r in judged if r.key not in keep_keys)
        log.info(
            "gfs retention evaluated",
            extra={
                "extra_data": {
                    "keep": len(keep),
                    "delete": len(delete),
                    "not_judged": len(not_judged),
                    "daily_keepers": len(daily),
                    "weekly_keepers": len(weekly),
                    "monthly_keepers": len(monthly),
                }
            },
        )
        return RetentionDecision(keep=keep, delete=delete, not_judged=not_judged)

    @staticmethod
    def _period_keepers(
        ordered: list[BackupRecord],
        period_of: Callable[[datetime], _PeriodKey],
        keep_periods: int,
    ) -> set[str]:
        """Keys of the newest backup in each of the ``keep_periods`` most recent populated periods.

        ``ordered`` is newest-first, so the first record seen for a period *is* that period's newest,
        and periods are first-seen in most-recent-first order.
        """
        newest_in_period: dict[_PeriodKey, str] = {}
        for record in ordered:
            newest_in_period.setdefault(period_of(record.created_at), record.key)
        recent_periods = list(newest_in_period)[:keep_periods]
        return {newest_in_period[period] for period in recent_periods}


def _split_eligible(
    ordered: list[BackupRecord], eligible: Collection[str] | None
) -> tuple[list[BackupRecord], tuple[BackupRecord, ...]]:
    """Split ``ordered`` into the records the policy judges and the ones it must leave alone.

    The order of ``ordered`` is kept in both parts. A non-empty ``eligible`` that matches none of the listed records
    logs a WARNING with both counts and a sample key of each, since a key in the wrong form judges nothing on every
    night.

    :param ordered: every listed record, newest first
    :ptype ordered: list[BackupRecord]
    :param eligible: the keys the policy may judge, or ``None`` for all of them
    :ptype eligible: Collection[str] | None
    :return: the judged records, and the records left out of judging
    :rtype: tuple[list[BackupRecord], tuple[BackupRecord, ...]]
    :raises TypeError: when ``eligible`` is a ``str`` or ``bytes``, or holds a key that is not a ``str``
    """
    if eligible is None:
        return ordered, ()
    if isinstance(eligible, (str, bytes)):
        raise TypeError(
            f"eligible must be a collection of backup keys, not one {type(eligible).__name__}: "
            "a string is a collection of its characters, which would judge nothing. pass [key] for one key"
        )
    allowed = frozenset(eligible)
    strays = sorted(repr(key) for key in allowed if not isinstance(key, str))
    if strays:
        raise TypeError(
            f"eligible keys must be str, the type of a backup record's key; got {', '.join(strays)}. "
            "a ClusterBackup set's key is str(backup_id)"
        )
    judged = [record for record in ordered if record.key in allowed]
    not_judged = tuple(record for record in ordered if record.key not in allowed)
    if allowed and ordered and not judged:
        # keys in the wrong form (object keys handed to ClusterBackup, run ids to BackupEngine) match nothing: nothing
        # is ever pruned and the bucket grows without bound, so say so on the first night. One key naming no listed
        # backup stays silent: that backup may already be gone
        log.warning(
            "retention eligible matched no listed backup; nothing is judged or pruned",
            extra={
                "extra_data": {
                    "listed": len(ordered),
                    "eligible": len(allowed),
                    "sample_listed_key": ordered[0].key,
                    "sample_eligible_key": min(allowed),
                }
            },
        )
    return judged, not_judged
