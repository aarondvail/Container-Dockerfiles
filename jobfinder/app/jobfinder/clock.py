"""The time zone every page, message and schedule uses.

TIMEZONE in JobFinder.env picks it. Unset (or ET / Eastern / auto) means US Eastern, which switches between
EST and EDT on its own. TIMEZONE=EDT forces EDT (UTC-4) all year, TIMEZONE=EST forces EST (UTC-5) all year,
and any other name from the tz database works too (America/Chicago, UTC, Europe/London, ...).
Times are stored in UTC; this module only changes how they are shown and when the schedule fires.
"""
from __future__ import annotations

import datetime as dt
import functools
import logging
import os
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger("jobfinder")

DEFAULT = "America/New_York"
# Fixed offsets: these never change with daylight saving time.
FIXED = {
    "EDT": dt.timezone(dt.timedelta(hours=-4), "EDT"),
    "EST": dt.timezone(dt.timedelta(hours=-5), "EST"),
    "CDT": dt.timezone(dt.timedelta(hours=-5), "CDT"),
    "CST": dt.timezone(dt.timedelta(hours=-6), "CST"),
    "MDT": dt.timezone(dt.timedelta(hours=-6), "MDT"),
    "MST": dt.timezone(dt.timedelta(hours=-7), "MST"),
    "PDT": dt.timezone(dt.timedelta(hours=-7), "PDT"),
    "PST": dt.timezone(dt.timedelta(hours=-8), "PST"),
    "UTC": dt.timezone.utc, "GMT": dt.timezone.utc, "Z": dt.timezone.utc,
}
AUTO = {"": DEFAULT, "AUTO": DEFAULT, "ET": DEFAULT, "EASTERN": DEFAULT, "EST/EDT": DEFAULT, "EST5EDT": DEFAULT,
        "US/EASTERN": DEFAULT}


def parse(name: str | None) -> dt.tzinfo:
    """A time zone from a name; raises ValueError for one it doesn't know."""
    key = (name or "").strip()
    up = key.upper()
    if up in AUTO:
        return ZoneInfo(AUTO[up])
    if up in FIXED:
        return FIXED[up]
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"Unknown time zone {key!r}. Use ET (EST/EDT automatically), EDT, EST, UTC "
                         "or a name like America/Chicago.") from e


@functools.lru_cache(maxsize=1)
def zone() -> dt.tzinfo:
    """The server's time zone, from TIMEZONE (default: Eastern, switching EST/EDT automatically)."""
    name = os.environ.get("TIMEZONE", "")
    try:
        return parse(name)
    except ValueError as e:
        log.warning("%s Falling back to Eastern time.", e)
        return ZoneInfo(DEFAULT)


def describe() -> str:
    """For the Settings page, e.g. 'Eastern (EST/EDT automatically), now EST' or 'EDT all year'."""
    z = zone()
    now_abbr = local(now()).strftime("%Z")
    if isinstance(z, dt.timezone):
        return f"{now_abbr} all year (fixed)"
    if getattr(z, "key", "") == DEFAULT:
        return f"Eastern, switching EST/EDT automatically (now {now_abbr})"
    return f"{getattr(z, 'key', str(z))} (now {now_abbr})"


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def local(when: dt.datetime | None, tz: dt.tzinfo | None = None) -> dt.datetime | None:
    """A stored time in the display zone. Times without a zone are taken as UTC."""
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return when.astimezone(tz or zone())


def fmt(when: dt.datetime | str | None, pattern: str = "%b %d %H:%M", zone_name: bool = True) -> str:
    """Format a time for people: 'Dec 11 06:31 EST'. Strings in ISO format are accepted too."""
    if not when:
        return ""
    if isinstance(when, str):
        try:
            when = dt.datetime.fromisoformat(when.replace("Z", "+00:00"))
        except ValueError:
            return when
    if not isinstance(when, dt.datetime):          # a plain date has no time zone
        return when.strftime(pattern)
    t = local(when)
    return t.strftime(pattern) + (" " + t.strftime("%Z") if zone_name else "")


def schedule_zone(name: str | None) -> dt.tzinfo:
    """The zone a schedule runs in. Blank means the server's zone. 'America/New_York' was the old built-in
    default, so it follows the server's zone too: that way TIMEZONE=EDT also moves the scan times."""
    if not (name or "").strip() or name.strip() == DEFAULT:
        return zone()
    try:
        return parse(name)
    except ValueError:
        log.warning("schedule time zone %r isn't valid; using %s", name, zone())
        return zone()
