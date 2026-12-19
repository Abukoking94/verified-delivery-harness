from __future__ import annotations

from datetime import date, datetime, timedelta, timezone, tzinfo

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]


def _last_sunday(year: int, month: int) -> date:
    if month == 12:
        last_day = date(year, 12, 31)
    else:
        last_day = date(year, month + 1, 1) - timedelta(days=1)
    offset = (last_day.weekday() + 1) % 7  # Sunday -> 0
    return last_day - timedelta(days=offset)


def _nth_sunday(year: int, month: int, n: int) -> date:
    first = date(year, month, 1)
    days_until_sun = (6 - first.weekday()) % 7
    return first + timedelta(days=days_until_sun + 7 * (n - 1))


def _fallback_tz_for_utc(tz_name: str, utc_dt: datetime) -> tzinfo:
    name = (tz_name or "UTC").strip()
    low = name.lower()
    if low in {"utc", "etc/utc", "gmt", "z"}:
        return timezone.utc

    y = utc_dt.year
    # Europe/Dublin & Europe/London: UTC+1 from last Sunday in March 01:00 UTC to last Sunday in October 01:00 UTC
    if low in {"europe/dublin", "europe/london", "irish", "ireland", "ist", "gmt/ist"}:
        dst_start = datetime.combine(_last_sunday(y, 3), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=1)
        dst_end = datetime.combine(_last_sunday(y, 10), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=1)
        if dst_start <= utc_dt < dst_end:
            return timezone(timedelta(hours=1))
        return timezone.utc

    # America/New_York: UTC-4 from 2nd Sunday in March 07:00 UTC to 1st Sunday in Nov 06:00 UTC
    if low in {"america/new_york", "us/eastern", "eastern", "est", "edt"}:
        dst_start = datetime.combine(_nth_sunday(y, 3, 2), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=7)
        dst_end = datetime.combine(_nth_sunday(y, 11, 1), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=6)
        if dst_start <= utc_dt < dst_end:
            return timezone(timedelta(hours=-4))
        return timezone(timedelta(hours=-5))

    # America/Denver: UTC-6 / UTC-7
    if low in {"america/denver", "us/mountain"}:
        dst_start = datetime.combine(_nth_sunday(y, 3, 2), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=9)
        dst_end = datetime.combine(_nth_sunday(y, 11, 1), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=8)
        if dst_start <= utc_dt < dst_end:
            return timezone(timedelta(hours=-6))
        return timezone(timedelta(hours=-7))

    # Central European Time
    if low in {"europe/berlin", "europe/paris", "cet", "cest"}:
        dst_start = datetime.combine(_last_sunday(y, 3), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=1)
        dst_end = datetime.combine(_last_sunday(y, 10), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=1)
        if dst_start <= utc_dt < dst_end:
            return timezone(timedelta(hours=2))
        return timezone(timedelta(hours=1))

    return timezone.utc


def parse_virtual_datetime(iso_str: str, tz_name: str = "UTC") -> datetime:
    """Parse an ISO timestamp and convert it reliably to the scenario's timezone (even on Windows without tzdata)."""
    s = (iso_str or "").strip()
    if not s:
        return datetime.now(timezone.utc)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        dt = datetime.fromisoformat(s + "T00:00:00+00:00")
    else:
        dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    utc_dt = dt.astimezone(timezone.utc)
    if ZoneInfo is not None and tz_name:
        try:
            return utc_dt.astimezone(ZoneInfo(tz_name))
        except Exception:
            pass
    return utc_dt.astimezone(_fallback_tz_for_utc(tz_name, utc_dt))
