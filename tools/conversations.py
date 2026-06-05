"""CLI for inspecting and managing conversations.

Subcommands::

    python -m tools.conversations list [--status STATUS]
    python -m tools.conversations show <phone>
    python -m tools.conversations mark-handed-off <phone>
    python -m tools.conversations retry <phone>

Reads ``conversation_state.json`` via :mod:`modules.conversation`. The ``retry``
subcommand resets the Sheet ``lead_status`` to ``"new"`` (so the engine picks
the row up on its next poll) and removes the local state entry — engine treats
the lead as fresh.
"""
from __future__ import annotations

import argparse
import sys
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from modules import conversation

console = Console()


# ---------- helpers ----------

def _fmt_when(iso_ts: str | None) -> str:
    if not iso_ts:
        return "—"
    # Keep YYYY-MM-DD HH:MM
    return iso_ts.replace("T", " ")[:16]


def _color_for_status(status: str) -> str:
    return {
        "new": "yellow",
        "engaged": "cyan",
        "handed_off": "green",
        "failed": "red",
    }.get(status, "white")


# ---------- subcommands ----------

def cmd_list(args: argparse.Namespace) -> int:
    state = conversation.load_state()
    rows = list(state.values())
    if args.status:
        rows = [cs for cs in rows if cs.status == args.status]

    if not rows:
        console.print(
            f"[dim]No conversations{f' with status={args.status!r}' if args.status else ''}.[/dim]"
        )
        return 0

    table = Table(title=f"Conversations ({len(rows)})")
    table.add_column("Phone", style="bold")
    table.add_column("Name")
    table.add_column("Program")
    table.add_column("Status")
    table.add_column("Turns")
    table.add_column("Lang")
    table.add_column("Last updated")
    table.add_column("Reason")

    rows.sort(key=lambda cs: cs.last_updated or "", reverse=True)
    for cs in rows:
        table.add_row(
            cs.lead_phone,
            cs.lead_name or "—",
            (cs.program_interest or "—")[:24],
            f"[{_color_for_status(cs.status)}]{cs.status}[/]",
            f"{cs.turn_count}/{cs.max_turns}",
            cs.detected_language or "—",
            _fmt_when(cs.last_updated),
            cs.failure_reason or "",
        )
    console.print(table)
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    state = conversation.load_state()
    cs = state.get(args.phone)
    if cs is None:
        console.print(f"[red]No conversation for phone {args.phone!r}.[/red]")
        return 1

    header = (
        f"[bold]{cs.lead_name or '(unknown)'}[/bold]  "
        f"[dim]({cs.lead_phone})[/dim]\n"
        f"Program: {cs.program_interest or '—'}    "
        f"Status: [{_color_for_status(cs.status)}]{cs.status}[/]    "
        f"Turns: {cs.turn_count}/{cs.max_turns}    "
        f"Language: {cs.detected_language or '—'}"
    )
    if cs.status == "failed":
        header += f"\n[red]Failure reason: {cs.failure_reason or 'unknown'}[/red]"
    if cs.closed_at:
        header += f"\n[dim]Closed at: {_fmt_when(cs.closed_at)}[/dim]"
    console.print(Panel(header, title="Conversation", expand=False))

    if not cs.history:
        console.print("[dim](No messages yet.)[/dim]")
        return 0

    for turn in cs.history:
        role = turn.get("role", "")
        text = turn.get("text", "")
        ts = _fmt_when(turn.get("timestamp"))
        if role == "coordinator":
            console.print(f"  [dim]{ts}[/dim]  [cyan bold]Coordinator[/]: {text}")
        else:
            console.print(f"  [dim]{ts}[/dim]  [yellow bold]Lead[/]:        {text}")
    return 0


def cmd_mark_handed_off(args: argparse.Namespace) -> int:
    state = conversation.load_state()
    cs = state.get(args.phone)
    if cs is None:
        console.print(f"[red]No conversation for phone {args.phone!r}.[/red]")
        return 1
    if cs.status in conversation.CLOSED_STATUSES:
        console.print(
            f"[yellow]Already closed (status={cs.status}); nothing to do.[/yellow]"
        )
        return 0
    final = conversation.close_conversation(
        args.phone, status=conversation.STATUS_HANDED_OFF
    )
    # Best-effort Sheet write — engine may have done this already, but this
    # is the manual-override path.
    _write_close_to_sheet(final)
    console.print(
        f"[green]✓[/green] Marked {args.phone} as handed_off "
        f"(after {final.turn_count} turns)."
    )
    return 0


def cmd_retry(args: argparse.Namespace) -> int:
    state = conversation.load_state()
    cs = state.get(args.phone)
    if cs is None:
        console.print(f"[red]No conversation for phone {args.phone!r}.[/red]")
        return 1
    if cs.status != "failed":
        console.print(
            f"[yellow]Lead status is {cs.status!r}, not 'failed'. "
            "Retry is intended only for failed leads.[/yellow]"
        )
        return 1

    # Clear the engine's engager_status cell so the row is eligible again
    # (blank == not-yet-engaged) and the engine picks it up on its next poll.
    try:
        import providers

        providers.sheet.mark_engager_status(
            cs.sheet_row_id,
            "",
            failure_reason="",
        )
    except Exception as e:  # noqa: BLE001
        console.print(f"[red]Sheet write failed: {e}[/red]")
        return 1

    # Remove from local state so the next poll treats it as a fresh new lead.
    state.pop(args.phone, None)
    conversation.save_state(state)
    console.print(
        f"[green]✓[/green] Re-queued {args.phone}. The engine will pick it up "
        "on its next poll."
    )
    return 0


def _write_close_to_sheet(cs: Any) -> None:
    """Best-effort Sheet write on manual close."""
    try:
        import providers

        providers.sheet.mark_engager_status(
            cs.sheet_row_id,
            cs.status,
            failure_reason=cs.failure_reason,
        )
        providers.sheet.write_conversation_log(
            cs.sheet_row_id, conversation.summarize(cs)
        )
    except Exception as e:  # noqa: BLE001
        console.print(
            f"[yellow]Warning: Sheet write failed (continuing): {e}[/yellow]"
        )


# ---------- argparse wiring ----------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.conversations",
        description="Inspect and manage conversation state.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List all conversations.")
    p_list.add_argument(
        "--status",
        choices=["new", "engaged", "handed_off", "failed"],
        help="Filter by status.",
    )
    p_list.set_defaults(fn=cmd_list)

    p_show = sub.add_parser("show", help="Show one conversation's history.")
    p_show.add_argument("phone", help="Lead phone number (E.164).")
    p_show.set_defaults(fn=cmd_show)

    p_mark = sub.add_parser(
        "mark-handed-off",
        help="Manually close a conversation as handed_off.",
    )
    p_mark.add_argument("phone", help="Lead phone number (E.164).")
    p_mark.set_defaults(fn=cmd_mark_handed_off)

    p_retry = sub.add_parser(
        "retry",
        help="Re-queue a failed lead for the engine to attempt again.",
    )
    p_retry.add_argument("phone", help="Lead phone number (E.164).")
    p_retry.set_defaults(fn=cmd_retry)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
