"""Israel-local timestamps. Price files publish naive Israel civil time."""

from __future__ import annotations

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Jerusalem")


def now() -> datetime:
    return datetime.now(TZ)


def today() -> date:
    return now().date()


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ).isoformat(timespec="seconds")


def as_local(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def parse_when(date_text: str | None, hour_text: str | None = None, *, end: bool = False) -> datetime | None:
    """Parse a chain timestamp. A date with no clock lasts through that civil day when end=True."""
    if not date_text or not str(date_text).strip():
        return None
    date_part = str(date_text).strip()
    hour_part = str(hour_text).strip() if hour_text else ""
    combined = f"{date_part} {hour_part}".strip() if hour_part else date_part
    patterns = (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y/%m/%d",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y %H:%M",
        "%d-%m-%Y",
        "%Y%m%d%H%M%S",
        "%Y%m%d%H%M",
        "%Y%m%d",
    )
    parsed: datetime | None = None
    for pattern in patterns:
        try:
            parsed = datetime.strptime(combined, pattern)
            break
        except ValueError:
            continue
    if parsed is None:
        return None
    if end and not hour_part and parsed.time() == time.min:
        parsed = parsed.replace(hour=23, minute=59, second=59)
    return parsed.replace(tzinfo=TZ)
