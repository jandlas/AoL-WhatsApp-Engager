"""Aggregate operational stats — computed on-the-fly from ``events.jsonl`` + archive.

Usage::

    python -m tools.stats [--today | --week | --month | --all]

No precomputed stats file. Derives everything from the event log + the closed-
conversation archive at request time, so stats are always consistent with the
underlying truth. In-memory 60-second cache prevents repeated scans across
rapid UI refreshes (the dashboard imports the same module functions).
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

from modules import conversation

console = Console()

EVENTS_PATH = Path("events.jsonl")
ARCHIVE_DIR = Path("archive/conversations")

CACHE_TTL_SECONDS = 60.0
_lock = threading.Lock()
_cache: dict[str, Any] = {"computed_at": 0.0, "key": None, "value": None}


# ---------- range helpers ----------

def _range_for(name: str) -> tuple[datetime | None, str]:
    """Return (start, label). ``start=None`` means "all time"."""
    now = datetime.now(timezone.utc)
    if name == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return start, "today"
    if name == "week":
        return now - timedelta(days=7), "last 7 days"
    if name == "month":
        return now - timedelta(days=30), "last 30 days"
    return None, "all time"


def _within(iso_ts: str, start: datetime | None) -> bool:
    if start is None:
        return True
    try:
        when = datetime.fromisoformat(iso_ts)
    except ValueError:
        return False
    return when >= start


# ---------- aggregation ----------

def _read_events() -> list[dict]:
    if not EVENTS_PATH.exists():
        return []
    out: list[dict] = []
    with EVENTS_PATH.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _read_archive_within(start: datetime | None) -> list[dict]:
    if not ARCHIVE_DIR.exists():
        return []
    out: list[dict] = []
    for path in sorted(ARCHIVE_DIR.glob("*.jsonl")):
        with path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if _within(entry.get("closed_at") or "", start):
                    out.append(entry)
    return out


def compute(range_name: str = "all") -> dict[str, Any]:
    """Compute aggregate stats. Cached for 60s by range name."""
    with _lock:
        now = time.monotonic()
        if (
            _cache["key"] == range_name
            and (now - _cache["computed_at"]) < CACHE_TTL_SECONDS
            and _cache["value"] is not None
        ):
            return _cache["value"]

    start, label = _range_for(range_name)
    events = _read_events()
    in_range = [e for e in events if _within(e.get("timestamp") or "", start)]

    sent = sum(
        1 for e in in_range
        if e.get("type") in ("initial_sent", "ai_response_sent", "handoff_sent")
    )
    failed = sum(1 for e in in_range if e.get("type") == "send_failed")
    retries = sum(1 for e in in_range if e.get("type") == "send_retry_scheduled")
    new_leads = sum(1 for e in in_range if e.get("type") == "new_lead_detected")

    attempts = sent + failed
    success_rate = (sent / attempts) if attempts > 0 else None

    failure_breakdown: dict[str, int] = defaultdict(int)
    for e in in_range:
        if e.get("type") == "send_failed":
            failure_breakdown[e.get("failure_reason", "unknown")] += 1

    # Daily counts (sent / failed) for trend.
    daily: dict[str, dict[str, int]] = defaultdict(
        lambda: {"sent": 0, "failed": 0, "new": 0}
    )
    for e in in_range:
        day = (e.get("timestamp") or "")[:10]
        if not day:
            continue
        t = e.get("type", "")
        if t in ("initial_sent", "ai_response_sent", "handoff_sent"):
            daily[day]["sent"] += 1
        elif t == "send_failed":
            daily[day]["failed"] += 1
        elif t == "new_lead_detected":
            daily[day]["new"] += 1

    # Conversations
    live_state = conversation.load_state()
    by_status: dict[str, int] = defaultdict(int)
    for cs in live_state.values():
        by_status[cs.status] += 1
    archive_in_range = _read_archive_within(start)
    closed_in_range = (
        by_status.get("handed_off", 0)
        + by_status.get("failed", 0)
        + len(archive_in_range)
    )

    # Average conversation length (closed only)
    closed_turns = [cs.turn_count for cs in live_state.values()
                    if cs.status in conversation.CLOSED_STATUSES]
    closed_turns += [int(a.get("turn_count", 0)) for a in archive_in_range]
    avg_turns = (sum(closed_turns) / len(closed_turns)) if closed_turns else None

    value = {
        "range": label,
        "new_leads": new_leads,
        "sent": sent,
        "failed": failed,
        "retries_scheduled": retries,
        "attempts": attempts,
        "success_rate": success_rate,
        "failure_breakdown": dict(failure_breakdown),
        "by_status": dict(by_status),
        "active_conversations": len(live_state),
        "closed_in_range": closed_in_range,
        "avg_conversation_length": avg_turns,
        "daily": dict(daily),
    }

    with _lock:
        _cache["key"] = range_name
        _cache["computed_at"] = time.monotonic()
        _cache["value"] = value

    return value


# ---------- CLI ----------

def _print(stats: dict[str, Any]) -> None:
    console.print(f"[bold]Stats for {stats['range']}[/bold]")

    headline = Table(show_header=False, box=None, pad_edge=False)
    headline.add_column("k", style="dim")
    headline.add_column("v", style="bold")
    headline.add_row("New leads detected:", str(stats["new_leads"]))
    headline.add_row("Messages sent:", str(stats["sent"]))
    headline.add_row("Sends failed:", f"[red]{stats['failed']}[/red]")
    if stats["retries_scheduled"]:
        headline.add_row("Retries scheduled:", str(stats["retries_scheduled"]))
    if stats["success_rate"] is not None:
        headline.add_row(
            "Success rate:",
            f"{stats['success_rate']*100:.0f}%  ({stats['sent']}/{stats['attempts']})",
        )
    if stats["avg_conversation_length"] is not None:
        headline.add_row(
            "Avg conversation length:",
            f"{stats['avg_conversation_length']:.1f} turns",
        )
    headline.add_row("Active conversations:", str(stats["active_conversations"]))
    headline.add_row("Closed in range:", str(stats["closed_in_range"]))
    console.print(headline)

    if stats["failure_breakdown"]:
        ft = Table(title="Failures by reason")
        ft.add_column("Reason")
        ft.add_column("Count", justify="right")
        for r, c in sorted(stats["failure_breakdown"].items(), key=lambda kv: -kv[1]):
            ft.add_row(r, str(c))
        console.print(ft)

    if stats["daily"]:
        dt = Table(title="Daily trend")
        dt.add_column("Day")
        dt.add_column("New", justify="right")
        dt.add_column("Sent", justify="right")
        dt.add_column("Failed", justify="right")
        for day in sorted(stats["daily"]):
            d = stats["daily"][day]
            dt.add_row(day, str(d.get("new", 0)), str(d["sent"]), str(d["failed"]))
        console.print(dt)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.stats",
        description="Aggregate operational stats — derived from events.jsonl.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--today", action="store_const", const="today", dest="range")
    group.add_argument("--week", action="store_const", const="week", dest="range")
    group.add_argument("--month", action="store_const", const="month", dest="range")
    group.add_argument("--all", action="store_const", const="all", dest="range")
    args = parser.parse_args(argv)

    range_name = args.range or "today"
    stats = compute(range_name)
    _print(stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
