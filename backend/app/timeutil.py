"""The users' calendar: India. A transaction's day is its Indian day, whatever UTC says."""

from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def today_ist() -> date:
    """Today's date in India (the server clock is UTC)."""
    return datetime.now(timezone.utc).astimezone(IST).date()


def day_start(day: date) -> datetime:
    """The first moment of an Indian calendar day, as an aware datetime (compares correctly against UTC columns).
    A bare date stored at 00:00 UTC (a manual entry or an older row) is 05:30 IST that day, so it falls inside."""
    return datetime.combine(day, time.min, tzinfo=IST)
