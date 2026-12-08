"""UTC sleep windows from bot.sleep config — pause between market epochs."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta

from polybot5m.config import BotSleepConfig
from polybot5m.time_utils import format_utc_iso_z

_WEEKDAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# datetime.weekday(): Mon=0 … Sun=6
_WEEKDAY_TO_KEY = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def _parse_hhmm(value: str) -> tuple[int, int]:
    text = str(value or "").strip()
    match = _HHMM_RE.match(text)
    if not match:
        raise ValueError(f"invalid time {value!r}; expected HH:MM or H:MM")
    hour = int(match.group(1))
    minute = int(match.group(2))
    if hour == 24 and minute == 0:
        return 24, 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"invalid time {value!r}")
    return hour, minute


def _window_bounds(day: datetime.date, start_s: str, end_s: str) -> tuple[datetime, datetime]:
    sh, sm = _parse_hhmm(start_s)
    eh, em = _parse_hhmm(end_s)
    start = datetime(day.year, day.month, day.day, sh, sm, tzinfo=UTC)
    if eh == 24 and em == 0:
        end = datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(days=1)
    else:
        end = datetime(day.year, day.month, day.day, eh, em, tzinfo=UTC)
    if end <= start:
        raise ValueError(f"sleep window end must be after start: [{start_s}, {end_s}]")
    return start, end


def _normalized_windows(config: BotSleepConfig) -> dict[str, list[tuple[str, str]]]:
    raw = config.windows or {}
    out: dict[str, list[tuple[str, str]]] = {}
    for key, ranges in raw.items():
        day_key = str(key or "").strip().lower()
        if day_key not in _WEEKDAY_KEYS:
            continue
        parsed: list[tuple[str, str]] = []
        for item in ranges or []:
            if not item or len(item) != 2:
                continue
            parsed.append((str(item[0]).strip(), str(item[1]).strip()))
        if parsed:
            out[day_key] = parsed
    return out


def _intervals_for_day(day: datetime.date, config: BotSleepConfig) -> list[tuple[datetime, datetime]]:
    windows = _normalized_windows(config)
    key = _WEEKDAY_TO_KEY[day.weekday()]
    ranges = windows.get(key, [])
    return [_window_bounds(day, start_s, end_s) for start_s, end_s in ranges]


def _intervals_covering(instant: datetime, config: BotSleepConfig) -> list[tuple[datetime, datetime]]:
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    else:
        instant = instant.astimezone(UTC)
    day = instant.date()
    yesterday = day - timedelta(days=1)
    intervals: list[tuple[datetime, datetime]] = []
    intervals.extend(_intervals_for_day(day, config))
    intervals.extend(_intervals_for_day(yesterday, config))
    return [(start, end) for start, end in intervals if start <= instant < end]


def is_sleeping(now: datetime, config: BotSleepConfig) -> bool:
    if not config.enabled:
        return False
    if not _normalized_windows(config):
        return False
    return bool(_intervals_covering(now, config))


def next_wake_time(now: datetime, config: BotSleepConfig) -> datetime | None:
    """Return UTC instant when the current contiguous sleep block ends (exclusive)."""
    if not is_sleeping(now, config):
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    else:
        now = now.astimezone(UTC)

    wake = max(end for _start, end in _intervals_covering(now, config))
    # Merge back-to-back windows (e.g. Sun 23:00–24:00 + Mon 00:00–04:00).
    while is_sleeping(wake, config):
        wake = max(end for _start, end in _intervals_covering(wake, config))
    return wake


def format_sleep_remaining(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


class SleepCoordinator:
    """Shared gate so parallel market tasks sleep together with one log line/min."""

    def __init__(self, config: BotSleepConfig) -> None:
        self._config = config
        self._lock = asyncio.Lock()
        self._last_log_mono = 0.0

    async def wait_until_active(self, tag: str = "") -> None:
        if not self._config.enabled or not _normalized_windows(self._config):
            return
        log_iv = max(1.0, float(self._config.log_interval_s or 60.0))
        prefix = f"{tag} " if tag else ""
        while True:
            now = datetime.now(UTC)
            wake = next_wake_time(now, self._config)
            if wake is None:
                return
            remaining_s = (wake - now).total_seconds()
            async with self._lock:
                mono = asyncio.get_running_loop().time()
                if mono - self._last_log_mono >= log_iv - 0.5:
                    print(
                        f"[SLEEP] {prefix}remaining {format_sleep_remaining(remaining_s)} "
                        f"until {format_utc_iso_z(wake)} (wake)"
                    )
                    self._last_log_mono = mono
            await asyncio.sleep(min(log_iv, max(0.5, remaining_s)))
