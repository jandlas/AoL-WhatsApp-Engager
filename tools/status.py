"""Engine status snapshot — answers "is the engine alive and what's it doing?".

Usage::

    python -m tools.status

Reads the last ~100 events from ``events.jsonl`` and ``conversation_state.json``
to derive: time since last heartbeat, active conversation count, failure
breakdown, WhatsApp session state, and whether the engine appears to be
paused.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from modules import conversation

console = Console()

EVENTS_PATH = Path("events.jsonl")


def _read_last_events(n: int = 200) -> list[dict]:
    if not EVENTS_PATH.exists():
        return []
    # Read whole file (events.jsonl rotates at 10MB so this is bounded).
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
    return out[-n:]


def _age(iso_ts: str) -> str:
    try:
        when = datetime.fromisoformat(iso_ts)
    except ValueError:
        return "—"
    delta = datetime.now(timezone.utc) - when
    secs = int(delta.total_seconds())
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


def main() -> int:
    events = _read_last_events()
    state = conversation.load_state()

    # Engine heartbeat — most recent event of any kind.
    last_event = events[-1] if events else None
    last_event_age = _age(last_event["timestamp"]) if last_event else "—"

    # Engine started/stopped most recently?
    last_lifecycle = None
    for e in reversed(events):
        if e.get("type") in ("engine_started", "engine_stopped", "rate_limit_pause"):
            last_lifecycle = e
            break

    if last_lifecycle is None:
        engine_state = "[dim]unknown — no engine events seen yet[/dim]"
    elif last_lifecycle["type"] == "engine_started":
        engine_state = (
            f"[green]running[/green]  "
            f"[dim](started {_age(last_lifecycle['timestamp'])})[/dim]"
        )
    elif last_lifecycle["type"] == "rate_limit_pause":
        engine_state = (
            f"[yellow]paused (rate-limit)[/yellow]  "
            f"[dim]({_age(last_lifecycle['timestamp'])})[/dim]"
        )
    else:
        engine_state = (
            f"[red]stopped[/red]  "
            f"[dim](stopped {_age(last_lifecycle['timestamp'])})[/dim]"
        )

    # Most recent session_expired or initial_sent — proxy for WA session health.
    wa_session = "[dim]not used yet[/dim]"
    for e in reversed(events):
        if e.get("type") == "session_expired":
            wa_session = (
                f"[red]expired[/red]  "
                f"[dim]({_age(e['timestamp'])} — please scan QR)[/dim]"
            )
            break
        if e.get("type") in ("initial_sent", "ai_response_sent", "handoff_sent"):
            wa_session = (
                f"[green]active[/green]  "
                f"[dim](last send {_age(e['timestamp'])})[/dim]"
            )
            break

    # Active/closed counts from state.
    by_status: dict[str, int] = {}
    for cs in state.values():
        by_status[cs.status] = by_status.get(cs.status, 0) + 1

    # Failure breakdown from recent events.
    failure_counts: dict[str, int] = {}
    for e in events:
        if e.get("type") == "send_failed":
            reason = e.get("failure_reason", "unknown")
            failure_counts[reason] = failure_counts.get(reason, 0) + 1

    summary = (
        f"[bold]Engine state:[/bold]      {engine_state}\n"
        f"[bold]Last event:[/bold]       {last_event_age}  "
        f"[dim]({last_event['type'] if last_event else '—'})[/dim]\n"
        f"[bold]WhatsApp session:[/bold]  {wa_session}"
    )
    console.print(Panel(summary, title="Engine status", expand=False))

    counts_table = Table(title="Conversations")
    counts_table.add_column("Status")
    counts_table.add_column("Count", justify="right")
    for status in ("new", "engaged", "handed_off", "failed"):
        counts_table.add_row(status, str(by_status.get(status, 0)))
    counts_table.add_row("[bold]total[/bold]", f"[bold]{len(state)}[/bold]")
    console.print(counts_table)

    if failure_counts:
        f_table = Table(title="Recent failures by reason")
        f_table.add_column("Reason")
        f_table.add_column("Count", justify="right")
        for reason, count in sorted(
            failure_counts.items(), key=lambda kv: -kv[1]
        ):
            f_table.add_row(reason, str(count))
        console.print(f_table)
    else:
        console.print("[dim]No recent failures in event log.[/dim]")

    return 0


if __name__ == "__main__":
    sys.exit(main())
