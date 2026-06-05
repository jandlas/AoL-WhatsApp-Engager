"""Tail ``events.jsonl`` with rich-formatted output.

Usage::

    python -m tools.events tail [-n 20] [--follow] [--level LEVEL] [--type TYPE]

The CLI equivalent of the Streamlit dashboard's live event feed.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Iterator

from rich.console import Console

console = Console()

EVENTS_PATH = Path("events.jsonl")
POLL_INTERVAL_SECONDS = 0.5


def _iter_lines(n: int | None) -> Iterator[str]:
    """Yield the last N (or all) non-empty lines from events.jsonl."""
    if not EVENTS_PATH.exists():
        return
    with EVENTS_PATH.open(encoding="utf-8") as f:
        lines = [ln for ln in f if ln.strip()]
    if n is not None:
        lines = lines[-n:]
    yield from lines


def _format_event(event: dict) -> str:
    level = event.get("level", "info")
    color = {
        "error": "red",
        "warning": "yellow",
        "info": "cyan",
        "debug": "dim",
    }.get(level, "white")
    t = (event.get("timestamp") or "")[11:19]
    type_ = event.get("type", "")
    phone = event.get("phone", "")
    msg = (event.get("message") or "")[:100]

    extras = []
    for key in ("failure_reason", "attempt", "moved"):
        if key in event:
            extras.append(f"{key}={event[key]}")
    extra = " ".join(extras)

    return (
        f"[dim]{t}[/dim] "
        f"[{color}]{type_:<27}[/{color}] "
        f"[bold]{phone:<16}[/bold] "
        f"{msg} "
        f"[dim]{extra}[/dim]"
    )


def _print_line(
    line: str,
    *,
    level_filter: str | None = None,
    type_filter: str | None = None,
) -> None:
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return
    if level_filter and event.get("level") != level_filter:
        return
    if type_filter and event.get("type") != type_filter:
        return
    console.print(_format_event(event))


def cmd_tail(args: argparse.Namespace) -> int:
    if not EVENTS_PATH.exists():
        console.print(
            f"[dim]No event log yet (events.jsonl does not exist). "
            "Start the engine to begin generating events.[/dim]"
        )
        return 0

    # First print the last N existing lines.
    for line in _iter_lines(args.n):
        _print_line(
            line, level_filter=args.level, type_filter=args.type
        )

    if not args.follow:
        return 0

    # Tail-follow mode.
    console.print("[dim]--- following (Ctrl-C to stop) ---[/dim]")
    with EVENTS_PATH.open(encoding="utf-8") as f:
        f.seek(0, 2)  # to end
        try:
            while True:
                line = f.readline()
                if not line:
                    time.sleep(POLL_INTERVAL_SECONDS)
                    continue
                _print_line(
                    line, level_filter=args.level, type_filter=args.type
                )
        except KeyboardInterrupt:
            console.print("\n[dim]--- stopped ---[/dim]")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.events",
        description="Tail the engine's events.jsonl with rich formatting.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_tail = sub.add_parser("tail", help="Show recent events (and optionally follow).")
    p_tail.add_argument(
        "-n",
        type=int,
        default=20,
        help="Number of recent events to print before following. Default: 20.",
    )
    p_tail.add_argument(
        "--follow",
        "-f",
        action="store_true",
        help="Stream new events as they appear (like 'tail -f').",
    )
    p_tail.add_argument(
        "--level",
        choices=["debug", "info", "warning", "error"],
        help="Only show events at this level.",
    )
    p_tail.add_argument(
        "--type",
        help="Only show events of this type (e.g. send_failed, initial_sent).",
    )
    p_tail.set_defaults(fn=cmd_tail)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
