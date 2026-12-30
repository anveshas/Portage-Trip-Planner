"""Today's date where the trips are, kept in one place so tests can fix it."""

from datetime import datetime, timedelta, timezone

INDIA = timezone(timedelta(hours=5, minutes=30))  # no daylight saving, so no tz database is needed
DEFAULT_LEAD_DAYS = 14
PAST = "The start date is in the past. Choose today or a later date."


def today():
    return datetime.now(INDIA).date()


def default_start():
    return (today() + timedelta(days=DEFAULT_LEAD_DAYS)).isoformat()
