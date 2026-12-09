"""
The person's week, computed in code (WP-521, pilot decision 2026-12-09; peer session
2026-12-09-26-basis-week-in-code with Kimi and Codex, checked by a cold Fable review).

One moment per request: the caller passes `now` (timezone-aware) or the server clock is used, and
the same moment drives both the seven-day no-repeat window and the week. The week is the ISO week
of the person's LOCAL date in their IANA time zone, so a week is Monday 00:00 to Sunday 24:00 local
time and is 167 or 169 hours long when the clocks change; it is never computed by adding hours.
The ISO year goes with the week: 2026-12-28 .. 2027-01-03 is week 53 of 2026.

No time zone means no week: the result is None and the caller flags `timezone_unknown`. A week in
UTC would look like a real label while being the wrong week for most people, so a strict check of
the week boundary must see "not applicable" rather than pass on a guess.

The week does not take part in method selection yet: it enters selection through the weekly
context (project of the week, WP-521 F12), which is not connected. The no-repeat window stays
seven elapsed days (pilot, 2026-12-09).
"""

from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
FLAG_TIMEZONE_UNKNOWN = "timezone_unknown"


def parse_utc(stamp: str) -> datetime:
    """A UTC moment in the registry's ISO format (YYYY-MM-DDTHH:MM:SSZ); anything else is rejected."""
    return datetime.strptime(stamp, ISO_FORMAT).replace(tzinfo=timezone.utc)


def format_utc(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError(f"moment must be timezone-aware, got {moment!r}")
    return moment.astimezone(timezone.utc).strftime(ISO_FORMAT)


def zone(name: Optional[str]) -> Optional[ZoneInfo]:
    """The IANA zone for a name; None for no name. An unknown or malformed name is invalid input."""
    if name is None:
        return None
    if not isinstance(name, str) or not name or not name.isascii():
        raise ValueError(f"timezone must be an IANA name such as 'Europe/Moscow', got {name!r}")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone {name!r}") from exc


def person_week(now: datetime, timezone_name: Optional[str]) -> Optional[dict]:
    """The ISO week of the person's local date at `now`, or None when the time zone is not known."""
    tz = zone(timezone_name)
    if tz is None:
        return None
    computed_at = format_utc(now)
    local_date: date = now.astimezone(tz).date()
    iso_year, iso_week, iso_weekday = local_date.isocalendar()
    week_start = local_date - timedelta(days=iso_weekday - 1)
    return {
        "iso_year": iso_year,
        "iso_week": iso_week,
        "week_start": week_start.isoformat(),
        "local_date": local_date.isoformat(),
        "timezone": timezone_name,
        "computed_at": computed_at,
    }
