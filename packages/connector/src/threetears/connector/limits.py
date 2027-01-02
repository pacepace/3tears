"""when a usage limit lifts, read out of what Claude Code says about it. Its hook gives the words and no time."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = ["lifts_at"]

_EPOCH = re.compile(r"\|(\d{10})\b")
_CLOCK = re.compile(
    r"resets?\s+(?:at\s+)?(?:(?P<month>[A-Z][a-z]{2})[a-z]*\.?\s+(?P<day>\d{1,2}),?\s*(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>[ap]m)?(?:\s*\((?P<zone>[\w/+-]+)\))?",
    re.IGNORECASE,
)
_MONTHS: Final[tuple[str, ...]] = tuple("jan feb mar apr may jun jul aug sep oct nov dec".split())


def _zone(name: str | None) -> tzinfo | None:
    """a time zone by name.

    :param name: the name
    :ptype name: str | None
    :return: it; ``None`` for this machine's own
    :rtype: tzinfo | None
    """
    if name is None:
        return None
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError, ValueError:
        return UTC if name.upper() == "UTC" else None


def lifts_at(said: str, now: datetime) -> datetime | None:
    """when a limit lifts.

    :param said: what Claude Code said of it
    :ptype said: str
    :param now: the time
    :ptype now: datetime
    :return: when, or ``None`` when it does not say or is not understood
    :rtype: datetime | None
    """
    if epoch := _EPOCH.search(said):
        return datetime.fromtimestamp(int(epoch[1]), UTC)
    found = _CLOCK.search(said)
    if found is None:
        return None
    here = now.astimezone(_zone(found["zone"]))
    hour = int(found["hour"])
    if found["half"]:
        hour = hour % 12 + (12 if found["half"].lower() == "pm" else 0)
    try:
        when = here.replace(hour=hour, minute=int(found["minute"] or 0), second=0, microsecond=0)
        if found["month"]:
            when = when.replace(month=_MONTHS.index(found["month"].lower()) + 1, day=int(found["day"]))
            when = when if when > here - timedelta(days=180) else when.replace(year=when.year + 1)
    except ValueError:
        return None  # NOSILENT: "99pm" is no time, and the caller waits by its own clock then
    if not found["month"] and when <= here:
        when += timedelta(days=1)
    return when.astimezone(UTC)
