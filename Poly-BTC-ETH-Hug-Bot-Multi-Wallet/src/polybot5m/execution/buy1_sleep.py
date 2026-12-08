"""UTC per-weekday sleep windows for hug buy1 (live + backtest)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from polybot5m.config import Buy1Config, Buy1DaySleepWindow

_WEEKDAY_SLEEP_NAMES = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


def _clamp_minute(minute: int) -> int:
    return int(minute) % 60


def _clamp_hour(hour: int) -> int:
    return int(hour) % 24


def _day_sleep_windows(cfg: Buy1Config, weekday: int) -> list[Buy1DaySleepWindow]:
    """weekday 0=Monday … 6=Sunday. Returns all windows starting that day."""
    return list(getattr(cfg.sleep_schedule, _WEEKDAY_SLEEP_NAMES[weekday]) or [])


def _sleep_intervals(cfg: Buy1Config, start_date: date) -> list[tuple[datetime, datetime]]:
    intervals: list[tuple[datetime, datetime]] = []
    for window in _day_sleep_windows(cfg, start_date.weekday()):
        start = datetime(
            start_date.year,
            start_date.month,
            start_date.day,
            _clamp_hour(window.start_hour),
            _clamp_minute(window.start_min),
            0,
            tzinfo=UTC,
        )
        end_date = start_date + timedelta(days=int(window.end_day_offset))
        end = datetime(
            end_date.year,
            end_date.month,
            end_date.day,
            _clamp_hour(window.end_hour),
            _clamp_minute(window.end_min),
            0,
            tzinfo=UTC,
        )
        if end <= start:
            continue
        intervals.append((start, end))
    return intervals


def _as_utc(when: datetime) -> datetime:
    return when.astimezone(UTC) if when.tzinfo else when.replace(tzinfo=UTC)


def _active_sleep_interval(
    cfg: Buy1Config, when: datetime
) -> tuple[datetime, datetime] | None:
    dt = _as_utc(when)
    # Longest block spans the weekend (~Fri 18:00 → Mon 00:00); look back 3 calendar days.
    for days_back in range(4):
        start_date = dt.date() - timedelta(days=days_back)
        for start, end in _sleep_intervals(cfg, start_date):
            if start <= dt < end:
                return start, end
    return None


def buy1_in_sleep_window(cfg: Buy1Config, when: datetime) -> bool:
    """Return True when ``when`` (UTC) falls in a configured sleep window."""
    if not cfg.sleep_enabled:
        return False
    return _active_sleep_interval(cfg, when) is not None


def buy1_sleep_wake_at(cfg: Buy1Config, when: datetime) -> datetime | None:
    """UTC datetime when sleep ends (trading/monitor resume). None if not in sleep."""
    interval = _active_sleep_interval(cfg, when)
    return interval[1] if interval else None


def buy1_sleep_seconds_remaining(cfg: Buy1Config, when: datetime) -> int:
    wake = buy1_sleep_wake_at(cfg, when)
    if wake is None:
        return 0
    dt = _as_utc(when)
    return max(0, int((wake - dt).total_seconds()))


def buy1_sleep_minutes_remaining(cfg: Buy1Config, when: datetime) -> int:
    secs = buy1_sleep_seconds_remaining(cfg, when)
    if secs <= 0:
        return 0
    return (secs + 59) // 60


def format_buy1_sleep_window(cfg: Buy1Config) -> str:
    """Human-readable UTC weekly sleep schedule for logs/dashboard."""
    day_labels = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")
    parts: list[str] = []
    for label, name in zip(day_labels, _WEEKDAY_SLEEP_NAMES, strict=True):
        windows = getattr(cfg.sleep_schedule, name) or []
        if not windows:
            continue
        segs: list[str] = []
        for w in windows:
            sh = _clamp_hour(w.start_hour)
            sm = _clamp_minute(w.start_min)
            eh = _clamp_hour(w.end_hour)
            em = _clamp_minute(w.end_min)
            offset = int(w.end_day_offset)
            end_day = {0: "", 1: "next", 2: "+2d"}.get(offset, f"+{offset}d")
            prefix = f"{end_day} " if end_day else ""
            segs.append(f"{sh:02d}:{sm:02d}→{prefix}{eh:02d}:{em:02d}")
        parts.append(f"{label} " + ", ".join(segs))
    return "; ".join(parts) + " UTC"


async def wait_through_buy1_sleep(cfg: Buy1Config) -> None:
    """
    Block until sleep ends. While sleeping, log remaining minutes once per minute only.
    No monitor/trading cycles run while this coroutine is active.
    """
    import asyncio

    if not cfg.sleep_enabled:
        return

    sleeping = False
    while buy1_in_sleep_window(cfg, datetime.now(tz=UTC)):
        now = datetime.now(tz=UTC)
        wake = buy1_sleep_wake_at(cfg, now)
        mins = buy1_sleep_minutes_remaining(cfg, now)
        wake_str = wake.strftime("%Y-%m-%dT%H:%M:%SZ") if wake else "?"
        if not sleeping:
            sleeping = True
        print(
            f"⏰[SLEEP] {mins} min until restart (wake {wake_str})",
            flush=True,
        )
        secs = buy1_sleep_seconds_remaining(cfg, now)
        await asyncio.sleep(min(60.0, max(1.0, float(secs))))

    if sleeping:
        print(
            f"⏰[SLEEP] ended — resuming monitor/trading at "
            f"{datetime.now(tz=UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}",
            flush=True,
        )
