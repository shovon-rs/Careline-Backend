from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from app.core.config import Settings

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _parse(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def is_open(settings: Settings, now: datetime | None = None) -> bool:
    tz = ZoneInfo(settings.office_timezone)
    local = (now or datetime.now(timezone.utc)).astimezone(tz)
    return local.weekday() in settings.office_days and _parse(settings.office_open) <= local.time() < _parse(settings.office_close)


def next_open(settings: Settings, now: datetime | None = None) -> datetime | None:
    """Next opening time in UTC. Uses the office time zone, so daylight saving is handled."""
    if not settings.office_days:
        return None
    tz = ZoneInfo(settings.office_timezone)
    local = (now or datetime.now(timezone.utc)).astimezone(tz)
    open_t = _parse(settings.office_open)
    for add in range(0, 8):
        day = (local + timedelta(days=add)).date()
        if day.weekday() not in settings.office_days:
            continue
        candidate = datetime.combine(day, open_t, tzinfo=tz)
        if candidate > local:
            return candidate.astimezone(timezone.utc)
    return None


def describe(settings: Settings) -> str:
    days = sorted(settings.office_days)
    if days == list(range(days[0], days[-1] + 1)) and len(days) > 1:
        day_text = f"{DAY_NAMES[days[0]]}–{DAY_NAMES[days[-1]]}"
    else:
        day_text = ", ".join(DAY_NAMES[d] for d in days)
    return f"{day_text}, {settings.office_open}–{settings.office_close} ({settings.office_timezone})"
