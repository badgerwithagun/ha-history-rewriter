"""The hours that statistics are kept by, which start on the hour in UTC: in India they start at half past."""

from datetime import datetime, timedelta, timezone


def on_the_hour(name: str, at: datetime, error: type[Exception], alternative: str = "") -> datetime:
    """The time in UTC, where it must be on the hour. An alternative to giving it follows the times to use."""
    in_utc = at.astimezone(timezone.utc)
    hour = in_utc.replace(minute=0, second=0, microsecond=0)
    if hour != in_utc:
        before, after = (time.astimezone(at.tzinfo).isoformat() for time in (hour, hour + timedelta(hours=1)))
        raise error(
            f"{name} must be on the hour in UTC, as statistics are hourly: "
            f"use {before} or {after}{alternative}, not {at.isoformat()}"
        )
    return hour
