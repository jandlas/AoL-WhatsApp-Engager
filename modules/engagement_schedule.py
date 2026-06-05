"""Pure per-lead engagement scheduling + quiet-hours logic (no I/O, no LLM).

All datetimes are timezone-aware. "now"/anchors are UTC; quiet hours are
evaluated in IST (fixed UTC+5:30). next_check_at returns the next wall-clock
time to poll a lead's chat, or None when the schedule is exhausted/expired.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
QUIET_START_HOUR = 23  # 11 PM IST — no sends at/after this
QUIET_END_HOUR = 8     # 8 AM IST — sends resume at this

PHASE_AWAIT_FIRST = "await_first"
PHASE_ENGAGED = "engaged"

# Logical-minute offsets from the phase anchor.
_AWAIT_FIRST_OFFSETS = (
    [5, 10, 15, 20, 25, 30]
    + [60, 90, 120, 150, 180, 210]
    + [390]
)
_ENGAGED_OFFSETS = list(range(2, 31, 2))


def _scale() -> float:
    """Interval multiplier; <1 compresses the schedule for testing."""
    try:
        return float(os.getenv("ENGAGE_INTERVAL_SCALE", "1.0"))
    except ValueError:
        return 1.0


def _offsets(phase: str) -> list[int]:
    if phase == PHASE_AWAIT_FIRST:
        return list(_AWAIT_FIRST_OFFSETS)
    if phase == PHASE_ENGAGED:
        return list(_ENGAGED_OFFSETS)
    return []


def next_check_at(phase: str, anchor: datetime, now: datetime) -> datetime | None:
    """Next poll time strictly after `now`, or None if the schedule is done."""
    scale = _scale()
    for off in _offsets(phase):
        t = anchor + timedelta(minutes=off * scale)
        if t > now:
            return t
    return None


def apply_quiet_hours(dt: datetime) -> datetime:
    """Shift a planned send time out of the IST quiet window to 08:00 IST."""
    ist = dt.astimezone(IST)
    if ist.hour >= QUIET_START_HOUR:
        target = (ist + timedelta(days=1)).replace(
            hour=QUIET_END_HOUR, minute=0, second=0, microsecond=0
        )
    elif ist.hour < QUIET_END_HOUR:
        target = ist.replace(
            hour=QUIET_END_HOUR, minute=0, second=0, microsecond=0
        )
    else:
        return dt
    return target.astimezone(dt.tzinfo or timezone.utc)


def in_quiet_hours(dt: datetime) -> bool:
    """True if `dt` falls inside the IST quiet window."""
    h = dt.astimezone(IST).hour
    return h >= QUIET_START_HOUR or h < QUIET_END_HOUR
